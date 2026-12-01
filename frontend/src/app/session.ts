import { createContext, useContext } from 'react'
import type { Me } from '@/lib/api'

// The signed-in account, for any component that shows admin-only things (cost, providers,
// workspace settings) or client-only wording. The server enforces the same rules on every request.
// App provides it: <SessionContext.Provider value={{ me, isAdmin }}>.

export type Session = { me: Me; isAdmin: boolean }

export const SessionContext = createContext<Session | null>(null)

export function useSession(): Session {
  const session = useContext(SessionContext)
  if (!session) throw new Error('useSession outside SessionContext.Provider')
  return session
}
