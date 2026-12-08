import { useEffect, useState, type ReactNode } from 'react'
import { Icon } from '@/components/Icon'
import { Modal } from '@/components/Modal'
import { CopyField, Field, IconChip, Section, Spinner, Toggle } from '@/components/ui'
import { api, type BitrixField, type BitrixOptions, type Client, type Integration } from '@/lib/api'

type Settings = {
  source: 'leads' | 'deals'
  category_id: string
  new_statuses: string[]
  new_stages: string[]
  recent_days: number
  extra_fields: string[]
  status_map: Record<string, string>
  stage_map: Record<string, string>
  field_map: { lead?: Record<string, string>; deal?: Record<string, string> }
  add_comment: boolean
  log_calls: boolean
  attach_transcript: boolean
  call_user_id: string
  task_outcomes: string[]
  task_responsible: string
  create_deal: boolean
  deal_category: string
  deal_stage: string
  add_other_leads: boolean
}

const DEFAULTS: Settings = {
  source: 'leads',
  category_id: '0',
  new_statuses: ['NEW'],
  new_stages: [],
  recent_days: 0,
  extra_fields: [],
  status_map: {},
  stage_map: {},
  field_map: {},
  add_comment: true,
  log_calls: true,
  attach_transcript: true,
  call_user_id: '',
  task_outcomes: ['interested', 'callback'],
  task_responsible: '',
  create_deal: false,
  deal_category: '0',
  deal_stage: '',
  add_other_leads: true,
}

const OUTCOMES: [string, string][] = [
  ['interested', 'Interested'],
  ['callback', 'Asked for a call back'],
  ['not_interested', 'Not interested'],
  ['no_decision', 'No decision'],
  ['wrong_number', 'Wrong number'],
  ['do_not_call', 'Asked not to be called'],
  ['unreachable', 'Never answered (all tries)'],
]

function Group({ label, hint, children }: { label: string; hint?: ReactNode; children: ReactNode }) {
  return (
    <div className="field">
      <span className="field-label">{label}</span>
      {children}
      {hint && <span className="field-hint">{hint}</span>}
    </div>
  )
}

/** Bitrix24: which leads or deals get called, and everything that goes back to Bitrix24 after each call. */
export function BitrixSettingsModal({
  integration,
  client,
  onClose,
  onSaved,
  onDisconnect,
  onNewWebhook,
}: {
  integration: Integration
  client: Client
  onClose: () => void
  onSaved: () => void
  onDisconnect: () => void
  onNewWebhook: () => void
}) {
  const s = integration.settings as Partial<Settings> & { event_token_set?: boolean; missing_scopes?: string[]; user_name?: string }
  const [value, setValue] = useState<Settings>(() => {
    const merged = { ...DEFAULTS }
    for (const k of Object.keys(DEFAULTS) as (keyof Settings)[]) if (s[k] !== undefined) (merged as Record<string, unknown>)[k] = s[k]
    return merged
  })
  const [options, setOptions] = useState<BitrixOptions | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [eventToken, setEventToken] = useState('')
  const [clearToken, setClearToken] = useState(false)
  const set = <K extends keyof Settings>(key: K, v: Settings[K]) => setValue((old) => ({ ...old, [key]: v }))
  const captures = [...new Set(client.agents.flatMap((a) => a.config.capture_fields.map((f) => f.name)))]

  useEffect(() => {
    api
      .integrationOptions<BitrixOptions>(integration.id)
      .then(setOptions)
      .catch((e) => setError(e instanceof Error ? e.message : String(e)))
  }, [integration.id])

  const deals = value.source === 'deals'
  const pipeline = options?.pipelines.find((p) => p.id === (value.category_id || '0'))
  const dealPipeline = options?.pipelines.find((p) => p.id === (value.deal_category || '0'))
  const canLog = options?.scopes.includes('telephony') ?? false
  const people = options?.users ?? []

  const save = async () => {
    if (!deals && value.new_statuses.length === 0) return setError('Choose at least one lead status that means “call this lead”.')
    if (deals && value.new_stages.length === 0) return setError('Choose at least one deal stage that means “call this deal”.')
    setSaving(true)
    setError('')
    try {
      await api.updateIntegration(integration.id, { ...value, event_token: eventToken.trim(), clear_event_token: clearToken })
      onSaved()
      onClose()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
      setSaving(false)
    }
  }

  const toggle = (key: 'new_statuses' | 'new_stages' | 'task_outcomes', item: string, on: boolean) =>
    set(key, on ? [...value[key], item] : value[key].filter((x) => x !== item))

  const fieldsFor = (entity: 'lead' | 'deal'): BitrixField[] => (entity === 'lead' ? options?.lead_fields : options?.deal_fields) ?? []
  const readable = fieldsFor(deals ? 'deal' : 'lead').filter((f) => !['PHONE', 'EMAIL', 'NAME', 'LAST_NAME', 'ID'].includes(f.name))
  const addable = readable.filter((f) => !value.extra_fields.includes(f.name))
  const fieldLabel = (name: string) => readable.find((f) => f.name === name)?.label ?? name

  const mapTable = (entity: 'lead' | 'deal') => (
    <div className="map-rows">
      {captures.map((name) => (
        <div key={name} className="map-row">
          <code className="var-chip">{name}</code>
          <Icon name="arrowRight" size={14} />
          <select
            value={value.field_map[entity]?.[name] ?? ''}
            onChange={(e) => set('field_map', { ...value.field_map, [entity]: { ...(value.field_map[entity] ?? {}), [name]: e.target.value } })}
            aria-label={`Bitrix24 ${entity} field for ${name}`}
          >
            <option value="">Don’t send to Bitrix24</option>
            {fieldsFor(entity)
              .filter((f) => f.writable)
              .map((f) => (
                <option key={f.name} value={f.name}>
                  {f.label}
                  {f.type === 'double' || f.type === 'integer' ? ' (number)' : ''}
                  {f.name.startsWith('UF_') ? ' · custom' : ''}
                </option>
              ))}
          </select>
        </div>
      ))}
    </div>
  )

  return (
    <Modal
      size="md"
      title="Bitrix24 settings"
      subtitle={`${integration.account}${s.user_name ? ` · webhook of ${s.user_name}` : ''}`}
      leading={<IconChip icon="idCard" tone="brand" />}
      onClose={onClose}
      footer={
        <>
          <span className="row" style={{ gap: 10, minWidth: 0 }}>
            <button className="btn btn-ghost btn-sm int-disconnect" type="button" onClick={onDisconnect}>
              Disconnect
            </button>
            {options && <span className="error-text">{error}</span>}
          </span>
          <span className="row" style={{ gap: 8, flexWrap: 'nowrap' }}>
            <button className="btn btn-ghost" onClick={onClose}>
              Cancel
            </button>
            <button className="btn btn-primary" onClick={() => void save()} disabled={saving || !options}>
              {saving ? <Spinner /> : null} Save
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
          <Section icon="idCard" title="Which Bitrix24 records get called" description="New records arrive on your Leads page as new, so your campaigns call them. Others come in for reference only." single>
            <div className="choice-cards">
              <button type="button" className={`choice${!deals ? ' active' : ''}`} onClick={() => set('source', 'leads')}>
                <IconChip icon="users" />
                <div>
                  <strong>Leads</strong>
                  <span className="desc">New leads with one of the statuses below get called.</span>
                </div>
              </button>
              <button type="button" className={`choice${deals ? ' active' : ''}`} onClick={() => set('source', 'deals')}>
                <IconChip icon="coins" />
                <div>
                  <strong>Deals in one pipeline</strong>
                  <span className="desc">New deals in the stages below get called, on their contact’s (or company’s) phone number.</span>
                </div>
              </button>
            </div>

            {deals ? (
              <>
                <Field label="Pipeline" hint="Changing it starts a fresh import.">
                  <select
                    value={value.category_id}
                    onChange={(e) => {
                      const next = options.pipelines.find((p) => p.id === e.target.value)
                      setValue((old) => ({ ...old, category_id: e.target.value, new_stages: next?.stages[0] ? [next.stages[0].value] : [], stage_map: {} }))
                    }}
                  >
                    {options.pipelines.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.name}
                      </option>
                    ))}
                  </select>
                </Field>
                <Group label="Call deals in these stages">
                  <div className="chips">
                    {(pipeline?.stages ?? []).map((st) => (
                      <label key={st.value} className={`chip-toggle${value.new_stages.includes(st.value) ? ' on' : ''}`}>
                        <input type="checkbox" checked={value.new_stages.includes(st.value)} onChange={(e) => toggle('new_stages', st.value, e.target.checked)} />
                        {st.label}
                      </label>
                    ))}
                  </div>
                </Group>
              </>
            ) : (
              <Group label="Call leads with these statuses">
                <div className="chips">
                  {options.lead_statuses.map((st) => (
                    <label key={st.value} className={`chip-toggle${value.new_statuses.includes(st.value) ? ' on' : ''}`}>
                      <input type="checkbox" checked={value.new_statuses.includes(st.value)} onChange={(e) => toggle('new_statuses', st.value, e.target.checked)} />
                      {st.label}
                    </label>
                  ))}
                </div>
              </Group>
            )}

            <Field
              label="When first connected"
              hint={integration.sync_cursor ? 'The first import has already run; this only matters for a different source or portal.' : 'Records already in Bitrix24 come in as “Already in CRM” and aren’t called, unless they were created recently.'}
            >
              <select value={value.recent_days} onChange={(e) => set('recent_days', Number(e.target.value))}>
                <option value={0}>Don’t call records already in Bitrix24</option>
                {[1, 3, 7, 14, 30].map((d) => (
                  <option key={d} value={d}>
                    Also call those created in the {d === 1 ? 'last day' : `last ${d} days`}
                  </option>
                ))}
              </select>
            </Field>

            <Group label={`Also bring in these ${deals ? 'deal' : 'lead'} fields`} hint="They become {{variables}} your agents can use. Title, company, job title, source, amount and city come in already.">
              <div className="chips">
                {value.extra_fields.map((name) => (
                  <span key={name} className="chip-toggle on">
                    {fieldLabel(name)}
                    <button type="button" className="chip-x" aria-label={`Remove ${fieldLabel(name)}`} onClick={() => set('extra_fields', value.extra_fields.filter((x) => x !== name))}>
                      <Icon name="x" size={12} />
                    </button>
                  </span>
                ))}
                {value.extra_fields.length < 20 && addable.length > 0 && (
                  <select className="chip-select" value="" onChange={(e) => e.target.value && set('extra_fields', [...value.extra_fields, e.target.value])} aria-label="Add a Bitrix24 field">
                    <option value="">Add a field…</option>
                    {addable.map((f) => (
                      <option key={f.name} value={f.name}>
                        {f.label}
                        {f.name.startsWith('UF_') ? ' · custom' : ''}
                      </option>
                    ))}
                  </select>
                )}
              </div>
            </Group>
          </Section>

          <Section
            icon="refresh"
            title="After each call, update Bitrix24"
            description={deals ? 'The deal stage to set for each outcome. Leads VoicePilot adds (inbound callers) use the lead statuses.' : 'The lead status to set for each outcome of the call.'}
            single
          >
            {deals && (
              <Group label="Deal stage">
                <div className="map-rows">
                  {OUTCOMES.map(([key, label]) => (
                    <div key={key} className="map-row">
                      <span>{label}</span>
                      <Icon name="arrowRight" size={14} />
                      <select value={value.stage_map[key] ?? ''} onChange={(e) => set('stage_map', { ...value.stage_map, [key]: e.target.value })} aria-label={`Stage for ${label}`}>
                        <option value="">Don’t change the stage</option>
                        {(pipeline?.stages ?? []).map((st) => (
                          <option key={st.value} value={st.value}>
                            {st.label}
                          </option>
                        ))}
                      </select>
                    </div>
                  ))}
                </div>
              </Group>
            )}
            <Group label="Lead status">
              <div className="map-rows">
                {OUTCOMES.map(([key, label]) => (
                  <div key={key} className="map-row">
                    <span>{label}</span>
                    <Icon name="arrowRight" size={14} />
                    <select value={value.status_map[key] ?? ''} onChange={(e) => set('status_map', { ...value.status_map, [key]: e.target.value })} aria-label={`Status for ${label}`}>
                      <option value="">Don’t change the status</option>
                      {options.lead_statuses.map((st) => (
                        <option key={st.value} value={st.value}>
                          {st.label}
                        </option>
                      ))}
                    </select>
                  </div>
                ))}
              </div>
            </Group>
            <Toggle checked={value.add_comment} onChange={(v) => set('add_comment', v)} label="Add the call summary to the timeline" hint="A comment with the outcome, summary, call-back time and the details the agent captured." />
          </Section>

          <Section icon="list" title="Captured details to Bitrix24 fields" description="Details your agents capture after calls (agent → Behaviour → After the call) can fill Bitrix24 fields, including your custom ones." single>
            {captures.length === 0 ? (
              <p className="muted small">None of your agents capture extra details yet. Add some on an agent’s Behaviour tab, e.g. budget or preferred location.</p>
            ) : (
              <>
                {deals && <Group label="Deal fields">{mapTable('deal')}</Group>}
                <Group label={deals ? 'Lead fields (leads VoicePilot adds)' : 'Lead fields'}>{mapTable('lead')}</Group>
              </>
            )}
          </Section>

          <Section icon="phone" title="Call log" description="Each call appears in Bitrix24’s call history on the record, with its duration and result." single>
            {!canLog && (
              <p className="int-note tone-amber">
                The webhook doesn’t have the Telephony permission. Edit it in Bitrix24, tick “Telephony (telephony)”, then{' '}
                <button type="button" className="link-button" onClick={onNewWebhook}>
                  paste the webhook again
                </button>{' '}
                so VoicePilot sees the change.
              </p>
            )}
            <Toggle checked={value.log_calls && canLog} onChange={(v) => set('log_calls', v)} label="Log every call in Bitrix24" />
            {value.log_calls && canLog && (
              <>
                <Toggle checked={value.attach_transcript} onChange={(v) => set('attach_transcript', v)} label="Attach the transcript to the call" />
                {people.length > 0 && (
                  <Field label="Log calls as" hint="Calls show in this person’s call history.">
                    <select value={value.call_user_id} onChange={(e) => set('call_user_id', e.target.value)}>
                      <option value="">The webhook’s user{s.user_name ? ` (${s.user_name})` : ''}</option>
                      {people.map((p) => (
                        <option key={p.id} value={p.id}>
                          {p.name}
                        </option>
                      ))}
                    </select>
                  </Field>
                )}
              </>
            )}
          </Section>

          <Section icon="calendar" title="Follow-ups" description="A to-do on the record, due the next working morning at 10:00." single>
            <Group label="Add a follow-up when the outcome is">
              <div className="chips">
                {OUTCOMES.filter(([k]) => k !== 'unreachable').map(([key, label]) => (
                  <label key={key} className={`chip-toggle${value.task_outcomes.includes(key) ? ' on' : ''}`}>
                    <input type="checkbox" checked={value.task_outcomes.includes(key)} onChange={(e) => toggle('task_outcomes', key, e.target.checked)} />
                    {label}
                  </label>
                ))}
              </div>
            </Group>
            {value.task_outcomes.length > 0 && (
              <Field label="Assign to" hint={people.length === 0 ? 'Tick “Users (user)” on the webhook to choose someone else.' : undefined}>
                <select value={value.task_responsible} onChange={(e) => set('task_responsible', e.target.value)}>
                  <option value="">The record’s responsible person</option>
                  {people.map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.name}
                    </option>
                  ))}
                </select>
              </Field>
            )}
          </Section>

          <Section icon="coins" title="Deals and other callers" single>
            {!deals && (
              <>
                <Toggle checked={value.create_deal} onChange={(v) => set('create_deal', v)} label="Create a deal for interested leads" hint="Only when the lead has no deal yet. It gets the lead’s responsible person and the call summary." />
                {value.create_deal && (
                  <div className="section-body">
                    <Field label="Pipeline">
                      <select value={value.deal_category} onChange={(e) => setValue((old) => ({ ...old, deal_category: e.target.value, deal_stage: '' }))}>
                        {options.pipelines.map((p) => (
                          <option key={p.id} value={p.id}>
                            {p.name}
                          </option>
                        ))}
                      </select>
                    </Field>
                    <Field label="Stage">
                      <select value={value.deal_stage} onChange={(e) => set('deal_stage', e.target.value)}>
                        <option value="">Choose a stage…</option>
                        {(dealPipeline?.stages ?? []).map((st) => (
                          <option key={st.value} value={st.value}>
                            {st.label}
                          </option>
                        ))}
                      </select>
                    </Field>
                  </div>
                )}
              </>
            )}
            <Toggle
              checked={value.add_other_leads}
              onChange={(v) => set('add_other_leads', v)}
              label="Keep other callers in Bitrix24 too"
              hint="Inbound callers and leads added in VoicePilot are matched to a Bitrix24 lead or contact by phone or email, or added as a new lead after an answered call."
            />
          </Section>

          <Section
            icon="zap"
            title="Instant import (optional)"
            description="Without this, VoicePilot checks Bitrix24 for new records every few minutes. With it, new leads and deals arrive within seconds."
            single
          >
            <ol className="int-steps">
              <li>
                In Bitrix24, open <b>Developer resources</b> → <b>Other</b> → <b>Outbound webhook</b>.
              </li>
              <li>
                Paste this as the <b>Handler URL</b>:
                {integration.event_url ? <CopyField value={integration.event_url} /> : <span className="muted small"> (the server's public address isn't set)</span>}
              </li>
              <li>
                Under <b>Events</b>, choose {deals ? <code>Deal created (ONCRMDEALADD)</code> : <code>Lead created (ONCRMLEADADD)</code>} and{' '}
                {deals ? <code>Deal updated (ONCRMDEALUPDATE)</code> : <code>Lead updated (ONCRMLEADUPDATE)</code>}, then <b>Save</b>.
              </li>
              <li>Copy the <b>Application token</b> Bitrix24 shows and paste it below.</li>
            </ol>
            <Field label="Application token" hint={s.event_token_set && !clearToken ? 'A token is saved. Paste a new one to replace it.' : 'Requests without this token are refused.'}>
              <input type="password" value={eventToken} onChange={(e) => setEventToken(e.target.value)} placeholder={s.event_token_set && !clearToken ? '•••••••• (saved)' : 'Paste the application token'} autoComplete="off" spellCheck={false} />
            </Field>
            {s.event_token_set && (
              <Toggle checked={clearToken} onChange={setClearToken} label="Turn instant import off (forget the token)" />
            )}
          </Section>
        </>
      )}
    </Modal>
  )
}
