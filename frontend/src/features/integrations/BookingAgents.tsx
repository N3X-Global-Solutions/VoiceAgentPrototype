import type { ReactNode } from 'react'
import { Section, Toggle } from '@/components/ui'
import type { Client } from '@/lib/api'

/** Which of the client's agents may book: all of them (an empty list) or the ones ticked. */
export function BookingAgents({ client, value, onChange, children }: { client: Client; value: string[]; onChange: (ids: string[]) => void; children?: ReactNode }) {
  const all = value.length === 0
  return (
    <Section icon="bot" title="Agents that can book" single>
      <Toggle checked={all} onChange={(v) => onChange(v ? [] : client.agents.map((a) => a.id))} label="All agents" hint="Including agents you add later." />
      {!all && (
        <div className="chips">
          {client.agents.map((a) => {
            const on = value.includes(a.id)
            return (
              <label key={a.id} className={`chip-toggle${on ? ' on' : ''}`}>
                {/* The last ticked agent stays ticked: an empty list would mean "all agents". */}
                <input type="checkbox" checked={on} disabled={on && value.length === 1} onChange={(e) => onChange(e.target.checked ? [...value, a.id] : value.filter((x) => x !== a.id))} />
                {a.name}
              </label>
            )
          })}
        </div>
      )}
      {children}
    </Section>
  )
}
