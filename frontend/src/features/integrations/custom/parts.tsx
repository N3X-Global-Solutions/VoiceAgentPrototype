import { useState, type ReactNode } from 'react'
import { Icon } from '@/components/Icon'
import { Section, Toggle } from '@/components/ui'
import type { Client, HeaderRow } from '@/lib/api'

/** Which of the client's agents something applies to: all of them (including later ones), or the ones ticked. */
export function AgentChoice({
  client,
  all,
  ids,
  onChange,
  title,
  allHint = 'Including agents you add later.',
  children,
}: {
  client: Client
  all: boolean
  ids: string[]
  onChange: (all: boolean, ids: string[]) => void
  title: string
  allHint?: string
  children?: ReactNode
}) {
  return (
    <Section icon="bot" title={title} single>
      <Toggle checked={all} onChange={(v) => onChange(v, v ? [] : client.agents.map((a) => a.id))} label="All agents" hint={allHint} />
      {!all && (
        <>
          <div className="chips">
            {client.agents.map((a) => {
              const on = ids.includes(a.id)
              return (
                <label key={a.id} className={`chip-toggle${on ? ' on' : ''}`}>
                  <input type="checkbox" checked={on} onChange={(e) => onChange(false, e.target.checked ? [...ids, a.id] : ids.filter((x) => x !== a.id))} />
                  {a.name}
                </label>
              )
            })}
          </div>
          {ids.length === 0 && <p className="error-text small">Tick at least one agent.</p>}
        </>
      )}
      {children}
    </Section>
  )
}

/** Header rows. A locked (secret) value is stored encrypted and never shown again; left blank, the saved one is kept. */
export function HeaderRows({ rows, onChange }: { rows: HeaderRow[]; onChange: (rows: HeaderRow[]) => void }) {
  const set = (i: number, patch: Partial<HeaderRow>) => onChange(rows.map((r, j) => (j === i ? { ...r, ...patch } : r)))
  return (
    <div className="kv-rows">
      {rows.map((h, i) => (
        <div key={i} className="kv-row">
          <input
            className="mono"
            value={h.name}
            placeholder="X-Api-Key"
            aria-label="Header name"
            onChange={(e) => set(i, { name: e.target.value.replace(/[^A-Za-z0-9!#$%&'*+.^_`|~-]/g, '') })}
          />
          <input
            type={h.secret ? 'password' : 'text'}
            autoComplete="off"
            value={h.value}
            placeholder={h.secret && h.has_value ? '•••••••• saved (type to replace)' : 'Value'}
            aria-label="Header value"
            onChange={(e) => set(i, { value: e.target.value })}
          />
          <button
            type="button"
            className={`btn btn-sm btn-icon ${h.secret ? 'btn-soft' : 'btn-ghost'}`}
            title={h.secret ? 'Secret: stored encrypted and never shown again. Click to make it plain.' : 'Plain value. Click to keep it secret (for API keys and tokens).'}
            aria-label={h.secret ? 'Secret value' : 'Plain value'}
            aria-pressed={h.secret}
            onClick={() => set(i, { secret: !h.secret, value: h.secret ? '' : h.value, has_value: h.secret ? false : h.has_value })}
          >
            <Icon name={h.secret ? 'lock' : 'eye'} size={14} />
          </button>
          <button type="button" className="btn btn-ghost btn-sm btn-icon" title="Remove" aria-label="Remove header" onClick={() => onChange(rows.filter((_, j) => j !== i))}>
            <Icon name="x" size={14} />
          </button>
        </div>
      ))}
      <div>
        <button type="button" className="btn btn-soft btn-sm" disabled={rows.length >= 20} onClick={() => onChange([...rows, { name: '', value: '', secret: true }])}>
          <Icon name="plus" size={14} /> Add header
        </button>
      </div>
    </div>
  )
}

/** A secret value (a URL with a token, a signing secret): hidden until shown, and copyable. */
export function SecretText({ value, onReveal, masked }: { value: string; onReveal?: () => Promise<string>; masked: string }) {
  const [shown, setShown] = useState<string | null>(null)
  const [copied, setCopied] = useState(false)
  const [busy, setBusy] = useState(false)
  const get = async () => {
    if (value) return value
    setBusy(true)
    try {
      return (await onReveal?.()) ?? ''
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="copy-field">
      <code title={shown ?? undefined}>{shown ?? masked}</code>
      <button type="button" className="btn btn-ghost btn-sm" disabled={busy} onClick={async () => setShown(shown === null ? await get() : null)}>
        <Icon name={shown === null ? 'eye' : 'eyeOff'} size={14} /> {shown === null ? 'Show' : 'Hide'}
      </button>
      <button
        type="button"
        className={`btn btn-ghost btn-sm${copied ? ' copied' : ''}`}
        disabled={busy}
        onClick={async () => {
          const text = await get()
          await navigator.clipboard?.writeText(text)
          setCopied(true)
          setTimeout(() => setCopied(false), 1500)
        }}
      >
        <Icon name={copied ? 'check' : 'copy'} size={14} /> {copied ? 'Copied' : 'Copy'}
      </button>
    </div>
  )
}

/** Pretty JSON (or plain text) in a scrollable block. */
export function CodeBlock({ value, max = 6000 }: { value: unknown; max?: number }) {
  let text = typeof value === 'string' ? value : JSON.stringify(value, null, 2)
  if (typeof value === 'string') {
    try {
      text = JSON.stringify(JSON.parse(value), null, 2)
    } catch {
      /* not JSON: show as is */
    }
  }
  return <pre className="code-block">{text.length > max ? `${text.slice(0, max)}\n…` : text}</pre>
}
