import { useEffect, useMemo, useState } from 'react'
import { Icon } from '@/components/Icon'
import { Modal } from '@/components/Modal'
import { Badge, Field, IconChip, Section, Spinner, Toggle } from '@/components/ui'
import { api, type IncomingWebhook, type IncomingWebhookInput, type MappableField } from '@/lib/api'
import { timeAgo } from '@/lib/format'
import { CodeBlock, SecretText } from './parts'
import { errorText, maskToken } from './text'

const FIELDS: { key: MappableField; label: string; auto: string }[] = [
  { key: 'phone', label: 'Phone (required)', auto: 'phone, mobile, contact_number…' },
  { key: 'name', label: 'Full name', auto: 'name, full_name…' },
  { key: 'first_name', label: 'First name', auto: 'first_name, fname…' },
  { key: 'last_name', label: 'Last name', auto: 'last_name, surname…' },
  { key: 'email', label: 'Email', auto: 'email, email_address…' },
]

const SAMPLE = `{
  "name": "Asha Verma",
  "phone": "+91 98765 43210",
  "email": "asha@example.com",
  "city": "Pune",
  "message": "Looking for a 2BHK"
}`

/** Every key in a JSON body as a dotted path (data.customer.mobile), to suggest in field matching. */
function paths(raw: string): string[] {
  let data: unknown
  try {
    data = JSON.parse(raw)
  } catch {
    return raw.includes('=') ? raw.split('&').map((p) => decodeURIComponent(p.split('=')[0] ?? '')) : []
  }
  const out = new Set<string>()
  const walk = (v: unknown, prefix: string, depth: number) => {
    if (depth > 4 || out.size > 100) return
    if (Array.isArray(v)) v.slice(0, 1).forEach((x) => walk(x, prefix, depth + 1))
    else if (v && typeof v === 'object') for (const [k, x] of Object.entries(v)) walk(x, prefix ? `${prefix}.${k}` : k, depth + 1)
    else if (prefix) out.add(prefix)
  }
  const root = data && typeof data === 'object' && !Array.isArray(data) && Array.isArray((data as { leads?: unknown }).leads) ? (data as { leads: unknown[] }).leads : data
  walk(root, '', 0)
  return [...out]
}

/** A URL other apps send leads to: copy it, see how to send, match fields, and see recent requests. */
export function IncomingModal({ clientId, hook, onClose, onSaved }: { clientId: string; hook: IncomingWebhook | null; onClose: () => void; onSaved: () => void }) {
  const [saved, setSaved] = useState<IncomingWebhook | null>(hook)
  const [value, setValue] = useState<IncomingWebhookInput>(() => ({
    name: hook?.name ?? 'Website leads',
    mapping: { ...(hook?.mapping ?? {}) },
    update_existing: hook?.update_existing ?? true,
    enabled: hook?.enabled ?? true,
  }))
  const [busy, setBusy] = useState<'' | 'save' | 'rotate' | 'delete'>('')
  const [error, setError] = useState('')
  const [created, setCreated] = useState(false)
  const set = <K extends keyof IncomingWebhookInput>(k: K, v: IncomingWebhookInput[K]) => setValue((x) => ({ ...x, [k]: v }))
  const suggestions = useMemo(() => paths(saved?.last_payload ?? ''), [saved?.last_payload])
  const savedId = saved?.id

  useEffect(() => {
    // Recent requests update while this is open (e.g. while sending a test from Zapier).
    if (!savedId) return
    let cancelled = false
    const t = setInterval(() => {
      api
        .webhooks(clientId)
        .then((list) => {
          const fresh = list.incoming.find((x) => x.id === savedId)
          if (!cancelled && fresh) setSaved(fresh)
        })
        .catch(() => {})
    }, 5000)
    return () => {
      cancelled = true
      clearInterval(t)
    }
  }, [clientId, savedId])

  const save = async () => {
    setBusy('save')
    setError('')
    try {
      if (saved) {
        await api.updateIncomingWebhook(saved.id, value)
        onSaved()
        onClose()
      } else {
        setSaved(await api.addIncomingWebhook(clientId, value))
        setCreated(true)
        onSaved()
        setBusy('')
      }
    } catch (e) {
      setError(errorText(e))
      setBusy('')
    }
  }

  const rotate = async () => {
    if (!saved || !confirm('Make a new URL? The current one stops working at once, so update it everywhere you use it.')) return
    setBusy('rotate')
    try {
      setSaved(await api.rotateIncomingWebhook(saved.id))
      onSaved()
    } catch (e) {
      setError(errorText(e))
    } finally {
      setBusy('')
    }
  }

  const remove = async () => {
    if (!saved || !confirm(`Delete “${saved.name}”? Apps sending leads to its URL get an error from now on. Leads already added stay.`)) return
    setBusy('delete')
    try {
      await api.deleteIncomingWebhook(saved.id)
      onSaved()
      onClose()
    } catch (e) {
      setError(errorText(e))
      setBusy('')
    }
  }

  const curl = saved ? `curl -X POST '${saved.url}' \\\n  -H 'Content-Type: application/json' \\\n  -d '{"name": "Asha Verma", "phone": "+919876543210"}'` : ''

  return (
    <Modal
      size="md"
      title={saved ? saved.name : 'New incoming webhook'}
      subtitle="Leads in: any app sends leads to this URL"
      leading={<IconChip icon="inbound" tone="brand" />}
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
              {created ? 'Done' : 'Cancel'}
            </button>
            <button className="btn btn-primary" onClick={save} disabled={!!busy || !value.name.trim()}>
              {busy === 'save' ? <Spinner /> : null} {saved ? 'Save' : 'Create URL'}
            </button>
          </span>
        </>
      }
    >
      <Section icon="settings" title="Settings">
        <Field label="Name" hint="Where the leads come from, e.g. Website form or Facebook ads.">
          <input value={value.name} maxLength={80} onChange={(e) => set('name', e.target.value)} />
        </Field>
        <div className="field">
          <span className="field-label">Status</span>
          <Toggle checked={value.enabled} onChange={(v) => set('enabled', v)} label={value.enabled ? 'On' : 'Off'} hint={value.enabled ? 'Accepting leads.' : 'Requests are refused.'} />
        </div>
        <div className="field wide">
          <Toggle
            checked={value.update_existing}
            onChange={(v) => set('update_existing', v)}
            label="Update leads that are already here"
            hint="A number that’s already a lead gets the new details filled in. Its status and call history are kept, so it isn’t called again."
          />
        </div>
      </Section>

      {saved && (
        <Section icon="link" title="Your URL" description="Paste it into Zapier, Make, n8n, your website form or your own software. Keep it private: anyone with it can add leads." single>
          {created && (
            <div className="inline-alert ok">
              <Icon name="check" size={15} /> Created. Copy the URL and send a test lead to it.
            </div>
          )}
          <SecretText value={saved.url} masked={maskToken(saved.url)} />
          <div className="row" style={{ gap: 8 }}>
            <button type="button" className="btn btn-ghost btn-sm" onClick={rotate} disabled={!!busy}>
              {busy === 'rotate' ? <Spinner /> : <Icon name="refresh" size={14} />} Make a new URL
            </button>
            <span className="muted small">If the URL was shared by mistake. The old one stops working.</span>
          </div>
        </Section>
      )}

      <Section icon="send" title="How to send leads" single>
        <ul className="int-does">
          <li>
            <Icon name="check" size={14} />
            POST JSON: one lead, a list of leads, or <code>{'{"leads": [...]}'}</code> (up to 100). Form posts work too.
          </li>
          <li>
            <Icon name="check" size={14} />A phone number is required. Indian numbers can leave out +91.
          </li>
          <li>
            <Icon name="check" size={14} />
            Every other value becomes a lead detail agents can use, like <code>{'{{city}}'}</code>.
          </li>
          <li>
            <Icon name="check" size={14} />
            To call new leads within minutes, run an always-on campaign that includes Webhook leads.
          </li>
        </ul>
        <span className="field-label">Example body</span>
        <CodeBlock value={SAMPLE} />
        {saved && (
          <details>
            <summary className="small">Try it from a terminal</summary>
            <pre className="code-block">{curl}</pre>
          </details>
        )}
      </Section>

      <Section icon="filter" title="Field matching (optional)" description="Leave empty to find each detail by its usual names. If your app uses other names or nests them, enter the path, like data.customer.mobile.">
        {FIELDS.map((f) => (
          <Field key={f.key} label={f.label}>
            <input
              className="mono"
              list="incoming-paths"
              value={value.mapping[f.key] ?? ''}
              placeholder={`Auto: ${f.auto}`}
              onChange={(e) => set('mapping', { ...value.mapping, [f.key]: e.target.value.trim() })}
            />
          </Field>
        ))}
        <datalist id="incoming-paths">
          {suggestions.map((p) => (
            <option key={p} value={p} />
          ))}
        </datalist>
        {suggestions.length > 0 && <p className="muted small wide">Suggestions come from the last request this URL received.</p>}
      </Section>

      {saved && (
        <Section icon="history" title="Recent requests" single>
          {saved.recent.length === 0 ? (
            <p className="muted small">Nothing received yet. Requests show here as they arrive.</p>
          ) : (
            <>
              <p className="muted small" style={{ margin: 0 }}>
                {saved.received} request{saved.received === 1 ? '' : 's'} · {saved.leads_added} lead{saved.leads_added === 1 ? '' : 's'} added
              </p>
              <ul className="mini-log">
                {saved.recent.map((r, i) => (
                  <li key={i}>
                    <Badge tone={r.ok ? 'green' : 'red'} dot>
                      {r.ok ? 'OK' : 'Refused'}
                    </Badge>
                    <span className="grow small">{r.ok ? `${r.created} added, ${r.updated} updated${r.skipped ? `, ${r.skipped} skipped` : ''}` : r.error}</span>
                    <span className="muted small nowrap">{timeAgo(r.at)}</span>
                  </li>
                ))}
              </ul>
              {saved.last_payload && (
                <details>
                  <summary className="small">Last request body</summary>
                  <CodeBlock value={saved.last_payload} />
                </details>
              )}
            </>
          )}
        </Section>
      )}
    </Modal>
  )
}
