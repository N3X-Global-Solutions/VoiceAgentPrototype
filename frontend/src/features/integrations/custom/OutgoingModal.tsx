import { useEffect, useState } from 'react'
import { Icon } from '@/components/Icon'
import { Modal } from '@/components/Modal'
import { Badge, Field, IconChip, Section, Spinner, Toggle } from '@/components/ui'
import { api, type Client, type OutgoingWebhook, type OutgoingWebhookInput, type WebhookDelivery, type WebhookEvent } from '@/lib/api'
import { parseDate, timeAgo } from '@/lib/format'
import { AgentChoice, CodeBlock, HeaderRows, SecretText } from './parts'
import { errorText } from './text'

const STATUS = {
  pending: { tone: 'amber', label: 'Waiting' },
  done: { tone: 'green', label: 'Sent' },
  failed: { tone: 'red', label: 'Failed' },
} as const

const VERIFY_NODE = `// Node.js (Express): app.post('/hook', express.raw({ type: 'application/json' }), handler)
const crypto = require('crypto')
function verified(req, secret) {
  const sig = req.get('X-VoicePilot-Signature') || ''          // "t=1733650000,v1=ab12…"
  const { t, v1 } = Object.fromEntries(sig.split(',').map((p) => p.split('=')))
  const expected = crypto.createHmac('sha256', secret).update(\`\${t}.\${req.body}\`).digest('hex')
  const fresh = Math.abs(Date.now() / 1000 - Number(t)) < 300  // within 5 minutes
  return fresh && v1?.length === expected.length && crypto.timingSafeEqual(Buffer.from(v1), Buffer.from(expected))
}`

const VERIFY_PYTHON = `# Python: body = the raw request body (bytes)
import hashlib, hmac, time
def verified(body: bytes, header: str, secret: str) -> bool:
    parts = dict(p.split("=", 1) for p in header.split(","))   # X-VoicePilot-Signature
    expected = hmac.new(secret.encode(), parts["t"].encode() + b"." + body, hashlib.sha256).hexdigest()
    fresh = abs(time.time() - int(parts["t"])) < 300
    return fresh and hmac.compare_digest(expected, parts.get("v1", ""))`

/** "in 4 min", "in 2 h", or "soon" for a time that has come. */
function until(value: string) {
  const mins = Math.round((parseDate(value).getTime() - Date.now()) / 60000)
  if (mins < 1) return 'soon'
  return mins < 60 ? `in ${mins} min` : `in ${Math.round(mins / 60)} h`
}

const inputOf = (h: OutgoingWebhook): OutgoingWebhookInput => ({
  name: h.name,
  url: h.url,
  events: [...h.events],
  all_agents: h.all_agents,
  agent_ids: [...h.agent_ids],
  headers: h.headers.map((x) => ({ ...x })),
  include_transcript: h.include_transcript,
  enabled: h.enabled,
})

/** A URL of the client's that VoicePilot sends events to, signed, with a delivery log. */
export function OutgoingModal({
  client,
  hook,
  events,
  defaultEvents,
  onClose,
  onSaved,
}: {
  client: Client
  hook: OutgoingWebhook | null
  events: WebhookEvent[]
  defaultEvents: string[]
  onClose: () => void
  onSaved: () => void
}) {
  const [saved, setSaved] = useState<OutgoingWebhook | null>(hook)
  const [value, setValue] = useState<OutgoingWebhookInput>(() =>
    hook ? inputOf(hook) : { name: 'My server', url: 'https://', events: [...defaultEvents], all_agents: true, agent_ids: [], headers: [], include_transcript: true, enabled: true },
  )
  const [secret, setSecret] = useState('') // known right after creating; otherwise fetched on Show/Copy
  const [busy, setBusy] = useState<'' | 'save' | 'delete' | 'rotate' | 'test' | string>('')
  const [error, setError] = useState('')
  const [testEvent, setTestEvent] = useState(hook?.events[0] ?? defaultEvents[0] ?? 'call.completed')
  const [tested, setTested] = useState<WebhookDelivery | null>(null)
  const [log, setLog] = useState<{ items: WebhookDelivery[]; counts: Record<string, number> } | null>(null)
  const [tick, setTick] = useState(0)
  const set = <K extends keyof OutgoingWebhookInput>(k: K, v: OutgoingWebhookInput[K]) => setValue((x) => ({ ...x, [k]: v }))
  const savedId = saved?.id
  const label = (id: string) => events.find((e) => e.id === id)?.label ?? id

  useEffect(() => {
    if (!savedId) return
    let cancelled = false
    const load = () =>
      api
        .webhookDeliveries(savedId)
        .then((r) => !cancelled && setLog(r))
        .catch(() => {})
    void load()
    const t = setInterval(load, 5000)
    return () => {
      cancelled = true
      clearInterval(t)
    }
  }, [savedId, tick])

  const canSave = !!value.name.trim() && /^https?:\/\/[^\s/?#]+/i.test(value.url) && value.events.length > 0 && (value.all_agents || value.agent_ids.length > 0)
  const payload = (): OutgoingWebhookInput => ({ ...value, headers: value.headers.filter((h) => h.name) })

  const save = async () => {
    setBusy('save')
    setError('')
    try {
      if (saved) {
        await api.updateOutgoingWebhook(saved.id, payload())
        onSaved()
        onClose()
      } else {
        const made = await api.addOutgoingWebhook(client.id, payload())
        setSaved(made)
        setValue(inputOf(made))
        setSecret(made.signing_secret)
        onSaved()
        setBusy('')
      }
    } catch (e) {
      setError(errorText(e))
      setBusy('')
    }
  }

  const remove = async () => {
    if (!saved || !confirm(`Delete “${saved.name}”? Nothing more is sent to it, and its delivery log is removed.`)) return
    setBusy('delete')
    try {
      await api.deleteOutgoingWebhook(saved.id)
      onSaved()
      onClose()
    } catch (e) {
      setError(errorText(e))
      setBusy('')
    }
  }

  const rotate = async () => {
    if (!saved || !confirm('Make a new signing secret? Events from now on are signed with it, so update your server first or right after.')) return
    setBusy('rotate')
    try {
      setSecret((await api.rotateWebhookSecret(saved.id)).signing_secret)
    } catch (e) {
      setError(errorText(e))
    } finally {
      setBusy('')
    }
  }

  const test = async () => {
    if (!saved) return
    setBusy('test')
    setError('')
    setTested(null)
    try {
      const r = await api.testOutgoingWebhook(saved.id, testEvent)
      setTested(r.delivery)
      setTick((n) => n + 1)
      onSaved()
    } catch (e) {
      setError(errorText(e))
    } finally {
      setBusy('')
    }
  }

  const resend = async (d: WebhookDelivery) => {
    setBusy(`resend-${d.id}`)
    try {
      await api.resendDelivery(d.id)
      setTick((n) => n + 1)
    } catch (e) {
      setError(errorText(e))
    } finally {
      setBusy('')
    }
  }

  return (
    <Modal
      size="md"
      title={saved ? saved.name : 'New outgoing webhook'}
      subtitle="Events out: VoicePilot sends what happens to your URL"
      leading={<IconChip icon="outbound" tone="brand" />}
      onClose={onClose}
      footer={
        <>
          <span className="row" style={{ gap: 10, minWidth: 0 }}>
            {saved && (
              <button className="btn btn-ghost btn-sm int-disconnect" type="button" onClick={remove} disabled={!!busy}>
                <Icon name="trash" size={14} /> Delete
              </button>
            )}
            <span className="error-text">{error}</span>
          </span>
          <span className="row" style={{ gap: 8, flexWrap: 'nowrap' }}>
            <button className="btn btn-ghost" onClick={onClose}>
              {secret && !hook ? 'Done' : 'Cancel'}
            </button>
            <button className="btn btn-primary" onClick={save} disabled={!!busy || !canSave}>
              {busy === 'save' ? <Spinner /> : null} {saved ? 'Save' : 'Create webhook'}
            </button>
          </span>
        </>
      }
    >
      <Section icon="settings" title="Where to send">
        <Field label="Name" hint="e.g. Our CRM, Zapier, n8n.">
          <input value={value.name} maxLength={80} onChange={(e) => set('name', e.target.value)} />
        </Field>
        <div className="field">
          <span className="field-label">Status</span>
          <Toggle checked={value.enabled} onChange={(v) => set('enabled', v)} label={value.enabled ? 'On' : 'Off'} hint={value.enabled ? 'Events are sent.' : 'Nothing is sent.'} />
        </div>
        <Field label="URL" wide hint="Must start with https://. Your server should answer with any 2xx status within 10 seconds.">
          <input className="mono" value={value.url} placeholder="https://example.com/voicepilot/events" onChange={(e) => set('url', e.target.value.trim())} />
        </Field>
      </Section>

      <Section icon="zap" title="Events" description="Only calls on your phone numbers send events: browser and chat tests don’t." single>
        <div className="event-list">
          {events.map((e) => {
            const on = value.events.includes(e.id)
            return (
              <label key={e.id} className={`event-option${on ? ' on' : ''}`}>
                <input type="checkbox" checked={on} onChange={(x) => set('events', x.target.checked ? [...value.events, e.id] : value.events.filter((id) => id !== e.id))} />
                <span className="event-check" aria-hidden="true">
                  <Icon name="check" size={12} />
                </span>
                <span className="event-text">
                  <span className="event-title">{e.label}</span>
                  <code className="event-id">{e.id}</code>
                  <span className="event-desc">{e.description}</span>
                </span>
              </label>
            )
          })}
        </div>
        {value.events.length === 0 && <p className="error-text small">Choose at least one event.</p>}
        <Toggle checked={value.include_transcript} onChange={(v) => set('include_transcript', v)} label="Include the transcript" hint="Answered calls carry what the agent and the caller said." />
      </Section>

      <AgentChoice
        client={client}
        title="Events from these agents"
        all={value.all_agents}
        ids={value.agent_ids}
        allHint="Including agents you add later. Campaign events follow the campaign’s agent."
        onChange={(all, ids) => setValue((x) => ({ ...x, all_agents: all, agent_ids: ids }))}
      />

      <Section icon="lock" title="Headers" description="Sent with every event, e.g. an Authorization header your server expects. Locked values are stored encrypted." single>
        <HeaderRows rows={value.headers} onChange={(rows) => set('headers', rows)} />
      </Section>

      {saved && (
        <Section icon="shield" title="Signing secret" description="Every event carries an X-VoicePilot-Signature header. Check it with this secret to know the event came from VoicePilot." single>
          {secret && !hook && (
            <div className="inline-alert ok">
              <Icon name="check" size={15} /> Created. Copy the secret into your server, then send a test event below.
            </div>
          )}
          <SecretText key={secret} value={secret} masked="whsec_••••••••••••••••" onReveal={async () => (await api.webhookSecret(saved.id)).signing_secret} />
          <div className="row" style={{ gap: 8 }}>
            <button type="button" className="btn btn-ghost btn-sm" onClick={rotate} disabled={!!busy}>
              {busy === 'rotate' ? <Spinner /> : <Icon name="refresh" size={14} />} Make a new secret
            </button>
          </div>
          <details>
            <summary className="small">How to check the signature</summary>
            <p className="muted small">
              The signature is an HMAC-SHA256 of <code>{'<t>.<raw body>'}</code> with your secret. Each event has an <code>id</code>: if one arrives twice (a retry), skip it.
            </p>
            <CodeBlock value={VERIFY_NODE} />
            <CodeBlock value={VERIFY_PYTHON} />
          </details>
        </Section>
      )}

      {saved && (
        <Section icon="play" title="Send a test" description="A sample event marked “test”: true, sent now. Test events aren’t retried." single>
          <div className="row" style={{ gap: 8 }}>
            <select value={testEvent} onChange={(e) => setTestEvent(e.target.value)} style={{ maxWidth: 260 }}>
              {events.map((e) => (
                <option key={e.id} value={e.id}>
                  {e.label}
                </option>
              ))}
            </select>
            <button type="button" className="btn btn-secondary btn-sm" onClick={test} disabled={!!busy}>
              {busy === 'test' ? <Spinner /> : <Icon name="send" size={14} />} Send test event
            </button>
          </div>
          {tested && (
            <div className="try-result">
              <div className="row" style={{ gap: 8 }}>
                <Badge tone={tested.status === 'done' ? 'green' : 'red'} dot>
                  {tested.response_code ?? 'No answer'}
                </Badge>
                <span className="muted small">{tested.duration_ms ?? 0} ms</span>
                {tested.status === 'done' ? <span className="small">Your server got it.</span> : <span className="error-text small">{tested.error}</span>}
              </div>
              {tested.response_body && (
                <details>
                  <summary className="small">Your server’s answer</summary>
                  <CodeBlock value={tested.response_body} />
                </details>
              )}
              <details>
                <summary className="small">What was sent</summary>
                <CodeBlock value={tested.payload} />
              </details>
            </div>
          )}
        </Section>
      )}

      {saved && (
        <Section icon="history" title="Deliveries" description="The last 50 events. Failed ones are retried after 1 min, 5 min, 30 min, 2 h and 6 h." single>
          {!log ? (
            <Spinner />
          ) : log.items.length === 0 ? (
            <p className="muted small">Nothing sent yet.</p>
          ) : (
            <>
              <p className="muted small" style={{ margin: 0 }}>
                {log.counts.done ?? 0} sent · {log.counts.pending ?? 0} waiting · {log.counts.failed ?? 0} failed
              </p>
              <ul className="mini-log">
                {log.items.map((d) => (
                  <li key={d.id}>
                    <Badge tone={STATUS[d.status].tone} dot>
                      {STATUS[d.status].label}
                    </Badge>
                    <details className="grow">
                      <summary className="small">
                        {label(d.event)}
                        {(d.payload as { test?: boolean }).test ? ' (test)' : ''}
                        {d.response_code ? ` · ${d.response_code}` : ''}
                        {d.status !== 'done' && d.error ? ` · ${d.error}` : ''}
                        {d.status === 'pending' && d.attempts > 0 ? ` · tried ${d.attempts}×, next try ${until(d.next_at)}` : ''}
                      </summary>
                      <CodeBlock value={d.payload} />
                    </details>
                    <span className="muted small nowrap">{timeAgo(d.created_at)}</span>
                    {d.status !== 'pending' && (
                      <button type="button" className="btn btn-ghost btn-sm" disabled={!!busy || !value.enabled} title="Send it again (same event id)" onClick={() => void resend(d)}>
                        {busy === `resend-${d.id}` ? <Spinner /> : <Icon name="refresh" size={13} />} Resend
                      </button>
                    )}
                  </li>
                ))}
              </ul>
            </>
          )}
        </Section>
      )}
    </Modal>
  )
}
