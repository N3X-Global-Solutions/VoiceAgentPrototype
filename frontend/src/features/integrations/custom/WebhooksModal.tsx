import { Icon } from '@/components/Icon'
import { Modal } from '@/components/Modal'
import { Badge, EmptyState, IconChip, Tabs } from '@/components/ui'
import type { Client, IncomingWebhook, OutgoingWebhook, WebhookList } from '@/lib/api'
import { timeAgo } from '@/lib/format'
import { usedBy } from './text'

export type WebhookTab = 'incoming' | 'outgoing'
const MAX = 20 // per direction, as the server allows

/** The client's webhooks: URLs that bring leads in, and URLs VoicePilot sends events to. */
export function WebhooksModal({
  client,
  list,
  tab,
  onTab,
  onClose,
  onOpenIncoming,
  onOpenOutgoing,
}: {
  client: Client
  list: WebhookList
  tab: WebhookTab
  onTab: (tab: WebhookTab) => void
  onClose: () => void
  onOpenIncoming: (hook: IncomingWebhook | null) => void
  onOpenOutgoing: (hook: OutgoingWebhook | null) => void
}) {
  const label = (id: string) => list.events.find((e) => e.id === id)?.label ?? id
  const items = tab === 'incoming' ? list.incoming : list.outgoing
  const add = () => (tab === 'incoming' ? onOpenIncoming(null) : onOpenOutgoing(null))

  return (
    <Modal
      size="md"
      title="Webhooks"
      subtitle="Connect Zapier, Make, n8n or your own server"
      leading={<IconChip icon="zap" tone="brand" />}
      onClose={onClose}
      actions={
        <button className="btn btn-primary btn-sm" onClick={add} disabled={items.length >= MAX}>
          <Icon name="plus" size={14} /> {tab === 'incoming' ? 'Add incoming' : 'Add outgoing'}
        </button>
      }
    >
      <div className="modal-tabs">
        <Tabs
          items={[
            { id: 'incoming', label: 'Leads in', icon: 'inbound', count: list.incoming.length },
            { id: 'outgoing', label: 'Events out', icon: 'outbound', count: list.outgoing.length },
          ]}
          value={tab}
          onChange={onTab}
        />
      </div>

      {tab === 'incoming' ? (
        <>
          <p className="muted small ct-intro">A private URL your website form, Zapier, Make or n8n posts leads to. They arrive on your Leads page, ready to call.</p>
          {list.incoming.length === 0 ? (
            <EmptyState icon="inbound" tone="gray" title="No incoming webhooks yet">
              Add one to get a URL. Anything that can send a web request can then add leads: forms, landing pages, ad platforms, your own app.
            </EmptyState>
          ) : (
            <ul className="activity-list ct-list">
              {list.incoming.map((h) => {
                const failing = h.enabled && !!h.last_error && h.recent[0]?.ok === false
                return (
                  <li key={h.id}>
                    <button type="button" className="ct-row" onClick={() => onOpenIncoming(h)}>
                      <span className="grow" style={{ minWidth: 0 }}>
                        <span className="cell-title truncate" style={{ display: 'block' }}>
                          {h.name}
                        </span>
                        <span className="cell-sub truncate" style={{ display: 'block' }}>
                          {h.received} received · {h.leads_added} new leads{Object.keys(h.mapping).length ? ' · custom field matching' : ''}
                        </span>
                      </span>
                      <span className="ct-status">
                        {!h.enabled ? (
                          <Badge tone="gray">Off</Badge>
                        ) : failing ? (
                          <Badge tone="red" dot title={h.last_error}>
                            Last request failed
                          </Badge>
                        ) : (
                          <Badge tone="green" dot>
                            On
                          </Badge>
                        )}
                        <span className="muted small nowrap">{h.last_received_at ? `Last ${timeAgo(h.last_received_at)}` : 'Nothing received yet'}</span>
                      </span>
                      <Icon name="chevronRight" size={16} />
                    </button>
                    {failing && <p className="int-note tone-red ct-error">{h.last_error}</p>}
                  </li>
                )
              })}
            </ul>
          )}
        </>
      ) : (
        <>
          <p className="muted small ct-intro">A URL of yours that VoicePilot sends what happens to: finished and missed calls, bookings, campaigns. Each event is signed and retried if your server is down.</p>
          {list.outgoing.length === 0 ? (
            <EmptyState icon="outbound" tone="gray" title="No outgoing webhooks yet">
              Add one to send call results to your CRM, a Zapier or Make scenario, an n8n workflow or your own server.
            </EmptyState>
          ) : (
            <ul className="activity-list ct-list">
              {list.outgoing.map((h) => {
                const failing = h.enabled && h.last_status === 'error'
                return (
                  <li key={h.id}>
                    <button type="button" className="ct-row" onClick={() => onOpenOutgoing(h)}>
                      <span className="grow" style={{ minWidth: 0 }}>
                        <span className="cell-title truncate" style={{ display: 'block' }}>
                          {h.name}
                        </span>
                        <span className="cell-sub truncate mono" style={{ display: 'block' }} title={h.url}>
                          {h.url}
                        </span>
                        <span className="cell-sub truncate" style={{ display: 'block' }} title={h.events.map(label).join(', ')}>
                          <Icon name="bot" size={12} /> {usedBy(client, h.all_agents, h.agent_ids)} · {h.events.length === list.events.length ? 'All events' : h.events.map(label).join(', ')}
                        </span>
                      </span>
                      <span className="ct-status">
                        {!h.enabled ? (
                          <Badge tone="gray">Off</Badge>
                        ) : failing ? (
                          <Badge tone="red" dot title={h.last_error}>
                            Not delivering
                          </Badge>
                        ) : (
                          <Badge tone="green" dot>
                            On
                          </Badge>
                        )}
                        <span className="muted small nowrap">{h.last_delivery_at ? `Sent ${timeAgo(h.last_delivery_at)}` : 'Nothing sent yet'}</span>
                      </span>
                      <Icon name="chevronRight" size={16} />
                    </button>
                    {failing && h.last_error && <p className="int-note tone-red ct-error">{h.last_error}</p>}
                  </li>
                )
              })}
            </ul>
          )}
        </>
      )}
    </Modal>
  )
}
