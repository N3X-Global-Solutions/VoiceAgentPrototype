import { useState } from 'react'
import { Modal } from '@/components/Modal'
import { Field, IconChip, Spinner } from '@/components/ui'
import { api, type Integration } from '@/lib/api'

/** The scopes the private app needs (keep in step with TOKEN_SCOPES in backend/app/integrations/hubspot.py). */
const SCOPES = [
  'crm.objects.contacts.read',
  'crm.objects.contacts.write',
  'crm.schemas.contacts.read',
  'crm.schemas.contacts.write',
  'crm.lists.read',
  'crm.objects.deals.read',
  'crm.objects.deals.write',
]

/** Connect HubSpot by pasting a private app's access token instead of signing in. */
export function HubSpotTokenModal({ clientId, renewing, onClose, onConnected }: { clientId: string; renewing?: boolean; onClose: () => void; onConnected: (i: Integration) => void }) {
  const [token, setToken] = useState('')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [copied, setCopied] = useState(false)

  const save = async () => {
    setSaving(true)
    setError('')
    try {
      onConnected(await api.connectHubSpotToken(clientId, token.trim()))
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setSaving(false)
    }
  }

  const copyScopes = () => {
    void navigator.clipboard?.writeText(SCOPES.join('\n')).then(() => {
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    })
  }

  return (
    <Modal
      size="md"
      title={renewing ? 'Paste a new HubSpot token' : 'Connect HubSpot with an access token'}
      subtitle="Use a private app from your HubSpot account instead of signing in"
      leading={<IconChip icon="lock" tone="brand" />}
      onClose={onClose}
      footer={
        <>
          <span className="error-text">{error}</span>
          <span className="row" style={{ gap: 8, flexWrap: 'nowrap' }}>
            <button className="btn btn-ghost" onClick={onClose}>
              Cancel
            </button>
            <button className="btn btn-primary" onClick={() => void save()} disabled={saving || token.trim().length < 10}>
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
          if (!saving && token.trim().length >= 10) void save()
        }}
      >
        <ol className="int-steps">
          <li>
            In HubSpot, open <b>Settings → Integrations → Private Apps</b> (in newer accounts: <b>Development → Legacy apps</b>) and click <b>Create a private app</b>.
          </li>
          <li>
            Name it <b>VoicePilot</b>. On the <b>Scopes</b> tab, tick these:
            <span className="int-scopes">
              {SCOPES.map((s) => (
                <code key={s}>{s}</code>
              ))}
              <button type="button" className="btn btn-ghost btn-sm" onClick={copyScopes}>
                {copied ? 'Copied' : 'Copy list'}
              </button>
            </span>
          </li>
          <li>
            Click <b>Create app</b>, then on the <b>Auth</b> tab click <b>Show token</b> and copy it.
          </li>
        </ol>
        <Field label="Access token" hint="It starts with “pat-”. It's stored encrypted and only used to read and update your HubSpot contacts.">
          <input
            type="password"
            value={token}
            onChange={(e) => setToken(e.target.value)}
            placeholder="pat-na1-…"
            autoComplete="off"
            spellCheck={false}
            autoFocus
          />
        </Field>
        <p className="muted small" style={{ margin: 0 }}>
          Contact changes in HubSpot are picked up every few minutes (instant updates need the sign-in). To stop access later, disconnect here and delete the private app in HubSpot.
        </p>
      </form>
    </Modal>
  )
}
