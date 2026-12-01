import { useState } from 'react'
import type { Navigate } from '@/app/routes'
import { Icon } from '@/components/Icon'
import { Avatar, Dot, EmptyState, PageHead } from '@/components/ui'
import type { Client, Health } from '@/lib/api'
import { formatDate } from '@/lib/format'
import { LINE_STATUS } from '@/lib/phoneLines'
import { ClientModal, type ClientModalTab } from './ClientModal'
import { PortalBadge } from './PortalBadge'
import { PhoneLinesModal } from './PhoneLinesModal'

/** Admin: every client with its portal login, agents and own phone numbers. Onboarding is its own page. */
export function ClientsPage({
  clients,
  health,
  navigate,
  onDelete,
  onChanged,
}: {
  clients: Client[]
  health: Health | null
  navigate: Navigate
  onDelete: (client: Client) => void
  onChanged: () => Promise<void> | void
}) {
  const [query, setQuery] = useState('')
  const [numbersFor, setNumbersFor] = useState<{ clientId: string; lineId?: string } | null>(null)
  const [detailsFor, setDetailsFor] = useState<{ clientId: string; tab: ClientModalTab } | null>(null)
  // Looked up on every render, so the modals show the client as reloaded after each change.
  const numbersClient = numbersFor ? clients.find((c) => c.id === numbersFor.clientId) : undefined
  const detailsClient = detailsFor ? clients.find((c) => c.id === detailsFor.clientId) : undefined
  const q = query.trim().toLowerCase()
  const shown = clients.filter(
    (c) =>
      !q ||
      [c.name, c.industry, c.contact_name, c.contact_email, ...(c.logins ?? []).map((l) => l.email)].some((v) => v?.toLowerCase().includes(q)) ||
      c.phone_lines.some((l) => l.number.includes(q)),
  )

  return (
    <>
      <PageHead
        eyebrow="Platform"
        title="Clients"
        description="The businesses on the platform. Each has its own portal login, agents and phone numbers, and sees only its own."
        actions={
          <button className="btn btn-primary" onClick={() => navigate({ page: 'onboard' })}>
            <Icon name="plus" /> Onboard client
          </button>
        }
      />
      <div className="card">
        {clients.length === 0 ? (
          <EmptyState
            icon="users"
            title="No clients yet"
            action={
              <button className="btn btn-primary" onClick={() => navigate({ page: 'onboard' })}>
                <Icon name="plus" /> Onboard client
              </button>
            }
          >
            Onboarding sets up the client, its portal login, first agent and phone number in one flow.
          </EmptyState>
        ) : (
          <>
            <div className="table-toolbar">
              <div className="input-icon">
                <Icon name="search" size={15} />
                <input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Search clients, emails or numbers" />
              </div>
              <span className="muted small" style={{ marginLeft: 'auto' }}>
                {shown.length} of {clients.length}
              </span>
            </div>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Client</th>
                    <th>Portal login</th>
                    <th>Agents</th>
                    <th>Phone numbers</th>
                    <th>Created</th>
                    <th aria-label="Actions" />
                  </tr>
                </thead>
                <tbody>
                  {shown.map((c) => (
                    <tr key={c.id}>
                      <td>
                        <button className="client-link" onClick={() => setDetailsFor({ clientId: c.id, tab: 'profile' })} title="Company profile">
                          <Avatar name={c.name} seed={c.id} square />
                          <span>
                            <span className="cell-title" style={{ display: 'block' }}>
                              {c.name}
                            </span>
                            <span className="cell-sub">
                              {[c.industry, c.contact_name, c.contact_phone].filter(Boolean).join(' · ') || 'No details yet'}
                            </span>
                          </span>
                        </button>
                      </td>
                      <td>
                        <button className="portal-cell" onClick={() => setDetailsFor({ clientId: c.id, tab: 'access' })} title="Manage portal access">
                          <PortalBadge logins={c.logins ?? []} />
                          <span className="cell-sub truncate">{c.logins?.[0]?.email ?? 'Add a login'}</span>
                        </button>
                      </td>
                      <td>
                        <div className="chips">
                          {c.agents.map((a) => (
                            <button key={a.id} className="chip-link" onClick={() => navigate({ page: 'agent', clientId: c.id, agentId: a.id, tab: 'prompt' })}>
                              <Icon name="bot" size={12} /> {a.name}
                            </button>
                          ))}
                          <button className="chip-link add" onClick={() => navigate({ page: 'new', clientId: c.id })} title="Add an agent to this client">
                            <Icon name="plus" size={12} /> Add agent
                          </button>
                        </div>
                      </td>
                      <td>
                        <div className="chips">
                          {c.phone_lines.map((l) => (
                            <button
                              key={l.id}
                              className="chip-link"
                              onClick={() => setNumbersFor({ clientId: c.id, lineId: l.id })}
                              title={`${l.provider === 'exotel' ? 'Exotel' : 'Plivo'} · ${LINE_STATUS[l.status].label}${l.status_detail ? `: ${l.status_detail}` : ''}`}
                            >
                              <Dot tone={LINE_STATUS[l.status].tone} /> <span className="mono">{l.number}</span>
                            </button>
                          ))}
                          <button className="chip-link add" onClick={() => setNumbersFor({ clientId: c.id })} title="Manage this client's own phone numbers">
                            <Icon name={c.phone_lines.length ? 'settings' : 'plus'} size={12} /> {c.phone_lines.length ? 'Manage' : 'Add number'}
                          </button>
                        </div>
                      </td>
                      <td className="nowrap muted">{formatDate(c.created_at)}</td>
                      <td className="num">
                        <span className="row nowrap" style={{ gap: 6, flexWrap: 'nowrap', justifyContent: 'flex-end' }}>
                          <button className="btn btn-ghost btn-sm btn-icon" onClick={() => setDetailsFor({ clientId: c.id, tab: 'access' })} title={`Manage ${c.name}`}>
                            <Icon name="settings" size={14} />
                          </button>
                          <button className="btn btn-danger btn-sm btn-icon" onClick={() => onDelete(c)} title={`Delete ${c.name}`}>
                            <Icon name="trash" size={14} />
                          </button>
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {shown.length === 0 && (
              <EmptyState icon="search" tone="gray" title="No matching clients">
                Try a different search.
              </EmptyState>
            )}
          </>
        )}
      </div>
      {numbersClient && (
        <PhoneLinesModal
          key={numbersClient.id}
          client={numbersClient}
          health={health}
          initialLineId={numbersFor?.lineId}
          onClose={() => setNumbersFor(null)}
          onChanged={onChanged}
        />
      )}
      {detailsClient && detailsFor && (
        <ClientModal key={detailsClient.id} client={detailsClient} initialTab={detailsFor.tab} onClose={() => setDetailsFor(null)} onChanged={onChanged} />
      )}
    </>
  )
}
