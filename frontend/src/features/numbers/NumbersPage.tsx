import { useState } from 'react'
import { Icon } from '@/components/Icon'
import { Badge, EmptyState, IconChip, PageHead } from '@/components/ui'
import { PhoneLinesModal } from '@/features/clients/PhoneLinesModal'
import type { Client, Health } from '@/lib/api'
import { formatDate, timeAgo } from '@/lib/format'
import { LINE_STATUS, PROVIDER_NAME } from '@/lib/phoneLines'

/** Client portal: the client's own Exotel/Plivo numbers, which agent answers each, and their status. */
export function NumbersPage({ client, health, onChanged }: { client: Client | undefined; health: Health | null; onChanged: () => Promise<void> | void }) {
  const [open, setOpen] = useState<{ lineId?: string; add?: boolean } | null>(null)
  if (!client) return null
  const lines = client.phone_lines
  const agentName = (id: string) => client.agents.find((a) => a.id === id)?.name

  return (
    <>
      <PageHead
        eyebrow="Workspace"
        title="Phone numbers"
        description="Your own Exotel or Plivo numbers. Choose which agent answers each one; outbound test calls can use any of them."
        actions={
          <button className="btn btn-primary" onClick={() => setOpen({ add: true })}>
            <Icon name="plus" /> Add number
          </button>
        }
      />

      {lines.length === 0 ? (
        <div className="card">
          <EmptyState
            icon="phone"
            title="No phone numbers yet"
            action={
              <button className="btn btn-primary" onClick={() => setOpen({ add: true })}>
                <Icon name="plus" /> Add number
              </button>
            }
          >
            Add your Exotel or Plivo number so your agents answer calls to it and can call customers from it. Calls are billed to your own provider account.
          </EmptyState>
        </div>
      ) : (
        <div className="number-grid">
          {lines.map((l) => {
            const st = LINE_STATUS[l.status]
            const answeredBy = agentName(l.inbound_agent_id)
            return (
              <button key={l.id} className="number-card" onClick={() => setOpen({ lineId: l.id })}>
                <div className="top">
                  <IconChip icon="phone" tone={st.tone} />
                  <div className="grow" style={{ minWidth: 0 }}>
                    <h3 className="mono truncate">{l.number}</h3>
                    <span className="muted small">
                      {PROVIDER_NAME[l.provider]}
                      {l.label ? ` · ${l.label}` : ''}
                    </span>
                  </div>
                  <Badge tone={st.tone} dot>
                    {st.label}
                  </Badge>
                </div>
                <div className="answers">
                  <Icon name="inbound" size={14} />
                  {answeredBy ? (
                    <span>
                      Answered by <b>{answeredBy}</b>
                    </span>
                  ) : (
                    <span className="muted">No agent answers: calls are declined</span>
                  )}
                </div>
                {l.status !== 'ok' && l.status_detail && <p className={`line-detail tone-${st.tone}`}>{l.status_detail}</p>}
                <div className="foot">
                  <span>{l.checked_at ? `Checked ${timeAgo(l.checked_at)}` : `Added ${formatDate(l.created_at)}`}</span>
                  <span className="open">
                    Manage <Icon name="arrowRight" size={14} />
                  </span>
                </div>
              </button>
            )
          })}
        </div>
      )}

      {open && <PhoneLinesModal key={client.id} client={client} health={health} initialLineId={open.lineId} startNew={open.add} onClose={() => setOpen(null)} onChanged={onChanged} />}
    </>
  )
}
