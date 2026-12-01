import type { LineStatus, PhoneLine, PhoneLineInput, PhoneProvider } from './api'
import type { Tone } from './colors'

export const PROVIDER_NAME: Record<PhoneProvider, string> = { exotel: 'Exotel', plivo: 'Plivo' }

export const LINE_STATUS: Record<LineStatus, { tone: Tone; label: string }> = {
  ok: { tone: 'green', label: 'Connected' },
  warning: { tone: 'amber', label: 'Check setup' },
  error: { tone: 'red', label: 'Not working' },
  unchecked: { tone: 'gray', label: 'Not checked' },
}

export function emptyLineInput(inboundAgentId = ''): PhoneLineInput {
  return {
    provider: 'exotel',
    label: '',
    number: '',
    inbound_agent_id: inboundAgentId,
    settings: { subdomain: 'api.exotel.com' },
    secrets: {},
    price_per_min: null,
    pulse_secs: null,
  }
}

/** Everything required is filled in (blank secrets are fine when editing: they keep the saved ones). */
export function lineInputValid(value: PhoneLineInput, existing: PhoneLine | null) {
  const exotel = value.provider === 'exotel'
  const needSecret = (k: string) => !existing?.secrets[k] && !value.secrets[k]?.trim()
  return (
    value.number.replace(/\D/g, '').length >= 7 &&
    (exotel ? ['account_sid'] : ['auth_id']).every((k) => value.settings[k]?.trim()) &&
    !(exotel ? ['api_key', 'api_token'] : ['auth_token']).some(needSecret)
  )
}
