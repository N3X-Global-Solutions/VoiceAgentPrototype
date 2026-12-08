import { Icon } from '@/components/Icon'
import { Modal } from '@/components/Modal'
import { Badge, EmptyState, IconChip } from '@/components/ui'
import type { Client, CustomTool } from '@/lib/api'
import { timeAgo } from '@/lib/format'
import { usedBy } from './text'

/** The client's custom tools: what each calls, which agents use it, and whether it's working. */
export function ToolsModal({ client, tools, onClose, onOpen }: { client: Client; tools: CustomTool[]; onClose: () => void; onOpen: (tool: CustomTool | null) => void }) {
  return (
    <Modal
      size="md"
      title="Custom tools"
      subtitle="Your own APIs that agents call during calls"
      leading={<IconChip icon="wrench" tone="brand" />}
      onClose={onClose}
      actions={
        <button className="btn btn-primary btn-sm" onClick={() => onOpen(null)} disabled={tools.length >= 50}>
          <Icon name="plus" size={14} /> Add tool
        </button>
      }
    >
      {tools.length === 0 ? (
        <EmptyState icon="wrench" tone="gray" title="No custom tools yet">
          Add one to let agents look things up in your systems during a call, like an order’s status or a booking. You choose which agents can use each tool.
        </EmptyState>
      ) : (
        <ul className="activity-list ct-list">
          {tools.map((t) => (
            <li key={t.id}>
              <button type="button" className="ct-row" onClick={() => onOpen(t)}>
                <span className="grow" style={{ minWidth: 0 }}>
                  <span className="row" style={{ gap: 8 }}>
                    <code className="cell-title">{t.name}</code>
                    <Badge>{t.method}</Badge>
                  </span>
                  <span className="cell-sub truncate" style={{ display: 'block' }} title={t.description}>
                    {t.description}
                  </span>
                  <span className="cell-sub truncate" style={{ display: 'block' }}>
                    <Icon name="bot" size={12} /> {usedBy(client, t.all_agents, t.agent_ids)}
                  </span>
                </span>
                <span className="ct-status">
                  {!t.enabled ? (
                    <Badge tone="gray">Off</Badge>
                  ) : t.last_status === 'error' ? (
                    <Badge tone="red" dot title={t.last_error}>
                      Not working
                    </Badge>
                  ) : (
                    <Badge tone="green" dot>
                      On
                    </Badge>
                  )}
                  <span className="muted small nowrap">{t.last_used_at ? `Used ${timeAgo(t.last_used_at)}` : 'Not used yet'}</span>
                </span>
                <Icon name="chevronRight" size={16} />
              </button>
              {t.enabled && t.last_status === 'error' && t.last_error && <p className="int-note tone-red ct-error">{t.last_error}</p>}
            </li>
          ))}
        </ul>
      )}
    </Modal>
  )
}
