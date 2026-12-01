import { useEffect, useState } from 'react'
import { Icon } from '@/components/Icon'
import { Modal } from '@/components/Modal'
import { Field, IconChip, Section, Spinner, Toggle } from '@/components/ui'
import { api, type Client, type Integration, type ZohoOptions } from '@/lib/api'

type Settings = {
  new_statuses: string[]
  recent_days: number
  status_map: Record<string, string>
  field_map: Record<string, string>
  add_notes: boolean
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

/** Zoho CRM: which leads get called, and what goes back to Zoho after each call. */
export function ZohoSettingsModal({ integration, client, onClose, onSaved, onDisconnect }: { integration: Integration; client: Client; onClose: () => void; onSaved: () => void; onDisconnect: () => void }) {
  const s = integration.settings as Partial<Settings>
  const [value, setValue] = useState<Settings>({
    new_statuses: s.new_statuses ?? ['', 'Not Contacted'],
    recent_days: s.recent_days ?? 0,
    status_map: s.status_map ?? {},
    field_map: s.field_map ?? {},
    add_notes: s.add_notes ?? true,
  })
  const [options, setOptions] = useState<ZohoOptions | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const captures = [...new Set(client.agents.flatMap((a) => a.config.capture_fields.map((f) => f.name)))]

  useEffect(() => {
    api
      .integrationOptions<ZohoOptions>(integration.id)
      .then(setOptions)
      .catch((e) => setError(e instanceof Error ? e.message : String(e)))
  }, [integration.id])

  const save = async () => {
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
  const toggleStatus = (st: string, on: boolean) => setValue({ ...value, new_statuses: on ? [...value.new_statuses, st] : value.new_statuses.filter((x) => x !== st) })

  return (
    <Modal
      size="md"
      title="Zoho CRM settings"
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
          <Section icon="idCard" title="Which Zoho leads get called" description="A lead created in Zoho with one of these statuses arrives as new, so your campaigns call it. Leads with other statuses come in for reference only." single>
            <div className="chips">
              {['', ...statuses].map((st) => (
                <label key={st || 'none'} className={`chip-toggle${value.new_statuses.includes(st) ? ' on' : ''}`}>
                  <input type="checkbox" checked={value.new_statuses.includes(st)} onChange={(e) => toggleStatus(st, e.target.checked)} />
                  {st || 'No status set'}
                </label>
              ))}
            </div>
            <Field
              label="When first connected"
              hint={
                integration.sync_cursor
                  ? 'The first import has already run; this only matters if you connect a different Zoho account.'
                  : 'Leads already in Zoho come in as “Already in CRM” and aren’t called, unless they were created recently.'
              }
            >
              <select value={value.recent_days} onChange={(e) => setValue({ ...value, recent_days: Number(e.target.value) })}>
                <option value={0}>Don’t call leads already in Zoho</option>
                {[1, 3, 7, 14, 30].map((d) => (
                  <option key={d} value={d}>
                    Also call leads created in the last {d} day{d === 1 ? '' : 's'}
                  </option>
                ))}
              </select>
            </Field>
          </Section>

          <Section icon="refresh" title="After each call, update Zoho" description="The Lead Status to set for each outcome of the call." single>
            <div className="map-rows">
              {OUTCOMES.map(([key, label]) => (
                <div key={key} className="map-row">
                  <span>{label}</span>
                  <Icon name="arrowRight" size={14} />
                  <select value={value.status_map[key] ?? ''} onChange={(e) => setValue({ ...value, status_map: { ...value.status_map, [key]: e.target.value } })} aria-label={`Status for ${label}`}>
                    <option value="">Don’t change the status</option>
                    {statuses.map((st) => (
                      <option key={st} value={st}>
                        {st}
                      </option>
                    ))}
                  </select>
                </div>
              ))}
            </div>
            <Toggle checked={value.add_notes} onChange={(v) => setValue({ ...value, add_notes: v })} label="Add the call summary as a note on the lead" hint="With the outcome, any call-back time and the details the agent captured." />
          </Section>

          <Section icon="list" title="Captured details to Zoho fields" description="Details your agents capture after calls (agent → Behaviour → After the call) can fill Zoho fields." single>
            {captures.length === 0 ? (
              <p className="muted small">None of your agents capture extra details yet. Add some on an agent’s Behaviour tab, e.g. budget or preferred location.</p>
            ) : (
              <div className="map-rows">
                {captures.map((name) => (
                  <div key={name} className="map-row">
                    <code className="var-chip">{name}</code>
                    <Icon name="arrowRight" size={14} />
                    <select value={value.field_map[name] ?? ''} onChange={(e) => setValue({ ...value, field_map: { ...value.field_map, [name]: e.target.value } })} aria-label={`Zoho field for ${name}`}>
                      <option value="">Don’t send to Zoho</option>
                      {options.fields.map((f) => (
                        <option key={f.api_name} value={f.api_name}>
                          {f.label}
                        </option>
                      ))}
                    </select>
                  </div>
                ))}
              </div>
            )}
          </Section>
        </>
      )}
    </Modal>
  )
}
