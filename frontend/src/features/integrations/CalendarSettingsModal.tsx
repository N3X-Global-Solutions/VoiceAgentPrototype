import { useEffect, useState } from 'react'
import { Modal } from '@/components/Modal'
import { Field, IconChip, Section, Spinner, Toggle } from '@/components/ui'
import { api, type CalendarOptions, type Client, type Integration } from '@/lib/api'
import { DAY_NAMES } from '@/lib/leads'

type Settings = {
  calendar_id: string
  duration_minutes: number
  day_start: string
  day_end: string
  days: number[]
  horizon_days: number
  agent_ids: string[]
  event_title: string
}

/** Google Calendar: where bookings go, when people can book, and which agents may book. */
export function CalendarSettingsModal({ integration, client, onClose, onSaved, onDisconnect }: { integration: Integration; client: Client; onClose: () => void; onSaved: () => void; onDisconnect: () => void }) {
  const s = integration.settings as Partial<Settings>
  const [value, setValue] = useState<Settings>({
    calendar_id: s.calendar_id ?? 'primary',
    duration_minutes: s.duration_minutes ?? 30,
    day_start: s.day_start ?? '10:00',
    day_end: s.day_end ?? '19:00',
    days: s.days ?? [0, 1, 2, 3, 4, 5],
    horizon_days: s.horizon_days ?? 7,
    agent_ids: s.agent_ids ?? [],
    event_title: s.event_title ?? 'Appointment: {name}',
  })
  const [calendars, setCalendars] = useState<CalendarOptions['calendars'] | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const set = <K extends keyof Settings>(k: K, v: Settings[K]) => setValue((x) => ({ ...x, [k]: v }))
  const allAgents = value.agent_ids.length === 0

  useEffect(() => {
    api
      .integrationOptions<CalendarOptions>(integration.id)
      .then((o) => setCalendars(o.calendars))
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

  return (
    <Modal
      size="md"
      title="Google Calendar settings"
      subtitle={integration.account}
      leading={<IconChip icon="calendar" tone="blue" />}
      onClose={onClose}
      footer={
        <>
          <span className="row" style={{ gap: 10, minWidth: 0 }}>
            <button className="btn btn-ghost btn-sm int-disconnect" type="button" onClick={onDisconnect}>
              Disconnect
            </button>
            <span className="error-text">{error}</span>
          </span>
          <span className="row" style={{ gap: 8, flexWrap: 'nowrap' }}>
            <button className="btn btn-ghost" onClick={onClose}>
              Cancel
            </button>
            <button className="btn btn-primary" onClick={save} disabled={saving || value.days.length === 0 || (!allAgents && value.agent_ids.length === 0)}>
              {saving ? <Spinner /> : null} Save
            </button>
          </span>
        </>
      }
    >
      <Section icon="calendar" title="Bookings" description="Agents offer free times from this calendar and add the appointment to it.">
        <Field label="Calendar" wide>
          {calendars ? (
            <select value={value.calendar_id} onChange={(e) => set('calendar_id', e.target.value)}>
              {!calendars.some((c) => c.id === value.calendar_id) && <option value={value.calendar_id}>{value.calendar_id === 'primary' ? 'Main calendar' : value.calendar_id}</option>}
              {calendars.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name}
                  {c.primary ? ' (main)' : ''}
                </option>
              ))}
            </select>
          ) : (
            <Spinner />
          )}
        </Field>
        <Field label="Appointment length">
          <select value={value.duration_minutes} onChange={(e) => set('duration_minutes', Number(e.target.value))}>
            {[15, 20, 30, 45, 60, 90, 120].map((m) => (
              <option key={m} value={m}>
                {m < 60 ? `${m} minutes` : `${m / 60} hour${m === 60 ? '' : 's'}`}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Book up to">
          <select value={value.horizon_days} onChange={(e) => set('horizon_days', Number(e.target.value))}>
            {[1, 3, 7, 14, 30].map((d) => (
              <option key={d} value={d}>
                {d === 1 ? 'Tomorrow' : `${d} days ahead`}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Bookable from" hint="India time">
          <input type="time" value={value.day_start} onChange={(e) => set('day_start', e.target.value)} />
        </Field>
        <Field label="Until">
          <input type="time" value={value.day_end} onChange={(e) => set('day_end', e.target.value)} />
        </Field>
        <Field label="Days" wide>
          <div className="chips">
            {DAY_NAMES.map((d, i) => (
              <label key={d} className={`chip-toggle${value.days.includes(i) ? ' on' : ''}`}>
                <input type="checkbox" checked={value.days.includes(i)} onChange={(e) => set('days', e.target.checked ? [...value.days, i].sort() : value.days.filter((x) => x !== i))} />
                {d}
              </label>
            ))}
          </div>
        </Field>
        <Field label="Event title" wide hint="{name} becomes the caller's name.">
          <input value={value.event_title} onChange={(e) => set('event_title', e.target.value)} />
        </Field>
      </Section>
      <Section icon="bot" title="Agents that can book" single>
        <Toggle checked={allAgents} onChange={(v) => set('agent_ids', v ? [] : client.agents.map((a) => a.id))} label="All agents" hint="Including agents you add later." />
        {!allAgents && (
          <div className="chips">
            {client.agents.map((a) => (
              <label key={a.id} className={`chip-toggle${value.agent_ids.includes(a.id) ? ' on' : ''}`}>
                <input type="checkbox" checked={value.agent_ids.includes(a.id)} onChange={(e) => set('agent_ids', e.target.checked ? [...value.agent_ids, a.id] : value.agent_ids.filter((x) => x !== a.id))} />
                {a.name}
              </label>
            ))}
          </div>
        )}
        <p className="muted small">On a call, the agent checks free times, offers two or three, and books the one the caller picks. Try it in the agent’s Chat playground.</p>
      </Section>
    </Modal>
  )
}
