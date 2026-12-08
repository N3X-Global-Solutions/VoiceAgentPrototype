import { useMemo, useState } from 'react'
import { Icon } from '@/components/Icon'
import { Modal } from '@/components/Modal'
import { Badge, Field, IconChip, Section, Spinner, Toggle } from '@/components/ui'
import { api, type Client, type CustomTool, type CustomToolInput, type HttpMethod, type ToolParam, type ToolParamType, type ToolTestResult } from '@/lib/api'
import { AgentChoice, CodeBlock, HeaderRows } from './parts'
import { errorText } from './text'

const METHODS: HttpMethod[] = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE']
const TYPES: { id: ToolParamType; label: string }[] = [
  { id: 'string', label: 'Text' },
  { id: 'number', label: 'Number' },
  { id: 'integer', label: 'Whole number' },
  { id: 'boolean', label: 'Yes / no' },
]
const TIMEOUTS = [3, 5, 8, 10, 15, 20, 30]
// Filled from the call, not collected by the agent.
const CALL_VARIABLES = ['phone', 'name', 'first_name', 'last_name', 'email', 'call_id', 'agent_id']
const PLACEHOLDER = /\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:\|[^}]*)?\}\}/g

const EMPTY: CustomToolInput = {
  name: '',
  description: '',
  method: 'GET',
  url: 'https://',
  headers: [],
  parameters: [],
  timeout_secs: 8,
  wait_message: '',
  enabled: true,
  all_agents: true,
  agent_ids: [],
}

const snake = (text: string) =>
  text
    .replace(/([a-z0-9])([A-Z])/g, '$1_$2')
    .toLowerCase()
    .replace(/[^a-z0-9_]+/g, '_')
    .replace(/^[^a-z_]+/, '')
    .slice(0, 64)

const inputOf = (t: CustomTool): CustomToolInput => ({
  name: t.name,
  description: t.description,
  method: t.method,
  url: t.url,
  headers: t.headers.map((h) => ({ ...h })),
  parameters: t.parameters.map((p) => ({ ...p, enum: p.enum ?? [] })),
  timeout_secs: t.timeout_secs,
  wait_message: t.wait_message,
  enabled: t.enabled,
  all_agents: t.all_agents,
  agent_ids: [...t.agent_ids],
})

/** Add or edit one custom tool: the client's API the agent calls during calls. */
export function ToolModal({ client, tool, onClose, onSaved }: { client: Client; tool: CustomTool | null; onClose: () => void; onSaved: () => void }) {
  const [value, setValue] = useState<CustomToolInput>(() => (tool ? inputOf(tool) : { ...EMPTY }))
  const [args, setArgs] = useState<Record<string, string>>({})
  const [result, setResult] = useState<ToolTestResult | null>(null)
  const [busy, setBusy] = useState<'' | 'save' | 'test' | 'delete'>('')
  const [error, setError] = useState('')
  const [testError, setTestError] = useState('')
  const set = <K extends keyof CustomToolInput>(k: K, v: CustomToolInput[K]) => setValue((x) => ({ ...x, [k]: v }))
  const setParam = (i: number, patch: Partial<ToolParam>) => set('parameters', value.parameters.map((p, j) => (j === i ? { ...p, ...patch } : p)))

  const inUrl = useMemo(() => [...value.url.matchAll(PLACEHOLDER)].map((m) => m[1]), [value.url])
  const paramNames = value.parameters.map((p) => p.name).filter(Boolean)
  const unknown = inUrl.filter((n) => !paramNames.includes(n) && !CALL_VARIABLES.includes(n))
  const sendsBody = ['POST', 'PUT', 'PATCH'].includes(value.method)
  const agentsOk = value.all_agents || value.agent_ids.length > 0
  const canSave = !!value.name && !!value.description.trim() && /^https?:\/\/[^\s/?#]+/i.test(value.url) && agentsOk

  const payload = (): CustomToolInput => ({ ...value, parameters: value.parameters.filter((p) => p.name), headers: value.headers.filter((h) => h.name) })

  const save = async () => {
    setBusy('save')
    setError('')
    try {
      if (tool) await api.updateCustomTool(tool.id, payload())
      else await api.addCustomTool(client.id, payload())
      onSaved()
      onClose()
    } catch (e) {
      setError(errorText(e))
      setBusy('')
    }
  }

  const remove = async () => {
    if (!tool || !confirm(`Delete the ${tool.name} tool? Agents stop using it on their next call.`)) return
    setBusy('delete')
    try {
      await api.deleteCustomTool(tool.id)
      onSaved()
      onClose()
    } catch (e) {
      setError(errorText(e))
      setBusy('')
    }
  }

  const test = async () => {
    setBusy('test')
    setTestError('')
    setResult(null)
    try {
      const typed: Record<string, unknown> = {}
      for (const p of value.parameters) {
        const raw = args[p.name]?.trim()
        if (!p.name || !raw) continue
        typed[p.name] = p.type === 'boolean' ? raw === 'true' : p.type === 'number' || p.type === 'integer' ? Number(raw) : raw
      }
      setResult(await api.testCustomTool(client.id, payload(), tool?.id ?? '', typed))
    } catch (e) {
      setTestError(errorText(e))
    } finally {
      setBusy('')
    }
  }

  return (
    <Modal
      size="md"
      title={tool ? tool.name : 'Add a custom tool'}
      subtitle={tool ? 'Custom tool' : 'Let your agents call your own API during calls'}
      leading={<IconChip icon="wrench" tone="brand" />}
      onClose={onClose}
      footer={
        <>
          <span className="row" style={{ gap: 10, minWidth: 0 }}>
            {tool && (
              <button className="btn btn-ghost btn-sm int-disconnect" type="button" onClick={remove} disabled={!!busy}>
                <Icon name="trash" size={14} /> Delete
              </button>
            )}
            <span className="error-text">{error}</span>
          </span>
          <span className="row" style={{ gap: 8, flexWrap: 'nowrap' }}>
            <button className="btn btn-ghost" onClick={onClose}>
              Cancel
            </button>
            <button className="btn btn-primary" onClick={save} disabled={!!busy || !canSave}>
              {busy === 'save' ? <Spinner /> : null} {tool ? 'Save' : 'Add tool'}
            </button>
          </span>
        </>
      }
    >
      <Section icon="sparkle" title="What it does" description="The agent reads the description to decide when to use the tool, so say when to use it and what it gives back.">
        <Field label="Name" hint="Lower case with underscores, e.g. check_order_status.">
          <input className="mono" value={value.name} placeholder="check_order_status" onChange={(e) => set('name', snake(e.target.value))} />
        </Field>
        <div className="field">
          <span className="field-label">Status</span>
          <Toggle checked={value.enabled} onChange={(v) => set('enabled', v)} label={value.enabled ? 'On' : 'Off'} hint={value.enabled ? 'Agents can use it.' : 'Agents don’t use it until you turn it on.'} />
        </div>
        <Field label="Description" wide>
          <textarea
            rows={3}
            value={value.description}
            maxLength={1000}
            placeholder="Look up the delivery status of an order by its order number. Use it when the caller asks where their order is. Returns the status and the expected delivery date."
            onChange={(e) => set('description', e.target.value)}
          />
        </Field>
        <Field label="Say while it runs (optional)" wide hint="Spoken while the agent waits for your API, in the agent’s language. Leave empty for fast APIs.">
          <input value={value.wait_message} maxLength={200} placeholder="One moment, let me check that for you." onChange={(e) => set('wait_message', e.target.value)} />
        </Field>
      </Section>

      <Section icon="link" title="Request" description="The call VoicePilot makes to your API. Only public addresses work; redirects aren’t followed.">
        <Field label="Method">
          <select value={value.method} onChange={(e) => set('method', e.target.value as HttpMethod)}>
            {METHODS.map((m) => (
              <option key={m}>{m}</option>
            ))}
          </select>
        </Field>
        <Field label="Wait for an answer" hint="The agent gives up after this and tells the caller the service is unavailable.">
          <select value={value.timeout_secs} onChange={(e) => set('timeout_secs', Number(e.target.value))}>
            {TIMEOUTS.map((t) => (
              <option key={t} value={t}>
                {t} seconds
              </option>
            ))}
          </select>
        </Field>
        <Field
          label="URL"
          wide
          hint={
            <>
              Put a detail inside the URL with <code>{'{{order_id}}'}</code>. From the call: <code>{'{{phone}}'}</code>, <code>{'{{name}}'}</code>, <code>{'{{email}}'}</code> and the lead’s
              custom fields.
            </>
          }
        >
          <input className="mono" value={value.url} placeholder="https://api.example.com/orders/{{order_id}}" onChange={(e) => set('url', e.target.value.trim())} />
        </Field>
        {unknown.length > 0 && (
          <div className="inline-alert">
            <Icon name="alert" size={15} />
            {unknown.map((n) => `{{${n}}}`).join(', ')} {unknown.length === 1 ? 'isn’t a detail below' : 'aren’t details below'}. On a call it’s filled from the lead’s custom fields, or left empty.
          </div>
        )}
      </Section>

      <Section
        icon="list"
        title="Details the agent collects"
        description={`What the agent asks the caller for and sends: inside the URL where you wrote {{name}}, otherwise ${sendsBody ? 'as a JSON body' : 'as query parameters'}.`}
        single
        aside={
          <button
            type="button"
            className="btn btn-soft btn-sm"
            disabled={value.parameters.length >= 20}
            onClick={() => set('parameters', [...value.parameters, { name: '', type: 'string', description: '', required: true, enum: [] }])}
          >
            <Icon name="plus" size={14} /> Add detail
          </button>
        }
      >
        {value.parameters.length === 0 ? (
          <p className="muted small">None: the agent calls your API without collecting anything. Add one like order_id or pincode.</p>
        ) : (
          <div className="kv-rows">
            {value.parameters.map((p, i) => (
              <div key={i} className="param-row">
                <input className="mono" value={p.name} placeholder="order_id" aria-label="Detail name" onChange={(e) => setParam(i, { name: snake(e.target.value) })} />
                <select value={p.type} aria-label="Type" onChange={(e) => setParam(i, { type: e.target.value as ToolParamType })}>
                  {TYPES.map((t) => (
                    <option key={t.id} value={t.id}>
                      {t.label}
                    </option>
                  ))}
                </select>
                <input value={p.description} maxLength={300} placeholder="What it is, e.g. the order number, digits only" aria-label="Description" onChange={(e) => setParam(i, { description: e.target.value })} />
                <label className={`chip-toggle${p.required ? ' on' : ''}`} title="The agent asks for it before using the tool">
                  <input type="checkbox" checked={p.required} onChange={(e) => setParam(i, { required: e.target.checked })} />
                  Required
                </label>
                <button type="button" className="btn btn-ghost btn-sm btn-icon" title="Remove" aria-label="Remove detail" onClick={() => set('parameters', value.parameters.filter((_, j) => j !== i))}>
                  <Icon name="x" size={14} />
                </button>
              </div>
            ))}
          </div>
        )}
      </Section>

      <Section icon="lock" title="Headers" description="For an API key or token, add its header and keep it locked: it’s stored encrypted and never shown again." single>
        <HeaderRows rows={value.headers} onChange={(rows) => set('headers', rows)} />
      </Section>

      <AgentChoice client={client} title="Agents that can use it" all={value.all_agents} ids={value.agent_ids} onChange={(all, ids) => setValue((x) => ({ ...x, all_agents: all, agent_ids: ids }))} />

      <Section icon="play" title="Try it" description="Send one real request with sample details, and see what the agent would get back. Nothing is saved." single>
        {value.parameters.some((p) => p.name) && (
          <div className="try-args">
            {value.parameters
              .filter((p) => p.name)
              .map((p) => (
                <Field key={p.name} label={<span className="mono">{p.name}</span>}>
                  {p.type === 'boolean' ? (
                    <select value={args[p.name] ?? ''} onChange={(e) => setArgs((a) => ({ ...a, [p.name]: e.target.value }))}>
                      <option value="">(not sent)</option>
                      <option value="true">Yes</option>
                      <option value="false">No</option>
                    </select>
                  ) : (
                    <input value={args[p.name] ?? ''} placeholder={p.required ? 'Required' : 'Optional'} onChange={(e) => setArgs((a) => ({ ...a, [p.name]: e.target.value }))} />
                  )}
                </Field>
              ))}
          </div>
        )}
        <div className="row" style={{ gap: 10 }}>
          <button type="button" className="btn btn-secondary btn-sm" onClick={test} disabled={!!busy || !/^https?:\/\/[^\s/?#]+/i.test(value.url)}>
            {busy === 'test' ? <Spinner /> : <Icon name="send" size={14} />} Send test request
          </button>
          <span className="muted small">
            In tests, <code>{'{{phone}}'}</code> is +91 98765 43210 and <code>{'{{name}}'}</code> is Test Caller.
          </span>
        </div>
        {testError && <p className="error-text">{testError}</p>}
        {result && (
          <div className="try-result">
            <div className="row" style={{ gap: 8 }}>
              <Badge tone={result.ok ? 'green' : 'red'} dot>
                {result.status_code ? `${result.status_code}` : 'No answer'}
              </Badge>
              <span className="muted small">{result.duration_ms} ms</span>
              <code className="truncate small grow" title={result.request.url}>
                {result.request.method} {result.request.url}
              </code>
            </div>
            {result.error && <p className="error-text small">{result.error}</p>}
            <span className="field-label">What the agent gets</span>
            <CodeBlock value={result.result} />
            {result.request.body && (
              <details>
                <summary className="small">Body sent</summary>
                <CodeBlock value={result.request.body} />
              </details>
            )}
            {result.response_text && (
              <details>
                <summary className="small">Full answer from your API{result.content_type ? ` (${result.content_type.split(';')[0]})` : ''}</summary>
                <CodeBlock value={result.response_text} />
              </details>
            )}
          </div>
        )}
      </Section>
    </Modal>
  )
}
