import { useState } from 'react'
import { Modal } from '@/components/Modal'
import { Field, IconChip, Spinner } from '@/components/ui'
import { api, type Integration } from '@/lib/api'

/** Connect Bitrix24 by pasting an inbound webhook URL from the client's own Bitrix24 (no app, no sign-in). */
export function BitrixConnectModal({ clientId, renewing, onClose, onConnected }: { clientId: string; renewing?: boolean; onClose: () => void; onConnected: (i: Integration) => void }) {
  const [url, setUrl] = useState('')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const ready = url.trim().length >= 20

  const save = async () => {
    setSaving(true)
    setError('')
    try {
      onConnected(await api.connectBitrix24(clientId, url.trim()))
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setSaving(false)
    }
  }

  return (
    <Modal
      size="md"
      title={renewing ? 'Paste a new Bitrix24 webhook' : 'Connect Bitrix24'}
      subtitle="With an inbound webhook from your own Bitrix24"
      leading={<IconChip icon="link" tone="brand" />}
      onClose={onClose}
      footer={
        <>
          <span className="error-text">{error}</span>
          <span className="row" style={{ gap: 8, flexWrap: 'nowrap' }}>
            <button className="btn btn-ghost" onClick={onClose}>
              Cancel
            </button>
            <button className="btn btn-primary" onClick={() => void save()} disabled={saving || !ready}>
              {saving ? <Spinner /> : null} {saving ? 'Checking…' : 'Connect'}
            </button>
          </span>
        </>
      }
    >
      <form
        className="credit-form"
        onSubmit={(e) => {
          e.preventDefault()
          if (!saving && ready) void save()
        }}
      >
        <ol className="int-steps">
          <li>
            In Bitrix24, open <b>Developer resources</b> (left menu, or Applications → Developer resources) → <b>Other</b> → <b>Inbound webhook</b>.
          </li>
          <li>
            Under <b>Assign permissions</b>, tick:
            <span className="int-scopes">
              <code>CRM (crm)</code>
              <code>Telephony (telephony)</code>
              <code>Users (user)</code>
            </span>
            CRM is required. Telephony lets VoicePilot put each call in your Bitrix24 call log; Users lets you pick who gets follow-up to-dos.
          </li>
          <li>
            Click <b>Save</b>, then copy the <b>Webhook to call REST API</b> address.
          </li>
        </ol>
        <Field
          label="Webhook URL"
          hint="It looks like https://your-company.bitrix24.com/rest/1/abc123xyz/. It works like a password: it's stored encrypted and never shown again. The webhook acts as the Bitrix24 user who created it, so use an account that can see the leads and deals you want called."
        >
          <input
            type="password"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            placeholder="https://your-company.bitrix24.com/rest/1/…/"
            autoComplete="off"
            spellCheck={false}
            autoFocus
          />
        </Field>
        <p className="muted small" style={{ margin: 0 }}>
          Changes in Bitrix24 are picked up every few minutes, or within seconds if you also add an outbound webhook (see Settings after connecting). To stop access later, disconnect here and delete the webhook in Bitrix24.
        </p>
      </form>
    </Modal>
  )
}
