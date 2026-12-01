import { useState } from 'react'
import { Icon } from '@/components/Icon'
import { Modal } from '@/components/Modal'
import { Avatar, Badge, CopyField, EmptyState, Field, Spinner, Tabs } from '@/components/ui'
import { api, type Client, type ClientFields, type ClientLogin } from '@/lib/api'
import { formatDate, timeAgo } from '@/lib/format'

export type ClientModalTab = 'access' | 'profile'

const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/

/** Admin: a client's portal logins (who can sign in, with what) and its company profile. */
export function ClientModal({
  client,
  initialTab = 'access',
  onClose,
  onChanged,
}: {
  client: Client
  initialTab?: ClientModalTab
  onClose: () => void
  onChanged: () => Promise<void> | void
}) {
  const [tab, setTab] = useState<ClientModalTab>(initialTab)
  const logins = client.logins ?? []

  return (
    <Modal
      size="md"
      title={client.name}
      subtitle={`${client.industry || 'Client'} · onboarded ${formatDate(client.created_at)}`}
      leading={<Avatar name={client.name} seed={client.id} square />}
      onClose={onClose}
    >
      <div className="modal-tabs">
        <Tabs
          items={[
            { id: 'access', label: 'Portal access', icon: 'lock', count: logins.length },
            { id: 'profile', label: 'Company profile', icon: 'building' },
          ]}
          value={tab}
          onChange={setTab}
        />
      </div>
      {tab === 'access' ? <AccessTab client={client} onChanged={onChanged} /> : <ProfileTab client={client} onChanged={onChanged} />}
    </Modal>
  )
}

function AccessTab({ client, onChanged }: { client: Client; onChanged: () => Promise<void> | void }) {
  const logins = client.logins ?? []
  const [adding, setAdding] = useState(logins.length === 0)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')

  const run = async (key: string, fn: () => Promise<unknown>) => {
    setBusy(key)
    setError('')
    try {
      await fn()
      await onChanged()
      return true
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
      return false
    } finally {
      setBusy('')
    }
  }

  return (
    <div className="access">
      <p className="muted small access-intro">
        <Icon name="shield" size={13} /> A client login sees only {client.name}'s agents, phone numbers and calls. They can't see costs, providers or other clients.
      </p>
      {error && (
        <div className="banner tone-red" style={{ margin: 0 }}>
          <Icon name="alert" size={15} /> <span className="grow">{error}</span>
        </div>
      )}
      {logins.length === 0 && !adding && (
        <EmptyState icon="lock" tone="amber" title="No portal login">
          {client.name} can't sign in yet.
        </EmptyState>
      )}
      <ul className="login-list">
        {logins.map((l) => (
          <LoginItem key={l.id} client={client} login={l} busy={busy} run={run} />
        ))}
      </ul>
      {adding ? (
        <NewLogin
          client={client}
          busy={busy === 'add'}
          onCancel={logins.length ? () => setAdding(false) : undefined}
          onAdd={async (input) => {
            if (await run('add', () => api.addLogin(client.id, input))) setAdding(false)
          }}
        />
      ) : (
        <button className="btn btn-secondary btn-sm" style={{ alignSelf: 'flex-start' }} onClick={() => setAdding(true)}>
          <Icon name="plus" size={14} /> Add another login
        </button>
      )}
    </div>
  )
}

function LoginItem({
  client,
  login,
  busy,
  run,
}: {
  client: Client
  login: ClientLogin
  busy: string
  run: (key: string, fn: () => Promise<unknown>) => Promise<boolean>
}) {
  const [editing, setEditing] = useState(false)
  const [email, setEmail] = useState(login.email)
  const [name, setName] = useState(login.name)
  const [setting, setSetting] = useState(false)
  const [newPw, setNewPw] = useState('')
  const [copied, setCopied] = useState(false)
  const placeholder = login.email.endsWith('@voicepilot.local')
  const share = `VoicePilot sign-in for ${client.name}\n${window.location.origin}\nEmail: ${login.email}\nPassword: ${login.temp_password}`

  return (
    <li className={`login-item${login.active ? '' : ' disabled'}`}>
      <div className="login-top">
        <Avatar name={login.name || login.email} seed={login.id} size="sm" />
        <div className="grow" style={{ minWidth: 0 }}>
          <div className="cell-title truncate">{login.email}</div>
          <div className="cell-sub">
            {login.name || 'No name'} · {login.last_login_at ? `signed in ${timeAgo(login.last_login_at)}` : 'never signed in'}
          </div>
        </div>
        {login.active ? (
          <Badge tone={login.last_login_at ? 'green' : 'blue'} dot>
            {login.last_login_at ? 'Active' : 'Invited'}
          </Badge>
        ) : (
          <Badge tone="gray">Disabled</Badge>
        )}
      </div>

      {placeholder && !editing && (
        <p className="line-detail tone-amber">This is a placeholder email. Change it to the client's real email so they can recognise it.</p>
      )}

      {editing ? (
        <div className="login-form-grid">
          <Field label="Email">
            <input type="email" value={email} onChange={(e) => setEmail(e.target.value)} autoFocus />
          </Field>
          <Field label="Name">
            <input value={name} onChange={(e) => setName(e.target.value)} />
          </Field>
          <div className="row wide" style={{ justifyContent: 'flex-end', gap: 8 }}>
            <button className="btn btn-ghost btn-sm" onClick={() => setEditing(false)}>
              Cancel
            </button>
            <button
              className="btn btn-primary btn-sm"
              disabled={!EMAIL_RE.test(email.trim()) || busy === `edit-${login.id}`}
              onClick={async () => {
                if (await run(`edit-${login.id}`, () => api.updateLogin(login.id, { email: email.trim(), name: name.trim(), active: login.active }))) setEditing(false)
              }}
            >
              {busy === `edit-${login.id}` ? <Spinner /> : null} Save
            </button>
          </div>
        </div>
      ) : login.temp_password ? (
        <div className="login-pw">
          <span className="field-label">Password (until they change it)</span>
          <CopyField value={login.temp_password} />
        </div>
      ) : (
        <p className="muted small" style={{ margin: 0 }}>
          <Icon name="check" size={13} /> The client has set their own password.
        </p>
      )}

      {setting && (
        <div className="login-form-grid">
          <Field label="New password" hint="Blank: generate one. At least 8 characters." wide>
            <input value={newPw} onChange={(e) => setNewPw(e.target.value)} placeholder="Generate one for me" autoComplete="new-password" autoFocus />
          </Field>
          <div className="row wide" style={{ justifyContent: 'flex-end', gap: 8 }}>
            <button className="btn btn-ghost btn-sm" onClick={() => setSetting(false)}>
              Cancel
            </button>
            <button
              className="btn btn-primary btn-sm"
              disabled={(newPw.length > 0 && newPw.length < 8) || busy === `pw-${login.id}`}
              onClick={async () => {
                if (await run(`pw-${login.id}`, () => api.resetLoginPassword(login.id, newPw))) {
                  setSetting(false)
                  setNewPw('')
                }
              }}
            >
              {busy === `pw-${login.id}` ? <Spinner /> : null} Set password
            </button>
          </div>
        </div>
      )}

      {!editing && !setting && (
        <div className="login-actions">
          {login.temp_password && login.active && (
            <button
              className="btn btn-soft btn-sm"
              onClick={() =>
                void navigator.clipboard?.writeText(share).then(() => {
                  setCopied(true)
                  setTimeout(() => setCopied(false), 1600)
                })
              }
            >
              <Icon name={copied ? 'check' : 'copy'} size={14} /> {copied ? 'Copied' : 'Copy sign-in details'}
            </button>
          )}
          <button className="btn btn-ghost btn-sm" onClick={() => setEditing(true)}>
            <Icon name="mail" size={14} /> Edit
          </button>
          <button className="btn btn-ghost btn-sm" onClick={() => setSetting(true)} title="Set or generate a new password. Signs the client out.">
            <Icon name="lock" size={14} /> Reset password
          </button>
          <button
            className="btn btn-ghost btn-sm"
            disabled={busy === `active-${login.id}`}
            onClick={() => {
              if (login.active && !confirm(`Disable ${login.email}? They are signed out and can't sign in until you enable it again.`)) return
              void run(`active-${login.id}`, () => api.updateLogin(login.id, { email: login.email, name: login.name, active: !login.active }))
            }}
          >
            <Icon name={login.active ? 'eyeOff' : 'eye'} size={14} /> {login.active ? 'Disable' : 'Enable'}
          </button>
          <button
            className="btn btn-danger btn-sm btn-icon"
            title={`Remove ${login.email}`}
            disabled={busy === `del-${login.id}`}
            onClick={() => {
              if (!confirm(`Remove the login ${login.email}? ${client.name} keeps its agents and numbers.`)) return
              void run(`del-${login.id}`, () => api.deleteLogin(login.id))
            }}
          >
            <Icon name="trash" size={14} />
          </button>
        </div>
      )}
    </li>
  )
}

function NewLogin({
  client,
  busy,
  onCancel,
  onAdd,
}: {
  client: Client
  busy: boolean
  onCancel?: () => void
  onAdd: (input: { email: string; name: string; password: string }) => void
}) {
  const [email, setEmail] = useState(client.logins?.length ? '' : client.contact_email)
  const [name, setName] = useState(client.logins?.length ? '' : client.contact_name)
  const [password, setPassword] = useState('')
  const ok = (!email.trim() || EMAIL_RE.test(email.trim())) && (password.length === 0 || password.length >= 8)

  return (
    <div className="login-item new">
      <strong className="small">New login</strong>
      <div className="login-form-grid">
        <Field label="Email" hint="Blank: a placeholder you can change later.">
          <input type="email" value={email} onChange={(e) => setEmail(e.target.value)} placeholder="owner@company.com" />
        </Field>
        <Field label="Name">
          <input value={name} onChange={(e) => setName(e.target.value)} placeholder={client.name} />
        </Field>
        <Field label="Password" hint="Blank: generate one. At least 8 characters." wide>
          <input value={password} onChange={(e) => setPassword(e.target.value)} placeholder="Generate one for me" autoComplete="new-password" />
        </Field>
        <div className="row wide" style={{ justifyContent: 'flex-end', gap: 8 }}>
          {onCancel && (
            <button className="btn btn-ghost btn-sm" onClick={onCancel}>
              Cancel
            </button>
          )}
          <button className="btn btn-primary btn-sm" disabled={!ok || busy} onClick={() => onAdd({ email: email.trim(), name: name.trim(), password })}>
            {busy ? <Spinner /> : <Icon name="plus" size={14} />} Create login
          </button>
        </div>
      </div>
    </div>
  )
}

function ProfileTab({ client, onChanged }: { client: Client; onChanged: () => Promise<void> | void }) {
  const initial: ClientFields = {
    name: client.name,
    industry: client.industry,
    contact_name: client.contact_name,
    contact_phone: client.contact_phone,
    contact_email: client.contact_email ?? '',
    notes: client.notes,
  }
  const [value, setValue] = useState<ClientFields>(initial)
  const [saving, setSaving] = useState(false)
  const [message, setMessage] = useState<{ text: string; error?: boolean } | null>(null)
  const dirty = JSON.stringify(value) !== JSON.stringify(initial)

  const save = async () => {
    setSaving(true)
    setMessage(null)
    try {
      await api.updateClient(client.id, value)
      await onChanged()
      setMessage({ text: 'Saved.' })
    } catch (e) {
      setMessage({ text: e instanceof Error ? e.message : String(e), error: true })
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="section-body profile-form">
      <Field label="Company name *">
        <input value={value.name} onChange={(e) => setValue({ ...value, name: e.target.value })} />
      </Field>
      <Field label="Industry">
        <input value={value.industry} onChange={(e) => setValue({ ...value, industry: e.target.value })} />
      </Field>
      <Field label="Contact person">
        <input value={value.contact_name} onChange={(e) => setValue({ ...value, contact_name: e.target.value })} />
      </Field>
      <Field label="Contact phone">
        <input value={value.contact_phone} onChange={(e) => setValue({ ...value, contact_phone: e.target.value })} inputMode="tel" />
      </Field>
      <Field label="Contact email" wide hint="For your records. The portal login email is set under Portal access.">
        <input type="email" value={value.contact_email} onChange={(e) => setValue({ ...value, contact_email: e.target.value })} />
      </Field>
      <Field label="Notes" wide hint="Only administrators see these.">
        <textarea rows={3} value={value.notes} onChange={(e) => setValue({ ...value, notes: e.target.value })} />
      </Field>
      <div className="row wide" style={{ justifyContent: 'flex-end', gap: 10 }}>
        {message && <span className={message.error ? 'error-text small' : 'muted small'}>{message.text}</span>}
        <button className="btn btn-ghost btn-sm" disabled={!dirty || saving} onClick={() => setValue(initial)}>
          Discard
        </button>
        <button className="btn btn-primary btn-sm" disabled={!dirty || saving || !value.name.trim()} onClick={save}>
          {saving ? <Spinner /> : null} Save profile
        </button>
      </div>
    </div>
  )
}
