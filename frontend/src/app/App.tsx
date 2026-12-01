import { useEffect, useState } from 'react'
import { Spinner } from '@/components/ui'
import { LoginPage } from '@/features/auth/LoginPage'
import { api, UNAUTHORIZED_EVENT, type Me } from '@/lib/api'
import { AppShell } from './AppShell'
import { SessionContext } from './session'

type Auth = { state: 'loading' } | { state: 'out' } | { state: 'in'; me: Me }

/** Auth gate: the sign-in page until there is a session, then the admin console or the client portal. */
export default function App() {
  const [auth, setAuth] = useState<Auth>({ state: 'loading' })

  useEffect(() => {
    api
      .me()
      .then((me) => setAuth({ state: 'in', me }))
      .catch(() => setAuth({ state: 'out' }))
    const onExpired = () => setAuth({ state: 'out' })
    window.addEventListener(UNAUTHORIZED_EVENT, onExpired)
    return () => window.removeEventListener(UNAUTHORIZED_EVENT, onExpired)
  }, [])

  if (auth.state === 'loading') {
    return (
      <div className="splash">
        <Spinner />
      </div>
    )
  }
  if (auth.state === 'out') return <LoginPage onSignedIn={(me) => setAuth({ state: 'in', me })} />
  return (
    <SessionContext.Provider value={{ me: auth.me, isAdmin: auth.me.role === 'admin' }}>
      {/* Keyed by account, so switching accounts never shows the previous account's data. */}
      <AppShell
        key={`${auth.me.role}:${auth.me.email}`}
        onSignOut={async () => {
          await api.logout().catch(() => {})
          setAuth({ state: 'out' })
        }}
      />
    </SessionContext.Provider>
  )
}
