import { useEffect, useState } from 'react'
import { Icon } from '@/components/Icon'
import { Modal } from '@/components/Modal'
import { Field, IconChip, Section, Spinner } from '@/components/ui'
import { api, type CalendlyEventType, type CalendlyOptions, type Client, type Integration } from '@/lib/api'
import { BookingAgents } from './BookingAgents'

type Settings = { event_type: string; horizon_days: number; agent_ids: string[] }

/** Calendly: which event type agents book callers into, how far ahead, and which agents may book. */
export function CalendlySettingsModal({
  integration,
  client,
  googleToo,
  onClose,
  onSaved,
  onDisconnect,
}: {
  integration: Integration
  client: Client
  googleToo: boolean
  onClose: () => void
  onSaved: () => void
  onDisconnect: () => void
}) {
  const s = integration.settings as Partial<Settings>
  const [value, setValue] = useState<Settings>({ event_type: s.event_type ?? '', horizon_days: s.horizon_days ?? 7, agent_ids: s.agent_ids ?? [] })
  const [types, setTypes] = useState<CalendlyEventType[] | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const set = <K extends keyof Settings>(k: K, v: Settings[K]) => setValue((x) => ({ ...x, [k]: v }))

  useEffect(() => {
    api
      .integrationOptions<CalendlyOptions>(integration.id)
      .then((o) => {
        setTypes(o.event_types)
        const bookable = o.event_types.filter((t) => !t.problem)
        if (bookable.length === 1) setValue((x) => (x.event_type ? x : { ...x, event_type: bookable[0].uri }))
      })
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

  const bookable = types?.filter((t) => !t.problem) ?? []
  const blocked = types?.filter((t) => t.problem) ?? []
  const current = bookable.find((t) => t.uri === value.event_type)

  return (
    <Modal
      size="md"
      title="Calendly settings"
      subtitle={integration.account}
      leading={<IconChip icon="calendar" tone="blue" />}
      onClose={onClose}
      footer={
        <>
          <span className="row" style={{ gap: 10, minWidth: 0 }}>
            <button className="btn btn-ghost btn-sm int-disconnect" type="button" onClick={onDisconnect}>
              Disconnect
            </button>
            {types && <span className="error-text">{error}</span>}
          </span>
          <span className="row" style={{ gap: 8, flexWrap: 'nowrap' }}>
            <button className="btn btn-ghost" onClick={onClose}>
              Cancel
            </button>
            <button className="btn btn-primary" onClick={save} disabled={saving || !current}>
              {saving ? <Spinner /> : null} Save
            </button>
          </span>
        </>
      }
    >
      {!types ? (
        <div className="splash" style={{ minHeight: 200 }}>
          {error ? <span className="error-text">{error}</span> : <Spinner />}
        </div>
      ) : (
        <>
          <Section icon="calendar" title="Bookings" description="Agents offer free times from this Calendly event type and book the caller into it. Your hours, buffers and limits come from Calendly.">
            {bookable.length === 0 ? (
              <div className="inline-alert">
                <Icon name="alert" size={15} />
                None of your Calendly event types can be booked on a call. In Calendly, create one without payment or required questions, then open these settings again.
              </div>
            ) : (
              <>
                <Field label="Event type" wide>
                  <select value={current ? value.event_type : ''} onChange={(e) => set('event_type', e.target.value)}>
                    {!current && (
                      <option value="" disabled>
                        Choose an event type
                      </option>
                    )}
                    {bookable.map((t) => (
                      <option key={t.uri} value={t.uri}>
                        {t.name} · {t.duration} min
                      </option>
                    ))}
                  </select>
                </Field>
                <Field label="Meeting location" wide hint="Set on the event type in Calendly. On phone calls, agents pick “you call them” when it’s offered.">
                  <div className="cal-location">
                    <span>{current?.location ?? '–'}</span>
                    {current?.scheduling_url && (
                      <a href={current.scheduling_url} target="_blank" rel="noreferrer">
                        Open in Calendly
                      </a>
                    )}
                  </div>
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
              </>
            )}
            {blocked.length > 0 && (
              <div className="muted small wide cal-blocked">
                Not listed, because agents can’t book them on a call:
                <ul>
                  {blocked.map((t) => (
                    <li key={t.uri}>
                      <strong>{t.name}</strong>: {t.problem.charAt(0).toLowerCase() + t.problem.slice(1)}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </Section>
          <BookingAgents client={client} value={value.agent_ids} onChange={(ids) => set('agent_ids', ids)}>
            <p className="muted small">
              Calendly emails the caller a confirmation, so agents ask for their email address (or use the one on the lead). Try it in an agent’s Chat playground.
              {googleToo && ' Google Calendar is connected too: agents that can book with both use Calendly.'}
            </p>
          </BookingAgents>
        </>
      )}
    </Modal>
  )
}
