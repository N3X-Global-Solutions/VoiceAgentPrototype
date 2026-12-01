import { useEffect, useState } from 'react'
import type { Navigate } from '@/app/routes'
import { Icon, type IconName } from '@/components/Icon'
import { Badge, EmptyState, IconChip, PageHead, Spinner } from '@/components/ui'
import { api, type Client, type Integration, type IntegrationCard, type IntegrationProvider } from '@/lib/api'
import { timeAgo } from '@/lib/format'
import { ActivityModal } from './ActivityModal'
import { CalendarSettingsModal } from './CalendarSettingsModal'
import { SheetsSettingsModal } from './SheetsSettingsModal'
import { ZohoSettingsModal } from './ZohoSettingsModal'

const INFO: Record<IntegrationProvider, { icon: IconName; tone: 'brand' | 'blue' | 'green'; what: string; does: string[] }> = {
  zoho_crm: {
    icon: 'idCard',
    tone: 'brand',
    what: 'Bring in leads from Zoho CRM and update them after every call.',
    does: ['New Zoho leads arrive on the Leads page within minutes', 'Lead Status, a call summary note and captured details go back to Zoho'],
  },
  google_sheets: {
    icon: 'list',
    tone: 'green',
    what: 'Use a Google Sheet as your lead list.',
    does: ['Rows added to the sheet arrive as new leads', 'Each row gets the call status and summary written back'],
  },
  google_calendar: {
    icon: 'calendar',
    tone: 'blue',
    what: 'Let your agents book appointments during calls.',
    does: ['Agents check free times in your calendar', 'Bookings appear in your calendar with the caller’s details'],
  },
}

const SOON = [
  { name: 'HubSpot', what: 'Contacts in, call results back.' },
  { name: 'Salesforce', what: 'Leads in, call results back.' },
]

function syncLine(i: Integration) {
  if (i.provider === 'google_calendar') return i.settings.calendar_id ? `Booking in ${String(i.settings.calendar_id) === 'primary' ? 'your main calendar' : String(i.settings.calendar_id)}` : ''
  if (i.provider === 'google_sheets' && !i.settings.spreadsheet_id) return 'Choose the sheet in Settings to start importing.'
  if (!i.last_sync_at) return 'First import in progress…'
  const r = i.last_sync_result
  const added = r.added ? ` · ${r.added} added${r.new ? ` (${r.new} new to call)` : ''}` : ''
  return `Checked ${timeAgo(i.last_sync_at)}${added}`
}

/** Client portal: connect Zoho CRM, Google Sheets and Google Calendar. */
export function IntegrationsPage({ clients, notice, navigate }: { clients: Client[]; notice?: { ok: boolean; text: string }; navigate: Navigate }) {
  const client = clients[0] // client logins only: their own client
  const [cards, setCards] = useState<IntegrationCard[] | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState('')
  const [open, setOpen] = useState<{ kind: 'settings' | 'activity'; integration: Integration } | null>(null)
  const [banner, setBanner] = useState(notice)

  const [tick, setTick] = useState(0)
  const reload = () => setTick((n) => n + 1)
  const clientId = client?.id

  useEffect(() => {
    if (!clientId) return
    let cancelled = false
    const load = () =>
      api
        .integrations(clientId)
        .then((r) => {
          if (cancelled) return
          setCards(r)
          setError('')
        })
        .catch((e) => !cancelled && setError(e instanceof Error ? e.message : String(e)))
    void load()
    const t = setInterval(load, 15000) // first import after connecting, sync status
    return () => {
      cancelled = true
      clearInterval(t)
    }
  }, [clientId, tick])

  useEffect(() => {
    // Back from a sign-in: show the result once, and tidy the address bar.
    if (notice) navigate({ page: 'integrations' }, { replace: true })
  }, [notice, navigate])

  const run = async (key: string, fn: () => Promise<unknown>) => {
    setBusy(key)
    setError('')
    try {
      await fn()
      reload()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy('')
    }
  }

  const connect = (provider: IntegrationProvider) =>
    run(`connect-${provider}`, async () => {
      const { url } = await api.connectIntegration(provider, client!.id)
      window.location.assign(url)
    })

  if (!client) return null

  const connectedName = (p: string) => cards?.find((c) => c.provider === p)?.name ?? p

  return (
    <>
      <PageHead
        eyebrow="Connect"
        title="Integrations"
        description="Connect the tools you already use. Leads flow in from your CRM or sheet, results flow back after every call, and agents can book into your calendar."
      />

      {banner && (
        <div className={`banner ${banner.ok ? 'tone-green' : 'tone-red'}`}>
          <Icon name={banner.ok ? 'check' : 'alert'} />
          <span className="grow">{banner.ok ? `${connectedName(banner.text)} is connected. Open Settings to choose how it works.` : banner.text}</span>
          <button className="btn btn-ghost btn-sm btn-icon" onClick={() => setBanner(undefined)} aria-label="Dismiss">
            <Icon name="x" size={14} />
          </button>
        </div>
      )}
      {error && (
        <div className="banner tone-red">
          <Icon name="alert" /> <span className="grow">{error}</span>
        </div>
      )}

      {!cards ? (
        <div className="splash" style={{ minHeight: 240 }}>
          <Spinner />
        </div>
      ) : (
        <div className="integration-grid">
          {cards.map((card) => {
            const info = INFO[card.provider]
            const i = card.integration
            const broken = i?.status === 'error'
            return (
              <div key={card.provider} className={`card integration-card${i ? ' on' : ''}`}>
                <div className="top">
                  <IconChip icon={info.icon} tone={info.tone} size="lg" />
                  <div className="grow" style={{ minWidth: 0 }}>
                    <h3>{card.name}</h3>
                    {i ? (
                      <span className="row" style={{ gap: 6 }}>
                        <Badge tone={broken ? 'red' : 'green'} dot>
                          {broken ? 'Needs attention' : 'Connected'}
                        </Badge>
                        {i.account && <span className="muted small truncate">{i.account}</span>}
                      </span>
                    ) : (
                      <span className="muted small">{info.what}</span>
                    )}
                  </div>
                </div>

                {!i && (
                  <ul className="integration-does">
                    {info.does.map((d) => (
                      <li key={d}>
                        <Icon name="check" size={13} /> {d}
                      </li>
                    ))}
                  </ul>
                )}
                {i && !broken && <p className="muted small">{syncLine(i)}</p>}
                {i && (i.last_error || broken) && <p className="line-detail tone-red">{i.last_error || 'Connect again.'}</p>}

                <div className="integration-actions">
                  {!i ? (
                    card.available ? (
                      <button className="btn btn-primary" disabled={!!busy} onClick={() => void connect(card.provider)}>
                        {busy === `connect-${card.provider}` ? <Spinner /> : <Icon name="link" size={15} />} Connect
                      </button>
                    ) : (
                      <span className="muted small">Not set up on this server yet. Ask your administrator.</span>
                    )
                  ) : (
                    <>
                      <button className="btn btn-secondary btn-sm" onClick={() => setOpen({ kind: 'settings', integration: i })}>
                        <Icon name="settings" size={14} /> Settings
                      </button>
                      {card.provider !== 'google_calendar' && (
                        <>
                          <button className="btn btn-ghost btn-sm" disabled={!!busy || broken} onClick={() => void run(`sync-${i.id}`, () => api.syncIntegration(i.id))}>
                            {busy === `sync-${i.id}` ? <Spinner /> : <Icon name="refresh" size={14} />} Sync now
                          </button>
                          <button className="btn btn-ghost btn-sm" onClick={() => setOpen({ kind: 'activity', integration: i })}>
                            <Icon name="history" size={14} /> Activity
                          </button>
                        </>
                      )}
                      {broken && card.available && (
                        <button className="btn btn-primary btn-sm" disabled={!!busy} onClick={() => void connect(card.provider)}>
                          <Icon name="link" size={14} /> Connect again
                        </button>
                      )}
                      <button
                        className="btn btn-ghost btn-sm integration-disconnect"
                        disabled={!!busy}
                        onClick={() => {
                          if (!confirm(`Disconnect ${card.name}? Leads already imported stay; nothing more is imported or written back.`)) return
                          void run(`off-${i.id}`, () => api.disconnectIntegration(i.id))
                        }}
                      >
                        Disconnect
                      </button>
                    </>
                  )}
                </div>
              </div>
            )
          })}
          {SOON.map((s) => (
            <div key={s.name} className="card integration-card soon">
              <div className="top">
                <IconChip icon="link" tone="gray" size="lg" />
                <div className="grow">
                  <h3>{s.name}</h3>
                  <span className="muted small">{s.what}</span>
                </div>
              </div>
              <div className="integration-actions">
                <Badge tone="gray">Coming soon</Badge>
              </div>
            </div>
          ))}
        </div>
      )}

      {cards && cards.every((c) => !c.available) && (
        <div className="card" style={{ marginTop: 'var(--gap)' }}>
          <EmptyState icon="link" tone="gray" title="Integrations aren't set up on this server yet">
            Your administrator needs to add the Zoho and Google app keys to the server first.
          </EmptyState>
        </div>
      )}

      {open?.kind === 'activity' && <ActivityModal integration={open.integration} onClose={() => setOpen(null)} />}
      {open?.kind === 'settings' && open.integration.provider === 'zoho_crm' && (
        <ZohoSettingsModal integration={open.integration} client={client} onClose={() => setOpen(null)} onSaved={reload} />
      )}
      {open?.kind === 'settings' && open.integration.provider === 'google_sheets' && (
        <SheetsSettingsModal integration={open.integration} onClose={() => setOpen(null)} onSaved={reload} />
      )}
      {open?.kind === 'settings' && open.integration.provider === 'google_calendar' && (
        <CalendarSettingsModal integration={open.integration} client={client} onClose={() => setOpen(null)} onSaved={reload} />
      )}
    </>
  )
}
