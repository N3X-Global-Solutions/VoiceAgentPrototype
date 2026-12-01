import { Badge } from '@/components/ui'
import type { ClientLogin } from '@/lib/api'
import { timeAgo } from '@/lib/format'

/** A client's portal access in one badge: in use, invited (never signed in), disabled, or none. */
export function PortalBadge({ logins }: { logins: ClientLogin[] }) {
  const active = logins.filter((l) => l.active)
  if (logins.length === 0) return <Badge tone="amber">No login</Badge>
  if (active.length === 0) return <Badge tone="gray">Disabled</Badge>
  const last = active
    .map((l) => l.last_login_at)
    .filter(Boolean)
    .sort()
    .pop()
  if (!last) return <Badge tone="blue" dot>Invited</Badge>
  return (
    <Badge tone="green" dot title={`Last sign-in ${timeAgo(last)}`}>
      Active
    </Badge>
  )
}
