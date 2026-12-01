import { useState } from 'react'
import { useSession } from '@/app/session'
import { Icon } from '@/components/Icon'
import { Modal } from '@/components/Modal'
import { Badge, CopyField, EmptyState, IconChip, Spinner } from '@/components/ui'
import { api, type Client, type Health, type PhoneLine, type PhoneLineInput } from '@/lib/api'
import { LINE_STATUS, PROVIDER_NAME, emptyLineInput, lineInputValid } from '@/lib/phoneLines'
import { PhoneLineFields } from './PhoneLineFields'

/** A client's own Exotel/Plivo numbers: list, add, edit, re-check and remove. */
export function PhoneLinesModal({
  client,
  health,
  initialLineId,
  startNew,
  onClose,
  onChanged,
}: {
  client: Client
  health: Health | null
  initialLineId?: string
  startNew?: boolean // open straight on the "add a number" form
  onClose: () => void
  onChanged: () => Promise<void> | void
}) {
  const initial = initialLineId ? client.phone_lines.find((l) => l.id === initialLineId) : undefined
  // null = the list; 'new' = the add form; a line = its edit form.
  const [editing, setEditing] = useState<PhoneLine | 'new' | null>(initial ?? (startNew || !client.phone_lines.length ? 'new' : null))
  const [busy, setBusy] = useState('')
  const [notice, setNotice] = useState('')
  const { isAdmin } = useSession()
  const lines = client.phone_lines
  const agentName = (id: string) => client.agents.find((a) => a.id === id)?.name

  const run = async (key: string, fn: () => Promise<void>) => {
    setBusy(key)
    setNotice('')
    try {
      await fn()
      await onChanged()
    } catch (e) {
      setNotice(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy('')
    }
  }

  if (editing) {
    return (
      <LineForm
        client={client}
        health={health}
        line={editing === 'new' ? null : editing}
        onCancel={() => (lines.length ? setEditing(null) : onClose())}
        onClose={onClose}
        onSaved={async (saved) => {
          await onChanged()
          // Fully working: back to the list. Otherwise the form shows what to fix.
          if (saved.status === 'ok') {
            setEditing(null)
            setNotice(`${saved.number} is connected.`)
          }
        }}
      />
    )
  }

  return (
    <Modal
      size="md"
      title="Phone numbers"
      subtitle={isAdmin ? `${client.name} · the client's own Exotel or Plivo numbers` : 'Your own Exotel or Plivo numbers'}
      leading={<IconChip icon="phone" tone="brand" />}
      onClose={onClose}
      footer={
        <>
          <span>Calls on these numbers are billed to {isAdmin ? "the client's" : 'your'} own provider account.</span>
          <button className="btn btn-primary btn-sm" onClick={() => setEditing('new')}>
            <Icon name="plus" size={14} /> Add number
          </button>
        </>
      }
    >
      {notice && (
        <div className="banner" style={{ margin: '16px 20px 0' }}>
          <Icon name="alert" size={15} /> {notice}
        </div>
      )}
      {lines.length === 0 ? (
        <EmptyState icon="phone" title="No numbers yet">
          Add {isAdmin ? "the client's" : 'your'} Exotel or Plivo number so {isAdmin ? 'their' : 'your'} agents call from it and answer calls to it.
        </EmptyState>
      ) : (
        <ul className="line-list">
          {lines.map((line) => {
            const st = LINE_STATUS[line.status]
            const answeredBy = agentName(line.inbound_agent_id)
            return (
              <li key={line.id}>
                <div className="line-main">
                  <div className="grow" style={{ minWidth: 0 }}>
                    <div className="row" style={{ gap: 8 }}>
                      <span className="cell-title mono">{line.number}</span>
                      {line.label && <span className="muted small">{line.label}</span>}
                    </div>
                    <div className="row" style={{ gap: 6, marginTop: 6 }}>
                      <Badge tone="gray">{PROVIDER_NAME[line.provider]}</Badge>
                      <Badge tone={st.tone} dot title={line.status_detail}>
                        {st.label}
                      </Badge>
                      <span className="muted small">
                        <Icon name="inbound" size={12} /> {answeredBy ? `Answered by ${answeredBy}` : 'No agent answers calls'}
                      </span>
                    </div>
                  </div>
                  <div className="row" style={{ gap: 6, flexWrap: 'nowrap' }}>
                    <button className="btn btn-ghost btn-sm" disabled={!!busy} onClick={() => run(`check-${line.id}`, () => api.checkPhoneLine(line.id).then(() => {}))}>
                      {busy === `check-${line.id}` ? <Spinner /> : <Icon name="activity" size={14} />} Check
                    </button>
                    <button className="btn btn-secondary btn-sm" disabled={!!busy} onClick={() => setEditing(line)}>
                      Edit
                    </button>
                    <button
                      className="btn btn-danger btn-sm btn-icon"
                      disabled={!!busy}
                      title={`Remove ${line.number}`}
                      onClick={() => {
                        const extra = line.provider === 'plivo' ? ' The number gets back the Plivo application it had before.' : ''
                        if (!confirm(`Remove ${line.number} from ${client.name}?${extra}`)) return
                        void run(`delete-${line.id}`, async () => {
                          const r = await api.deletePhoneLine(line.id)
                          if (r.warning) alert(r.warning)
                        })
                      }}
                    >
                      {busy === `delete-${line.id}` ? <Spinner /> : <Icon name="trash" size={14} />}
                    </button>
                  </div>
                </div>
                {line.status_detail && line.status !== 'ok' && <p className={`line-detail tone-${st.tone}`}>{line.status_detail}</p>}
                {line.provider === 'exotel' && <ExotelSetup line={line} />}
              </li>
            )
          })}
        </ul>
      )}
    </Modal>
  )
}

/** Exotel has no API to point a number at us: the client pastes this URL into their call flow. */
export function ExotelSetup({ line }: { line: PhoneLine }) {
  if (!line.urls.voicebot) {
    return <p className="line-detail tone-amber">This number's Voicebot URL appears once the server has a public https address (PUBLIC_BASE_URL).</p>
  }
  return (
    <div className="line-setup">
      <span className="field-label">Voicebot applet URL</span>
      <CopyField value={line.urls.voicebot} />
      <span className="field-hint">
        In Exotel's App Bazaar, add a Voicebot applet with this URL to the flow, and set the flow on this ExoPhone. Use the same flow's ID for outbound calls.
      </span>
    </div>
  )
}

function LineForm({
  client,
  health,
  line,
  onCancel,
  onClose,
  onSaved,
}: {
  client: Client
  health: Health | null
  line: PhoneLine | null
  onCancel: () => void
  onClose: () => void
  onSaved: (line: PhoneLine) => Promise<void>
}) {
  const [value, setValue] = useState<PhoneLineInput>(() =>
    line
      ? {
          provider: line.provider,
          label: line.label,
          number: line.number,
          inbound_agent_id: line.inbound_agent_id,
          settings: { ...line.settings },
          secrets: {}, // blank = keep the saved ones
          price_per_min: line.price_per_min,
          pulse_secs: line.pulse_secs,
        }
      : emptyLineInput(client.agents[0]?.id ?? ''),
  )
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  // After a save that didn't fully work, stay on the form and show why.
  const [result, setResult] = useState<PhoneLine | null>(null)

  const { isAdmin } = useSession()
  const exotel = value.provider === 'exotel'
  const valid = lineInputValid(value, line)

  const save = async () => {
    setSaving(true)
    setError('')
    try {
      const saved = line ? await api.updatePhoneLine(line.id, value) : await api.addPhoneLine(client.id, value)
      if (saved.status !== 'ok') setResult(saved)
      await onSaved(saved)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setSaving(false)
    }
  }

  if (result) {
    const st = LINE_STATUS[result.status]
    return (
      <Modal
        size="md"
        title={`${result.number} saved`}
        subtitle={client.name}
        leading={<IconChip icon="phone" tone={st.tone} />}
        onClose={onClose}
        footer={
          <>
            <span />
            <button className="btn btn-primary btn-sm" onClick={onCancel}>
              Done
            </button>
          </>
        }
      >
        <div className="credit-form">
          <div className={`banner tone-${st.tone}`} style={{ margin: 0 }}>
            <Icon name="alert" size={15} /> {result.status_detail || st.label}
          </div>
          {result.provider === 'exotel' && <ExotelSetup line={result} />}
        </div>
      </Modal>
    )
  }

  return (
    <Modal
      size="md"
      title={line ? `Edit ${line.number}` : 'Add a phone number'}
      subtitle={isAdmin ? `${client.name} · their own ${exotel ? 'Exotel' : 'Plivo'} account` : `Your own ${exotel ? 'Exotel' : 'Plivo'} account`}
      leading={<IconChip icon="phone" tone="brand" />}
      onClose={onClose}
      footer={
        <>
          <span className="error-text">{error}</span>
          <span className="row" style={{ gap: 8, flexWrap: 'nowrap' }}>
            <button className="btn btn-ghost" onClick={onCancel}>
              Cancel
            </button>
            <button className="btn btn-primary" onClick={save} disabled={saving || !valid}>
              {saving ? (
                <>
                  <Spinner /> Checking…
                </>
              ) : (
                'Save and check'
              )}
            </button>
          </span>
        </>
      }
    >
      <div className="section-body line-form">
        <PhoneLineFields value={value} onChange={setValue} agents={client.agents} existing={line} health={health} showRates={isAdmin} autoFocus />
      </div>
    </Modal>
  )
}
