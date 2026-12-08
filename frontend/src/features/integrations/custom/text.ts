import type { Client } from '@/lib/api'

export const errorText = (e: unknown) => (e instanceof Error ? e.message : String(e))

/** "https://vp.example.com/api/hooks/whin_abc…" -> the address with the token hidden. */
export const maskToken = (url: string) => url.replace(/(whin_)[A-Za-z0-9_-]+/, '$1••••••••••••')

/** "All agents", or the names of the ticked ones. */
export const usedBy = (client: Client, all: boolean, ids: string[]) =>
  all
    ? 'All agents'
    : client.agents
        .filter((a) => ids.includes(a.id))
        .map((a) => a.name)
        .join(', ') || 'No agents'
