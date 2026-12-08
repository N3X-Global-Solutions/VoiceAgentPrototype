import { useEffect, useState, type ReactNode } from 'react'
import { Icon } from '@/components/Icon'
import { Modal } from '@/components/Modal'
import { Field, IconChip, Section, Spinner, Toggle } from '@/components/ui'
import { api, type Client, type Integration, type SlackOptions } from '@/lib/api'

type Settings = {
  channel: string
  post_answered: boolean
  outcomes: string[]
  post_unanswered: 'never' | 'final' | 'every'
  directions: string[]
  agent_ids: string[]
  routes: Record<string, string>
  hot_outcomes: string[]
  mentions: string[]
  dm_users: string[]
  show_fields: boolean
  transcript: boolean
  buttons: boolean
  mask_phone: boolean
  campaign_updates: boolean
  alerts: boolean
  alerts_channel: string
  digest: boolean
  digest_time: string
  digest_channel: string
  slash_calls: boolean
  call_agent_id: string
  call_line_id: string
}

const OUTCOMES: [string, string][] = [
  ['interested', 'Interested'],
  ['callback', 'Asked for a call back'],
  ['not_interested', 'Not interested'],
  ['no_decision', 'No decision'],
  ['wrong_number', 'Wrong number'],
  ['do_not_call', 'Asked not to be called'],
]
const ALL_OUTCOMES = OUTCOMES.map(([k]) => k)

const DEFAULTS: Settings = {
  channel: '',
  post_answered: true,
  outcomes: ALL_OUTCOMES,
  post_unanswered: 'final',
  directions: ['inbound', 'outbound'],
  agent_ids: [],
  routes: {},
  hot_outcomes: ['interested', 'callback'],
  mentions: [],
  dm_users: [],
  show_fields: true,
  transcript: false,
  buttons: true,
  mask_phone: false,
  campaign_updates: true,
  alerts: true,
  alerts_channel: '',
  digest: false,
  digest_time: '19:00',
  digest_channel: '',
  slash_calls: false,
  call_agent_id: '',
  call_line_id: '',
}

function Group({ label, hint, children }: { label: string; hint?: ReactNode; children: ReactNode }) {
  return (
    <div className="field">
      <span className="field-label">{label}</span>
      {children}
      {hint && <span className="field-hint">{hint}</span>}
    </div>
  )
}

/** Toggle chips for a set of string keys. */
function Chips({ items, value, onChange }: { items: [string, string][]; value: string[]; onChange: (v: string[]) => void }) {
  return (
    <div className="chips">
      {items.map(([key, label]) => (
        <label key={key} className={`chip-toggle${value.includes(key) ? ' on' : ''}`}>
          <input type="checkbox" checked={value.includes(key)} onChange={(e) => onChange(e.target.checked ? [...value, key] : value.filter((x) => x !== key))} />
          {label}
        </label>
      ))}
    </div>
  )
}

/** Slack: where call summaries go, who hears about hot leads, and what else is posted. */
export function SlackSettingsModal({ integration, client, onClose, onSaved, onDisconnect }: { integration: Integration; client: Client; onClose: () => void; onSaved: () => void; onDisconnect: () => void }) {
  const s = integration.settings as Partial<Settings>
  const [value, setValue] = useState<Settings>(() => {
    const merged = { ...DEFAULTS }
    for (const k of Object.keys(DEFAULTS) as (keyof Settings)[]) if (s[k] !== undefined) (merged as Record<string, unknown>)[k] = s[k]
    return merged
  })
  const [options, setOptions] = useState<SlackOptions | null>(null)
  const [busy, setBusy] = useState<'' | 'save' | 'test' | 'load'>('load')
  const [error, setError] = useState('')
  const [done, setDone] = useState('')
  const set = <K extends keyof Settings>(key: K, v: Settings[K]) => {
    setDone('')
    setValue((old) => ({ ...old, [key]: v }))
  }

  const fetchOptions = (id: string) =>
    api
      .integrationOptions<SlackOptions>(id)
      .then((o) => {
        setOptions(o)
        setError('')
      })
      .catch((e) => setError(e instanceof Error ? e.message : String(e)))
      .finally(() => setBusy(''))
  const load = () => {
    setBusy('load')
    void fetchOptions(integration.id)
  }
  useEffect(() => {
    void fetchOptions(integration.id)
  }, [integration.id]) // eslint-disable-line react-hooks/exhaustive-deps

  const save = async (andTest: boolean) => {
    setBusy(andTest ? 'test' : 'save')
    setError('')
    setDone('')
    try {
      await api.updateIntegration(integration.id, value)
      onSaved()
      if (andTest) {
        const r = await api.testIntegration(integration.id)
        setDone(r.message)
        setBusy('')
      } else {
        onClose()
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
      setBusy('')
    }
  }

  const channels = options?.channels ?? []
  const channelName = (id: string) => channels.find((c) => c.id === id)?.name ?? id
  const channelSelect = (v: string, onChange: (id: string) => void, empty: string, label: string) => (
    <select value={v} onChange={(e) => onChange(e.target.value)} aria-label={label}>
      <option value="">{empty}</option>
      {channels.map((c) => (
        <option key={c.id} value={c.id} disabled={c.private && !c.member}>
          {c.private ? '🔒 ' : '#'}
          {c.name}
          {c.private && !c.member ? ' (invite VoicePilot first)' : ''}
        </option>
      ))}
    </select>
  )

  const people = options?.people ?? []
  const groups = options?.groups ?? []
  const mentionLabel = (m: string) =>
    m === 'here' ? '@here' : m === 'channel' ? '@channel' : groups.find((g) => g.id === m)?.handle ? `@${groups.find((g) => g.id === m)!.handle}` : (people.find((p) => p.id === m)?.name ?? m)
  const personLabel = (id: string) => people.find((p) => p.id === id)?.name ?? id

  const removable = (items: string[], label: (id: string) => string, onRemove: (id: string) => void) =>
    items.map((id) => (
      <span key={id} className="chip-toggle on">
        {label(id)}
        <button type="button" className="chip-x" aria-label={`Remove ${label(id)}`} onClick={() => onRemove(id)}>
          <Icon name="x" size={12} />
        </button>
      </span>
    ))

  const agents = client.agents
  const lines = client.phone_lines
  const allAgents = value.agent_ids.length === 0
  const footerNote = error ? <span className="error-text">{error}</span> : done ? <span className="muted small">{done}</span> : null

  return (
    <Modal
      size="md"
      title="Slack settings"
      subtitle={integration.account}
      leading={<IconChip icon="hash" tone="brand" />}
      onClose={onClose}
      footer={
        <>
          <span className="row" style={{ gap: 10, minWidth: 0 }}>
            <button className="btn btn-ghost btn-sm int-disconnect" type="button" onClick={onDisconnect}>
              Disconnect
            </button>
            {options && footerNote}
          </span>
          <span className="row" style={{ gap: 8, flexWrap: 'nowrap' }}>
            <button className="btn btn-ghost" disabled={!!busy || !options || !value.channel} onClick={() => void save(true)} title="Saves, then posts a sample message to the channel">
              {busy === 'test' ? <Spinner /> : <Icon name="send" size={14} />} Send a test
            </button>
            <button className="btn btn-primary" onClick={() => void save(false)} disabled={!!busy || !options}>
              {busy === 'save' ? <Spinner /> : null} Save
            </button>
          </span>
        </>
      }
    >
      {!options ? (
        <div className="splash" style={{ minHeight: 200 }}>
          {error ? <span className="error-text">{error}</span> : <Spinner />}
        </div>
      ) : (
        <>
          <Section
            icon="hash"
            title="Where VoicePilot posts"
            description="Call summaries and updates go to this channel, unless you send some outcomes elsewhere below."
            single
            aside={
              <button className="btn btn-ghost btn-sm" type="button" onClick={load} disabled={!!busy}>
                {busy === 'load' ? <Spinner /> : <Icon name="refresh" size={14} />} Refresh
              </button>
            }
          >
            <Field label="Channel" hint="For a private channel, type /invite @VoicePilot in it first, then press Refresh.">
              {channelSelect(value.channel, (id) => set('channel', id), 'Choose a channel…', 'Channel')}
            </Field>
            {options.problems.length > 0 && (
              <p className="int-note tone-amber">
                Slack didn’t share the workspace’s {options.problems.join(' and ')}, so you can’t pick them below. {options.problems.includes('user groups') ? 'User groups need a paid Slack plan.' : ''}
              </p>
            )}
          </Section>

          <Section icon="chat" title="Call summaries" description="After each phone call: who it was, the outcome, a summary and the details your agent captured. Test calls in the browser are never posted." single>
            <Toggle checked={value.post_answered} onChange={(v) => set('post_answered', v)} label="Post a summary of answered calls" />
            {value.post_answered && (
              <Group label="For these outcomes">
                <Chips items={OUTCOMES} value={value.outcomes} onChange={(v) => set('outcomes', v)} />
              </Group>
            )}
            <Field label="Calls nobody answered">
              <select value={value.post_unanswered} onChange={(e) => set('post_unanswered', e.target.value as Settings['post_unanswered'])}>
                <option value="never">Don’t post them</option>
                <option value="final">Only when a campaign gives up on someone (and for calls you start by hand)</option>
                <option value="every">Every unanswered call</option>
              </select>
            </Field>
            <Group label="Directions">
              <Chips
                items={[
                  ['inbound', 'Calls to your numbers'],
                  ['outbound', 'Calls your agents make'],
                ]}
                value={value.directions}
                onChange={(v) => set('directions', v)}
              />
            </Group>
            {agents.length > 1 && (
              <Group label="Agents">
                <div className="chips">
                  <label className={`chip-toggle${allAgents ? ' on' : ''}`}>
                    <input type="checkbox" checked={allAgents} onChange={() => set('agent_ids', [])} />
                    All agents
                  </label>
                  {agents.map((a) => (
                    <label key={a.id} className={`chip-toggle${value.agent_ids.includes(a.id) ? ' on' : ''}`}>
                      <input
                        type="checkbox"
                        checked={value.agent_ids.includes(a.id)}
                        onChange={(e) => set('agent_ids', e.target.checked ? [...value.agent_ids, a.id] : value.agent_ids.filter((x) => x !== a.id))}
                      />
                      {a.name}
                    </label>
                  ))}
                </div>
              </Group>
            )}
          </Section>

          <Section icon="filter" title="Send outcomes to other channels" description="For example, interested leads to #hot-leads for your sales team. Anything not set here goes to the main channel." single>
            <div className="map-rows">
              {[...OUTCOMES, ['missed', 'Not answered'] as [string, string]].map(([key, label]) => (
                <div key={key} className="map-row">
                  <span>{label}</span>
                  <Icon name="arrowRight" size={14} />
                  {channelSelect(
                    value.routes[key] ?? '',
                    (id) => set('routes', { ...value.routes, [key]: id }),
                    value.channel ? `Main channel (#${channelName(value.channel)})` : 'Main channel',
                    `Channel for ${label}`,
                  )}
                </div>
              ))}
            </div>
          </Section>

          <Section icon="zap" title="Hot leads" description="When a call ends with one of these outcomes, VoicePilot gets the right people’s attention straight away." single>
            <Group label="Hot outcomes">
              <Chips items={OUTCOMES} value={value.hot_outcomes} onChange={(v) => set('hot_outcomes', v)} />
            </Group>
            <Group label="Mention in the summary" hint="They get a Slack notification with the summary.">
              <div className="chips">
                {removable(value.mentions, mentionLabel, (id) => set('mentions', value.mentions.filter((x) => x !== id)))}
                {value.mentions.length < 20 && (
                  <select className="chip-select" value="" onChange={(e) => e.target.value && set('mentions', [...value.mentions, e.target.value])} aria-label="Add someone to mention">
                    <option value="">Add…</option>
                    <optgroup label="Everyone">
                      {!value.mentions.includes('here') && <option value="here">@here (everyone active in the channel)</option>}
                      {!value.mentions.includes('channel') && <option value="channel">@channel (everyone in the channel)</option>}
                    </optgroup>
                    {groups.length > 0 && (
                      <optgroup label="User groups">
                        {groups
                          .filter((g) => !value.mentions.includes(g.id))
                          .map((g) => (
                            <option key={g.id} value={g.id}>
                              @{g.handle || g.name}
                            </option>
                          ))}
                      </optgroup>
                    )}
                    <optgroup label="People">
                      {people
                        .filter((p) => !value.mentions.includes(p.id))
                        .map((p) => (
                          <option key={p.id} value={p.id}>
                            {p.name}
                          </option>
                        ))}
                    </optgroup>
                  </select>
                )}
              </div>
            </Group>
            <Group label="Also message directly" hint="Each of them gets the summary as a direct message from VoicePilot, with a link to it in the channel.">
              <div className="chips">
                {removable(value.dm_users, personLabel, (id) => set('dm_users', value.dm_users.filter((x) => x !== id)))}
                {value.dm_users.length < 20 && people.length > 0 && (
                  <select className="chip-select" value="" onChange={(e) => e.target.value && set('dm_users', [...value.dm_users, e.target.value])} aria-label="Add someone to message">
                    <option value="">Add a person…</option>
                    {people
                      .filter((p) => !value.dm_users.includes(p.id))
                      .map((p) => (
                        <option key={p.id} value={p.id}>
                          {p.name}
                        </option>
                      ))}
                  </select>
                )}
              </div>
            </Group>
          </Section>

          <Section icon="sliders" title="What each summary shows" single>
            <Toggle checked={value.show_fields} onChange={(v) => set('show_fields', v)} label="Details your agent captured" hint="E.g. budget or preferred location (agent → Behaviour → After the call)." />
            <Toggle checked={value.transcript} onChange={(v) => set('transcript', v)} label="The full transcript, in the message’s thread" />
            <Toggle checked={value.buttons} onChange={(v) => set('buttons', v)} label="Buttons: Call back now and Do not call" hint="Anyone in the channel can use them. Call back uses the same agent and number as the call." />
            <Toggle checked={value.mask_phone} onChange={(v) => set('mask_phone', v)} label="Hide the middle of phone numbers" hint="E.g. +9198••••210, for channels that many people can see." />
          </Section>

          <Section icon="megaphone" title="Campaigns and alerts" single>
            <Toggle checked={value.campaign_updates} onChange={(v) => set('campaign_updates', v)} label="Campaign updates" hint="When a campaign starts, pauses (and why), and finishes, with its numbers." />
            <Toggle checked={value.alerts} onChange={(v) => set('alerts', v)} label="Alert when another integration needs attention" hint="E.g. your CRM needs connecting again, or call results can’t be sent to it." />
            {value.alerts && (
              <Field label="Alerts channel">{channelSelect(value.alerts_channel, (id) => set('alerts_channel', id), 'Main channel', 'Alerts channel')}</Field>
            )}
          </Section>

          <Section icon="calendar" title="Daily summary" single>
            <Toggle checked={value.digest} onChange={(v) => set('digest', v)} label="Post the day’s numbers every day" hint="Calls, answered, talk time, outcomes and who was interested." />
            {value.digest && (
              <div className="section-body">
                <Field label="Time (India time)">
                  <input type="time" value={value.digest_time} onChange={(e) => set('digest_time', e.target.value || '19:00')} />
                </Field>
                <Field label="Channel">{channelSelect(value.digest_channel, (id) => set('digest_channel', id), 'Main channel', 'Daily summary channel')}</Field>
              </div>
            )}
          </Section>

          <Section
            icon="send"
            title="The /voicepilot command"
            description={
              <>
                Anyone in your Slack can type <code className="var-chip">/voicepilot stats</code>, <code className="var-chip">/voicepilot lead +91…</code> or{' '}
                <code className="var-chip">/voicepilot campaigns</code>. Answers are visible only to them.
              </>
            }
            single
          >
            <Toggle
              checked={value.slash_calls}
              onChange={(v) => set('slash_calls', v)}
              label="Let people start calls from Slack"
              hint="/voicepilot call +919876543210 Name, and a Call now button on lead lookups. New numbers are added to your leads."
            />
            {value.slash_calls && (
              <div className="section-body">
                <Field label="Agent">
                  <select value={value.call_agent_id} onChange={(e) => set('call_agent_id', e.target.value)}>
                    <option value="">Choose an agent…</option>
                    {agents.map((a) => (
                      <option key={a.id} value={a.id}>
                        {a.name}
                      </option>
                    ))}
                  </select>
                </Field>
                <Field label="Calls from" hint={lines.length === 0 ? 'Add a phone number on the Numbers page first.' : undefined}>
                  <select value={value.call_line_id} onChange={(e) => set('call_line_id', e.target.value)}>
                    <option value="">Choose a number…</option>
                    {lines.map((l) => (
                      <option key={l.id} value={l.id}>
                        {l.label ? `${l.label} · ${l.number}` : l.number}
                      </option>
                    ))}
                  </select>
                </Field>
              </div>
            )}
          </Section>
        </>
      )}
    </Modal>
  )
}
