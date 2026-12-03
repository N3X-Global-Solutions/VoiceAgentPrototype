import { useEffect, useState, type ReactNode } from 'react'
import { Icon } from '@/components/Icon'
import { Modal } from '@/components/Modal'
import { Field, IconChip, Section, Spinner, Toggle } from '@/components/ui'
import { api, type Client, type HubSpotOptions, type Integration } from '@/lib/api'

type Settings = {
  source: 'all' | 'list'
  list_id: string
  new_statuses: string[]
  recent_days: number
  extra_properties: string[]
  status_map: Record<string, string>
  field_map: Record<string, string>
  log_calls: boolean
  voicepilot_fields: boolean
  task_outcomes: string[]
  create_deal: boolean
  pipeline: string
  deal_stage: string
  add_other_leads: boolean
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
const ANSWERED = OUTCOMES.filter(([k]) => k !== 'unreachable')

/** Like Field, but a div: a label around several buttons or checkboxes would pass its clicks to the first one. */
function Group({ label, hint, children }: { label: string; hint?: string; children: ReactNode }) {
  return (
    <div className="field">
      <span className="field-label">{label}</span>
      {children}
      {hint && <span className="field-hint">{hint}</span>}
    </div>
  )
}

/** HubSpot: which contacts get called, and everything that goes back to HubSpot after each call. */
export function HubSpotSettingsModal({ integration, client, onClose, onSaved, onDisconnect }: { integration: Integration; client: Client; onClose: () => void; onSaved: () => void; onDisconnect: () => void }) {
  const s = integration.settings as Partial<Settings>
  const [value, setValue] = useState<Settings>({
    source: s.source ?? 'all',
    list_id: s.list_id ?? '',
    new_statuses: s.new_statuses ?? ['', 'NEW'],
    recent_days: s.recent_days ?? 0,
    extra_properties: s.extra_properties ?? [],
    status_map: s.status_map ?? {},
    field_map: s.field_map ?? {},
    log_calls: s.log_calls ?? true,
    voicepilot_fields: s.voicepilot_fields ?? true,
    task_outcomes: s.task_outcomes ?? ['interested', 'callback'],
    create_deal: s.create_deal ?? false,
    pipeline: s.pipeline ?? '',
    deal_stage: s.deal_stage ?? '',
    add_other_leads: s.add_other_leads ?? true,
  })
  const [options, setOptions] = useState<HubSpotOptions | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const captures = [...new Set(client.agents.flatMap((a) => a.config.capture_fields.map((f) => f.name)))]
  const set = <K extends keyof Settings>(key: K, v: Settings[K]) => setValue((old) => ({ ...old, [key]: v }))

  useEffect(() => {
    api
      .integrationOptions<HubSpotOptions>(integration.id)
      .then((o) => {
        setOptions(o)
        // A deal needs a pipeline and stage: preselect the first ones.
        setValue((old) => (old.pipeline || !o.pipelines[0] ? old : { ...old, pipeline: o.pipelines[0].id, deal_stage: o.pipelines[0].stages[0]?.id ?? '' }))
      })
      .catch((e) => setError(e instanceof Error ? e.message : String(e)))
  }, [integration.id])

  const save = async () => {
    if (value.source === 'list' && !value.list_id) return setError('Choose the HubSpot list whose contacts get called.')
    setSaving(true)
    setError('')
    try {
      await api.updateIntegration(integration.id, value)
      onSaved()
      onClose()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
      setSaving(false)
    }
  }

  const statuses = options?.statuses ?? []
  const toggle = (list: string[], item: string, on: boolean) => (on ? [...list, item] : list.filter((x) => x !== item))
  const pipeline = options?.pipelines.find((p) => p.id === value.pipeline)
  const propLabel = (name: string) => options?.properties.find((p) => p.name === name)?.label ?? name
  const addable = (options?.properties ?? []).filter((p) => !value.extra_properties.includes(p.name))
  const listMode = value.source === 'list'

  return (
    <Modal
      size="md"
      title="HubSpot settings"
      subtitle={integration.account}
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
            <button className="btn btn-primary" onClick={save} disabled={saving || !options}>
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
          {options.problems.map((p) => (
            <p key={p} className="int-note tone-amber">
              {p}
            </p>
          ))}

          <Section icon="idCard" title="Which HubSpot contacts get called" description="New contacts arrive on your Leads page as new, so your campaigns call them. Others come in for reference only." single>
            <div className="choice-cards">
              <button type="button" className={`choice${!listMode ? ' active' : ''}`} onClick={() => set('source', 'all')}>
                <IconChip icon="users" />
                <div>
                  <strong>All contacts</strong>
                  <span className="desc">New contacts with one of the Lead statuses below get called.</span>
                </div>
              </button>
              <button type="button" className={`choice${listMode ? ' active' : ''}`} onClick={() => set('source', 'list')} disabled={options.lists.length === 0}>
                <IconChip icon="list" />
                <div>
                  <strong>One HubSpot list</strong>
                  <span className="desc">{options.lists.length ? 'Contacts added to the list get called. Your list is the call queue.' : 'No contact lists found in this HubSpot account.'}</span>
                </div>
              </button>
            </div>

            {listMode ? (
              <Field label="List" hint="Contacts only come in from this list. Changing it starts a fresh import.">
                <select value={value.list_id} onChange={(e) => set('list_id', e.target.value)}>
                  <option value="">Choose a list…</option>
                  {options.lists.map((l) => (
                    <option key={l.id} value={l.id}>
                      {l.name}
                      {l.size != null ? ` · ${l.size} contact${l.size === 1 ? '' : 's'}` : ''}
                      {l.type === 'DYNAMIC' ? ' · active' : ''}
                    </option>
                  ))}
                </select>
              </Field>
            ) : (
              <div className="chips">
                {[{ value: '', label: 'No status set' }, ...statuses].map((st) => (
                  <label key={st.value || 'none'} className={`chip-toggle${value.new_statuses.includes(st.value) ? ' on' : ''}`}>
                    <input type="checkbox" checked={value.new_statuses.includes(st.value)} onChange={(e) => set('new_statuses', toggle(value.new_statuses, st.value, e.target.checked))} />
                    {st.label}
                  </label>
                ))}
              </div>
            )}

            <Field
              label={listMode ? 'Contacts already in the list' : 'Contacts already in HubSpot'}
              hint={listMode ? 'Members from before you chose the list come in as “Already in CRM” and aren’t called, unless they joined recently.' : 'Contacts from before you connected come in as “Already in CRM” and aren’t called, unless they were created recently.'}
            >
              <select value={value.recent_days} onChange={(e) => set('recent_days', Number(e.target.value))}>
                <option value={0}>Don’t call them</option>
                {[1, 3, 7, 14, 30].map((d) => (
                  <option key={d} value={d}>
                    Also call those {listMode ? 'added' : 'created'} in the {d === 1 ? 'last day' : `last ${d} days`}
                  </option>
                ))}
              </select>
            </Field>

            <Group label="Also bring in these HubSpot fields" hint="They become {{variables}} your agents can use, e.g. a product the contact asked about. Company, job title, city, state, country and website come in already.">
              <div className="chips">
                {value.extra_properties.map((name) => (
                  <span key={name} className="chip-toggle on">
                    {propLabel(name)}
                    <button type="button" className="chip-x" aria-label={`Remove ${propLabel(name)}`} onClick={() => set('extra_properties', value.extra_properties.filter((x) => x !== name))}>
                      <Icon name="x" size={12} />
                    </button>
                  </span>
                ))}
                {value.extra_properties.length < 20 && addable.length > 0 && (
                  <select className="chip-select" value="" onChange={(e) => e.target.value && set('extra_properties', [...value.extra_properties, e.target.value])} aria-label="Add a HubSpot field">
                    <option value="">Add a field…</option>
                    {addable.map((p) => (
                      <option key={p.name} value={p.name}>
                        {p.label}
                      </option>
                    ))}
                  </select>
                )}
              </div>
            </Group>
          </Section>

          <Section icon="refresh" title="After each call, update HubSpot" description="What gets written to the contact once the call is analysed, or once a campaign stops trying." single>
            <Toggle checked={value.log_calls} onChange={(v) => set('log_calls', v)} label="Log each call on the contact’s timeline" hint="As a HubSpot call with the outcome, summary, duration and numbers." />
            <div className="map-rows">
              {OUTCOMES.map(([key, label]) => (
                <div key={key} className="map-row">
                  <span>{label}</span>
                  <Icon name="arrowRight" size={14} />
                  <select value={value.status_map[key] ?? ''} onChange={(e) => set('status_map', { ...value.status_map, [key]: e.target.value })} aria-label={`Lead status for ${label}`}>
                    <option value="">Don’t change the Lead status</option>
                    {statuses.map((st) => (
                      <option key={st.value} value={st.value}>
                        {st.label}
                      </option>
                    ))}
                  </select>
                </div>
              ))}
            </div>
            <Toggle
              checked={value.voicepilot_fields}
              onChange={(v) => set('voicepilot_fields', v)}
              label="Keep VoicePilot fields on each contact"
              hint="Last call outcome, summary, last called, attempts, call-back time and appointment, in a “VoicePilot” group. Use them in HubSpot filters, lists and reports."
            />
          </Section>

          <Section icon="check" title="Follow-ups" description="Hand warm leads to your team inside HubSpot." single>
            <Group label="Create a follow-up task for the contact’s owner when the caller is" hint="Due the next working morning, with the call summary.">
              <div className="chips">
                {ANSWERED.map(([key, label]) => (
                  <label key={key} className={`chip-toggle${value.task_outcomes.includes(key) ? ' on' : ''}`}>
                    <input type="checkbox" checked={value.task_outcomes.includes(key)} onChange={(e) => set('task_outcomes', toggle(value.task_outcomes, key, e.target.checked))} />
                    {label}
                  </label>
                ))}
              </div>
            </Group>
            <Toggle
              checked={value.create_deal}
              onChange={(v) => set('create_deal', v)}
              label="Create a deal when the caller is interested"
              hint={options.pipelines.length ? 'Only if the contact has no deal yet. Owned by the contact’s owner.' : 'No deal pipelines found in this HubSpot account.'}
            />
            {value.create_deal && options.pipelines.length > 0 && (
              <div className="map-rows">
                <div className="map-row">
                  <span>Pipeline</span>
                  <Icon name="arrowRight" size={14} />
                  <select
                    value={value.pipeline}
                    onChange={(e) => {
                      const p = options.pipelines.find((x) => x.id === e.target.value)
                      setValue({ ...value, pipeline: e.target.value, deal_stage: p?.stages[0]?.id ?? '' })
                    }}
                    aria-label="Deal pipeline"
                  >
                    {options.pipelines.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.label}
                      </option>
                    ))}
                  </select>
                </div>
                <div className="map-row">
                  <span>Stage</span>
                  <Icon name="arrowRight" size={14} />
                  <select value={value.deal_stage} onChange={(e) => set('deal_stage', e.target.value)} aria-label="Deal stage">
                    {(pipeline?.stages ?? []).map((st) => (
                      <option key={st.id} value={st.id}>
                        {st.label}
                      </option>
                    ))}
                  </select>
                </div>
              </div>
            )}
          </Section>

          <Section icon="list" title="Captured details to HubSpot fields" description="Details your agents capture after calls (agent → Behaviour → After the call) can fill contact fields." single>
            {captures.length === 0 ? (
              <p className="muted small">None of your agents capture extra details yet. Add some on an agent’s Behaviour tab, e.g. budget or preferred location.</p>
            ) : (
              <div className="map-rows">
                {captures.map((name) => (
                  <div key={name} className="map-row">
                    <code className="var-chip">{name}</code>
                    <Icon name="arrowRight" size={14} />
                    <select value={value.field_map[name] ?? ''} onChange={(e) => set('field_map', { ...value.field_map, [name]: e.target.value })} aria-label={`HubSpot field for ${name}`}>
                      <option value="">Don’t send to HubSpot</option>
                      {options.fields.map((f) => (
                        <option key={f.name} value={f.name}>
                          {f.label}
                          {f.type === 'number' ? ' (number)' : ''}
                        </option>
                      ))}
                    </select>
                  </div>
                ))}
              </div>
            )}
          </Section>

          <Section icon="inbound" title="Callers who aren’t in HubSpot" single>
            <Toggle
              checked={value.add_other_leads}
              onChange={(v) => set('add_other_leads', v)}
              label="Add them to HubSpot after an answered call"
              hint="Inbound callers and leads you added here are matched to a HubSpot contact by phone or email, or added as a new contact, and their calls are logged."
            />
          </Section>
        </>
      )}
    </Modal>
  )
}
