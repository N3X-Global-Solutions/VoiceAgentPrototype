import { useEffect, useState } from 'react'
import { Modal } from '@/components/Modal'
import { Badge, EmptyState, IconChip, Spinner } from '@/components/ui'
import { api, type Integration, type SyncActivity } from '@/lib/api'
import { timeAgo } from '@/lib/format'

const STATUS = {
  pending: { tone: 'amber', label: 'Waiting' },
  done: { tone: 'green', label: 'Sent' },
  failed: { tone: 'red', label: 'Failed' },
} as const

/** What was sent back to the CRM or sheet after calls, or posted to Slack (last 30). */
export function ActivityModal({ integration, onClose }: { integration: Integration; onClose: () => void }) {
  const [items, setItems] = useState<SyncActivity[] | null>(null)
  const [error, setError] = useState('')

  useEffect(() => {
    let cancelled = false
    const load = () =>
      api
        .integrationActivity(integration.id)
        .then((r) => !cancelled && setItems(r))
        .catch((e) => !cancelled && setError(e instanceof Error ? e.message : String(e)))
    void load()
    const t = setInterval(load, 8000)
    return () => {
      cancelled = true
      clearInterval(t)
    }
  }, [integration.id])

  const r = integration.last_sync_result
  const chat = integration.provider === 'slack'
  return (
    <Modal size="md" title={`${integration.name} activity`} subtitle={integration.account} leading={<IconChip icon="history" />} onClose={onClose}>
      <div className="credit-form">
        {integration.last_sync_at && (
          <p className="muted small" style={{ margin: 0 }}>
            Last import {timeAgo(integration.last_sync_at)}: {r.fetched ?? 0} checked, {r.added ?? 0} added ({r.new ?? 0} new to call), {r.updated ?? 0} updated
            {r.no_phone ? `, ${r.no_phone} skipped without a phone number` : ''}.
          </p>
        )}
        <span className="field-label">{chat ? 'Posted to Slack' : 'Results sent back after calls'}</span>
      </div>
      {error && <p className="error-text" style={{ padding: '0 20px' }}>{error}</p>}
      {!items ? (
        <div className="splash" style={{ minHeight: 160 }}>
          <Spinner />
        </div>
      ) : items.length === 0 ? (
        <EmptyState icon="history" tone="gray" title="Nothing sent yet">
          {chat ? 'Call summaries and updates appear here as they are posted, within a minute of each call.' : `After a lead from ${integration.name} is called, the result is sent back here within a minute.`}
        </EmptyState>
      ) : (
        <ul className="activity-list">
          {items.map((a) => (
            <li key={a.id}>
              <Badge tone={STATUS[a.status].tone} dot>
                {STATUS[a.status].label}
              </Badge>
              <span className="grow" style={{ minWidth: 0 }}>
                <span className="cell-title">{a.lead_name}</span>
                <span className="cell-sub" style={{ display: 'block' }}>
                  {a.kind === 'unreachable' ? 'Never answered · ' : ''}
                  {a.kind === 'missed' ? 'Not answered · ' : ''}
                  {a.message || (a.status === 'pending' ? 'Sending…' : '')}
                  {a.status === 'pending' && a.attempts > 0 ? ` (try ${a.attempts + 1})` : ''}
                </span>
              </span>
              <span className="muted small nowrap">{timeAgo(a.updated_at)}</span>
            </li>
          ))}
        </ul>
      )}
    </Modal>
  )
}
