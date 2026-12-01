import { Fragment, useState } from 'react'
import { Icon } from '@/components/Icon'
import { useSession } from '@/app/session'
import { Badge } from '@/components/ui'
import { api, type Agent } from '@/lib/api'
import { useAutoScroll } from './useAutoScroll'

type ChatMessage = { role: 'user' | 'assistant'; content: string; meta?: string; tools?: string[] }
/** What the model saw: replies plus tool calls and results, sent back each turn like a real call keeps them. */
type ModelMessage = Record<string, unknown>

/** Text chat against the same prompt and tools as a call, without audio. */
export function ChatTest({ agent }: { agent: Agent }) {
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [context, setContext] = useState<ModelMessage[]>([])
  const [input, setInput] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const { isAdmin } = useSession()
  const [spent, setSpent] = useState(0)
  const scrollRef = useAutoScroll(messages.length + (busy ? 1 : 0))

  const send = async () => {
    const text = input.trim()
    if (!text || busy) return
    const next = [...messages, { role: 'user' as const, content: text }]
    setMessages(next)
    setInput('')
    setBusy(true)
    setError('')
    try {
      const sent = [...context, { role: 'user', content: text }]
      const res = await api.chat(agent.id, sent)
      setContext([...sent, ...res.messages])
      setSpent((s) => s + (res.cost_inr ?? 0))
      setMessages([
        ...next,
        {
          role: 'assistant',
          content: res.reply + (res.ended ? ' · call ended' : ''),
          meta: res.cost_inr != null ? `${res.latency_ms} ms · ₹${res.cost_inr.toFixed(3)}` : `${res.latency_ms} ms`,
          tools: res.tool_calls.map((t) => `${t.name}(${JSON.stringify(t.arguments)}) → ${JSON.stringify(t.result).slice(0, 140)}`),
        },
      ])
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <div className="row between">
        <span className="muted small">{isAdmin ? 'Same prompt and tools, no audio · ~₹0.01–0.05 / message' : 'Same prompt and tools as a call, without audio'}</span>
        {isAdmin && <Badge tone="brand">₹{spent.toFixed(3)} spent</Badge>}
      </div>
      <div className="bubbles" ref={scrollRef}>
        <div className="bubble agent">{agent.config.greeting}</div>
        {messages.map((m, i) => (
          <Fragment key={i}>
            {m.tools?.map((t, j) => (
              <div key={j} className="tool-call">
                <Icon name="wrench" size={13} /> {t}
              </div>
            ))}
            <div className={`bubble ${m.role === 'user' ? 'user' : 'agent'}`}>
              {m.content}
              {m.meta && <span className="meta">{m.meta}</span>}
            </div>
          </Fragment>
        ))}
        {busy && (
          <div className="bubble agent typing" aria-label="Agent is typing">
            <i />
            <i />
            <i />
          </div>
        )}
      </div>
      {error && (
        <p className="error-text small" style={{ marginTop: 8 }}>
          {error}
        </p>
      )}
      <div className="composer">
        <input
          value={input}
          placeholder="Type what a caller would say…"
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => e.key === 'Enter' && send()}
        />
        <button className="btn btn-primary btn-icon" onClick={send} disabled={busy || !input.trim()} title="Send" aria-label="Send">
          <Icon name="send" />
        </button>
        <button
          className="btn btn-secondary btn-icon"
          onClick={() => {
            setMessages([])
            setContext([])
          }}
          title="Reset conversation"
          aria-label="Reset conversation"
        >
          <Icon name="history" />
        </button>
      </div>
    </>
  )
}
