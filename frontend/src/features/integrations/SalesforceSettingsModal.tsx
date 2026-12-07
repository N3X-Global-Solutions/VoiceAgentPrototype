import { useEffect, useState, type ReactNode } from 'react'
import { Icon } from '@/components/Icon'
import { Modal } from '@/components/Modal'
import { Field, IconChip, Section, Spinner, Toggle } from '@/components/ui'
import { api, type Client, type Integration, type SalesforceField, type SalesforceOptions } from '@/lib/api'

type Settings = {
  source: 'all' | 'campaign'
  campaign_id: string
  new_statuses: string[]
  recent_days: number
  extra_fields: string[]
  status_map: Record<string, string>
  field_map: Record<string, string>
  vp_map: Record<string, string>
  log_calls: boolean
  mark_dnc: boolean
  rate_hot: boolean
  task_outcomes: string[]
  member_status: string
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

// Which kinds of Lead field each value can go into (matches app/integrations/salesforce.py).
const TEXT = ['string', 'textarea', 'phone', 'email', 'url']
const NUMBER = ['double', 'int', 'currency', 'percent', 'long']
const OURS: { key: string; label: string; types: string[] }[] = [
  { key: 'outcome', label: 'Last call outcome', types: [...TEXT, 'picklist'] },
  { key: 'summary', label: 'Call summary', types: ['string', 'textarea'] },
  { key: 'last_called', label: 'Last called', types: ['datetime', 'date'] },
  { key: 'attempts', label: 'Call attempts', types: NUMBER },
  { key: 'callback_time', label: 'Call-back time', types: ['string', 'textarea'] },
  { key: 'appointment', label: 'Appointment', types: ['string', 'textarea'] },
]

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

function FieldSelect({ value, fields, empty, label, onChange }: { value: string; fields: SalesforceField[]; empty: string; label: string; onChange: (v: string) => void }) {
  return (
    <select value={value} onChange={(e) => onChange(e.target.value)} aria-label={label}>
      <option value="">{empty}</option>
      {fields.map((f) => (
        <option key={f.name} value={f.name}>
          {f.label}
          {NUMBER.includes(f.type) ? ' (number)' : f.type === 'date' || f.type === 'datetime' ? ' (date)' : ''}
        </option>
      ))}
    </select>
  )
}

/** Salesforce: which leads get called, and everything that goes back to Salesforce after each call. */
export function SalesforceSettingsModal({ integration, client, onClose, onSaved, onDisconnect }: { integration: Integration; client: Client; onClose: () => void; onSaved: () => void; onDisconnect: () => void }) {
  const s = integration.settings as Partial<Settings>
  const [value, setValue] = useState<Settings>({
    source: s.source ?? 'all',
    campaign_id: s.campaign_id ?? '',
    new_statuses: s.new_statuses ?? ['Open - Not Contacted'],
    recent_days: s.recent_days ?? 0,
    extra_fields: s.extra_fields ?? [],
    status_map: s.status_map ?? {},
    field_map: s.field_map ?? {},
    vp_map: s.vp_map ?? {},
    log_calls: s.log_calls ?? true,
    mark_dnc: s.mark_dnc ?? true,
    rate_hot: s.rate_hot ?? false,
    task_outcomes: s.task_outcomes ?? ['interested', 'callback'],
    member_status: s.member_status ?? '',
    add_other_leads: s.add_other_leads ?? true,
  })
  const [options, setOptions] = useState<SalesforceOptions | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const captures = [...new Set(client.agents.flatMap((a) => a.config.capture_fields.map((f) => f.name)))]
  const set = <K extends keyof Settings>(key: K, v: Settings[K]) => setValue((old) => ({ ...old, [key]: v }))

  useEffect(() => {
    api
      .integrationOptions<SalesforceOptions>(integration.id)
      .then(setOptions)
      .catch((e) => setError(e instanceof Error ? e.message : String(e)))
  }, [integration.id])

  const save = async () => {
    if (value.source === 'campaign' && !value.campaign_id) return setError('Choose the Salesforce campaign whose members get called.')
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
  const fieldLabel = (name: string) => options?.properties.find((p) => p.name === name)?.label ?? name
  const addable = (options?.properties ?? []).filter((p) => !value.extra_fields.includes(p.name))
  const campaignMode = value.source === 'campaign'
  const campaign = options?.campaigns.find((c) => c.id === value.campaign_id)
  const plainFields = (options?.fields ?? []).filter((f) => TEXT.includes(f.type) || NUMBER.includes(f.type))

  const chooseCampaign = (id: string) => {
    const c = options?.campaigns.find((x) => x.id === id)
    // Mark answered members with the campaign's first "responded" status, unless one is already chosen there.
    const keep = c?.statuses.some((st) => st.label === value.member_status)
    setValue({ ...value, campaign_id: id, member_status: keep ? value.member_status : (c?.statuses.find((st) => st.responded)?.label ?? '') })
  }

  return (
    <Modal
      size="md"
      title="Salesforce settings"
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

          <Section icon="idCard" title="Which Salesforce records get called" description="New leads arrive on your Leads page as new, so your campaigns call them. Others come in for reference only." single>
            <div className="choice-cards">
              <button type="button" className={`choice${!campaignMode ? ' active' : ''}`} onClick={() => set('source', 'all')}>
                <IconChip icon="users" />
                <div>
                  <strong>All open leads</strong>
                  <span className="desc">New leads with one of the Lead Statuses below get called.</span>
                </div>
              </button>
              <button type="button" className={`choice${campaignMode ? ' active' : ''}`} onClick={() => set('source', 'campaign')} disabled={options.campaigns.length === 0}>
                <IconChip icon="megaphone" />
                <div>
                  <strong>One Salesforce campaign</strong>
                  <span className="desc">{options.campaigns.length ? 'Leads and contacts added to the campaign get called. Your campaign is the call queue.' : 'No campaigns found in this Salesforce org.'}</span>
                </div>
              </button>
            </div>

            {campaignMode ? (
              <Field label="Campaign" hint="Records only come in from this campaign. Changing it starts a fresh import.">
                <select value={value.campaign_id} onChange={(e) => chooseCampaign(e.target.value)}>
                  <option value="">Choose a campaign…</option>
                  {options.campaigns.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.name} · {c.size} member{c.size === 1 ? '' : 's'}
                      {c.active ? '' : ' · inactive'}
                    </option>
                  ))}
                </select>
              </Field>
            ) : (
              <div className="chips">
                {statuses.map((st) => (
                  <label key={st.value} className={`chip-toggle${value.new_statuses.includes(st.value) ? ' on' : ''}`}>
                    <input type="checkbox" checked={value.new_statuses.includes(st.value)} onChange={(e) => set('new_statuses', toggle(value.new_statuses, st.value, e.target.checked))} />
                    {st.label}
                  </label>
                ))}
              </div>
            )}

            <Field
              label={campaignMode ? 'People already in the campaign' : 'Leads already in Salesforce'}
              hint={
                campaignMode
                  ? 'Members from before you chose the campaign come in as “Already in CRM” and aren’t called, unless they were added recently.'
                  : 'Leads from before you connected come in as “Already in CRM” and aren’t called, unless they were created recently. Leads marked Do Not Call in Salesforce are never called.'
              }
            >
              <select value={value.recent_days} onChange={(e) => set('recent_days', Number(e.target.value))}>
                <option value={0}>Don’t call them</option>
                {[1, 3, 7, 14, 30].map((d) => (
                  <option key={d} value={d}>
                    Also call those {campaignMode ? 'added' : 'created'} in the {d === 1 ? 'last day' : `last ${d} days`}
                  </option>
                ))}
              </select>
            </Field>

            <Group label="Also bring in these Lead fields" hint="They become {{variables}} your agents can use, e.g. a product the lead asked about. Company, title, city, state, country, website, lead source and industry come in already.">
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
                  <select className="chip-select" value="" onChange={(e) => e.target.value && set('extra_fields', [...value.extra_fields, e.target.value])} aria-label="Add a Salesforce field">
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

          <Section
            icon="refresh"
            title="After each call, update Salesforce"
            description={
              campaignMode
                ? 'What gets written once the call is analysed, or once a campaign stops trying. Lead Status and Lead fields apply to leads; contacts in the campaign get the call, follow-up tasks and Do Not Call.'
                : 'What gets written once the call is analysed, or once a campaign stops trying.'
            }
            single
          >
            <Toggle checked={value.log_calls} onChange={(v) => set('log_calls', v)} label="Log each call as a completed activity" hint="A Call task on the lead or contact, with the outcome, summary and duration." />
            <div className="map-rows">
              {OUTCOMES.map(([key, label]) => (
                <div key={key} className="map-row">
                  <span>{label}</span>
                  <Icon name="arrowRight" size={14} />
                  <select value={value.status_map[key] ?? ''} onChange={(e) => set('status_map', { ...value.status_map, [key]: e.target.value })} aria-label={`Lead Status for ${label}`}>
                    <option value="">Don’t change the Lead Status</option>
                    {statuses.map((st) => (
                      <option key={st.value} value={st.value}>
                        {st.label}
                      </option>
                    ))}
                  </select>
                </div>
              ))}
            </div>
            <Toggle checked={value.mark_dnc} onChange={(v) => set('mark_dnc', v)} label="Tick “Do Not Call” when a caller asks not to be called" hint="On the lead or contact in Salesforce." />
            {options.has_hot && <Toggle checked={value.rate_hot} onChange={(v) => set('rate_hot', v)} label="Rate interested leads “Hot”" hint="Sets the lead’s Rating, so your team sees them first." />}
            {campaignMode && campaign && campaign.statuses.length > 0 && (
              <Field label="Campaign member status after an answered call" hint="Updates the person’s status in the campaign, for your campaign reports.">
                <select value={value.member_status} onChange={(e) => set('member_status', e.target.value)}>
                  <option value="">Don’t change it</option>
                  {campaign.statuses.map((st) => (
                    <option key={st.label} value={st.label}>
                      {st.label}
                      {st.responded ? ' · counts as responded' : ''}
                    </option>
                  ))}
                </select>
              </Field>
            )}
          </Section>

          <Section icon="check" title="Follow-ups" description="Hand warm leads to your team inside Salesforce." single>
            <Group label="Create a follow-up task for the record’s owner when the caller is" hint="Due the next working morning, with a reminder and the call summary.">
              <div className="chips">
                {ANSWERED.map(([key, label]) => (
                  <label key={key} className={`chip-toggle${value.task_outcomes.includes(key) ? ' on' : ''}`}>
                    <input type="checkbox" checked={value.task_outcomes.includes(key)} onChange={(e) => set('task_outcomes', toggle(value.task_outcomes, key, e.target.checked))} />
                    {label}
                  </label>
                ))}
              </div>
            </Group>
          </Section>

          <Section
            icon="sliders"
            title="VoicePilot details on the lead"
            description="Keep these on each lead for Salesforce reports and list views. Pick a Lead field for each, e.g. custom fields your admin adds such as “VoicePilot Outcome”."
            single
          >
            <div className="map-rows">
              {OURS.map((o) => (
                <div key={o.key} className="map-row">
                  <span>{o.label}</span>
                  <Icon name="arrowRight" size={14} />
                  <FieldSelect
                    value={value.vp_map[o.key] ?? ''}
                    fields={options.fields.filter((f) => o.types.includes(f.type))}
                    empty="Don’t keep it"
                    label={`Salesforce field for ${o.label}`}
                    onChange={(v) => set('vp_map', { ...value.vp_map, [o.key]: v })}
                  />
                </div>
              ))}
            </div>
          </Section>

          <Section icon="list" title="Captured details to Salesforce fields" description="Details your agents capture after calls (agent → Behaviour → After the call) can fill Lead fields." single>
            {captures.length === 0 ? (
              <p className="muted small">None of your agents capture extra details yet. Add some on an agent’s Behaviour tab, e.g. budget or preferred location.</p>
            ) : (
              <div className="map-rows">
                {captures.map((name) => (
                  <div key={name} className="map-row">
                    <code className="var-chip">{name}</code>
                    <Icon name="arrowRight" size={14} />
                    <FieldSelect value={value.field_map[name] ?? ''} fields={plainFields} empty="Don’t send to Salesforce" label={`Salesforce field for ${name}`} onChange={(v) => set('field_map', { ...value.field_map, [name]: v })} />
                  </div>
                ))}
              </div>
            )}
          </Section>

          <Section icon="inbound" title="Callers who aren’t in Salesforce" single>
            <Toggle
              checked={value.add_other_leads}
              onChange={(v) => set('add_other_leads', v)}
              label="Add them to Salesforce after an answered call"
              hint="Inbound callers and leads you added here are matched to a lead or contact by phone or email, or added as a new lead, and their calls are logged."
            />
          </Section>
        </>
      )}
    </Modal>
  )
}
