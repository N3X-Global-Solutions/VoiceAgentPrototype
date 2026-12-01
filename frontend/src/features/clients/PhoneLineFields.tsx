import { Icon } from '@/components/Icon'
import { Field } from '@/components/ui'
import type { Health, PhoneLine, PhoneLineInput, PhoneProvider } from '@/lib/api'
import { PROVIDER_NAME } from '@/lib/phoneLines'

const EXOTEL_REGIONS = [
  { host: 'api.exotel.com', label: 'Singapore (api.exotel.com)' },
  { host: 'api.in.exotel.com', label: 'Mumbai (api.in.exotel.com)' },
]

/** The fields of a client's own Exotel or Plivo number: provider, number, answering agent and the
 *  account credentials. Used by the phone-numbers dialog and the onboarding wizard. */
export function PhoneLineFields({
  value,
  onChange,
  agents,
  existing,
  health,
  showRates,
  autoFocus,
}: {
  value: PhoneLineInput
  onChange: (value: PhoneLineInput) => void
  agents: { id: string; name: string }[]
  existing: PhoneLine | null
  health: Health | null
  showRates: boolean // the per-minute rate is the administrator's setting
  autoFocus?: boolean
}) {
  const exotel = value.provider === 'exotel'
  const setSetting = (k: string, v: string) => onChange({ ...value, settings: { ...value.settings, [k]: v } })
  const setSecret = (k: string, v: string) => onChange({ ...value, secrets: { ...value.secrets, [k]: v } })
  const secretHint = (k: string) => (existing?.secrets[k] ? `Saved (${existing.secrets[k]}). Leave blank to keep it.` : undefined)
  const defaultRate = exotel ? health?.rates.exotel_per_min : health?.rates.plivo_per_min
  const defaultPulse = exotel ? health?.rates.exotel_pulse_secs : health?.rates.plivo_pulse_secs

  return (
    <>
      <Field label="Provider" wide>
        <div className="segmented full">
          {(['exotel', 'plivo'] as PhoneProvider[]).map((p) => (
            <button
              key={p}
              type="button"
              className={value.provider === p ? 'active' : ''}
              disabled={!!existing && existing.provider !== p}
              onClick={() => onChange({ ...value, provider: p, settings: p === 'exotel' ? { subdomain: 'api.exotel.com' } : {}, secrets: {} })}
            >
              {PROVIDER_NAME[p]}
            </button>
          ))}
        </div>
      </Field>

      <Field label={exotel ? 'ExoPhone *' : 'Phone number *'} hint={exotel ? 'The virtual number, as Exotel shows it.' : 'With country code, e.g. +91 80 3123 4567.'}>
        <input
          value={value.number}
          onChange={(e) => onChange({ ...value, number: e.target.value })}
          placeholder={exotel ? '08047112233' : '+918031234567'}
          inputMode="tel"
          autoFocus={autoFocus}
        />
      </Field>
      <Field label="Label" hint="Optional, e.g. “Support line”.">
        <input value={value.label} onChange={(e) => onChange({ ...value, label: e.target.value })} />
      </Field>

      <Field label="Answers calls to this number" wide hint="Outbound calls can use this number from any of the client's agents.">
        <select value={value.inbound_agent_id} onChange={(e) => onChange({ ...value, inbound_agent_id: e.target.value })}>
          <option value="">No agent (calls are declined)</option>
          {agents.map((a) => (
            <option key={a.id} value={a.id}>
              {a.name}
            </option>
          ))}
        </select>
      </Field>

      {exotel ? (
        <>
          <Field label="Account SID *" hint="Exotel dashboard → API settings.">
            <input value={value.settings.account_sid ?? ''} onChange={(e) => setSetting('account_sid', e.target.value)} autoComplete="off" />
          </Field>
          <Field label="Region">
            <select value={value.settings.subdomain ?? 'api.exotel.com'} onChange={(e) => setSetting('subdomain', e.target.value)}>
              {EXOTEL_REGIONS.map((r) => (
                <option key={r.host} value={r.host}>
                  {r.label}
                </option>
              ))}
            </select>
          </Field>
          <Field label={`API key${existing ? '' : ' *'}`} hint={secretHint('api_key')}>
            <input type="password" value={value.secrets.api_key ?? ''} onChange={(e) => setSecret('api_key', e.target.value)} autoComplete="new-password" />
          </Field>
          <Field label={`API token${existing ? '' : ' *'}`} hint={secretHint('api_token')}>
            <input type="password" value={value.secrets.api_token ?? ''} onChange={(e) => setSecret('api_token', e.target.value)} autoComplete="new-password" />
          </Field>
          <Field label="Flow (app) ID" wide hint="Needed for outbound calls: the number at the end of the flow's URL in App Bazaar. The flow needs a Voicebot applet; you get its URL after saving.">
            <input value={value.settings.flow_app_id ?? ''} onChange={(e) => setSetting('flow_app_id', e.target.value)} placeholder="123456" />
          </Field>
        </>
      ) : (
        <>
          <Field label="Auth ID *" hint="Plivo console → overview.">
            <input value={value.settings.auth_id ?? ''} onChange={(e) => setSetting('auth_id', e.target.value)} autoComplete="off" />
          </Field>
          <Field label={`Auth token${existing ? '' : ' *'}`} hint={secretHint('auth_token')}>
            <input type="password" value={value.secrets.auth_token ?? ''} onChange={(e) => setSecret('auth_token', e.target.value)} autoComplete="new-password" />
          </Field>
          <div className="inline-alert wide" style={{ background: 'var(--blue-soft)', color: 'var(--blue-text)' }}>
            <Icon name="link" size={15} />
            <span style={{ flex: 1, minWidth: 0 }}>
              Saving connects the number automatically: it creates an application in the Plivo account and links the number to it. Removing the number gives back the
              application it had before.
            </span>
          </div>
        </>
      )}

      {showRates && (
        <>
          <Field label="Line rate (₹ per minute)" hint={`Optional: for this number's cost in call logs. Default ₹${defaultRate ?? 0}.`}>
            <input
              type="number"
              min={0}
              step="0.01"
              value={value.price_per_min ?? ''}
              placeholder={String(defaultRate ?? '')}
              onChange={(e) => onChange({ ...value, price_per_min: e.target.value === '' ? null : Number(e.target.value) })}
            />
          </Field>
          <Field label="Billing pulse (seconds)" hint={`Default ${defaultPulse ?? 60}s.`}>
            <input
              type="number"
              min={1}
              step={1}
              value={value.pulse_secs ?? ''}
              placeholder={String(defaultPulse ?? '')}
              onChange={(e) => onChange({ ...value, pulse_secs: e.target.value === '' ? null : Number(e.target.value) })}
            />
          </Field>
        </>
      )}
    </>
  )
}
