import { useEffect, useState } from 'react'
import { Icon } from '@/components/Icon'
import { Modal } from '@/components/Modal'
import { Field, IconChip, Section, Spinner, Toggle } from '@/components/ui'
import { api, type Integration, type SheetOptions } from '@/lib/api'

type Columns = { phone: string; full_name: string; first_name: string; last_name: string; email: string }

function guess(headers: string[], ...patterns: RegExp[]) {
  for (const p of patterns) {
    const h = headers.find((x) => p.test(x.trim().toLowerCase()))
    if (h) return h
  }
  return ''
}

/** Google Sheets: which sheet and tab, which columns, and whether results are written back. */
export function SheetsSettingsModal({ integration, onClose, onSaved, onDisconnect }: { integration: Integration; onClose: () => void; onSaved: () => void; onDisconnect: () => void }) {
  const s = integration.settings as { spreadsheet_id?: string; tab?: string; columns?: Partial<Columns>; write_back?: boolean; call_existing?: boolean }
  const [link, setLink] = useState(s.spreadsheet_id ? `https://docs.google.com/spreadsheets/d/${s.spreadsheet_id}/edit` : '')
  const [sheet, setSheet] = useState<SheetOptions | null>(null)
  const [tab, setTab] = useState(s.tab ?? '')
  const [cols, setCols] = useState<Columns>({ phone: '', full_name: '', first_name: '', last_name: '', email: '', ...s.columns })
  const [writeBack, setWriteBack] = useState(s.write_back ?? true)
  const [callExisting, setCallExisting] = useState(s.call_existing ?? false)
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')

  const load = async (spreadsheet: string, chosenTab: string, autoMap: boolean) => {
    setLoading(true)
    setError('')
    try {
      const info = await api.integrationOptions<SheetOptions>(integration.id, { spreadsheet, tab: chosenTab })
      setSheet(info)
      setTab(info.tab)
      if (autoMap) {
        const h = info.headers
        setCols({
          phone: guess(h, /^(phone|mobile|contact|whatsapp|phone number|mobile number)$/, /phone|mobile|contact no|number/),
          first_name: guess(h, /^first[ _]?name$/),
          last_name: guess(h, /^last[ _]?name$/, /^surname$/),
          full_name: guess(h, /^(name|full[ _]?name|customer name|lead name)$/, /name/),
          email: guess(h, /^e-?mail/),
        })
      }
    } catch (e) {
      setSheet(null)
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    if (link) void load(link, tab, false)
    // first open only
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const save = async () => {
    setSaving(true)
    setError('')
    try {
      const columns = Object.fromEntries(Object.entries(cols).filter(([, v]) => v))
      await api.updateIntegration(integration.id, { spreadsheet: link, tab, columns, write_back: writeBack, call_existing: callExisting })
      await api.syncIntegration(integration.id).catch(() => {}) // import now; errors show on the card
      onSaved()
      onClose()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
      setSaving(false)
    }
  }

  const headers = sheet?.headers ?? []
  const column = (key: keyof Columns, label: string, hint?: string) => (
    <Field label={label} hint={hint}>
      <select value={cols[key]} onChange={(e) => setCols({ ...cols, [key]: e.target.value })}>
        <option value="">{key === 'phone' ? 'Choose a column' : 'Not in the sheet'}</option>
        {headers.map((h) => (
          <option key={h} value={h}>
            {h}
          </option>
        ))}
      </select>
    </Field>
  )

  return (
    <Modal
      size="md"
      title="Google Sheets settings"
      subtitle={integration.account}
      leading={<IconChip icon="list" tone="green" />}
      onClose={onClose}
      footer={
        <>
          <span className="row" style={{ gap: 10, minWidth: 0 }}>
            <button className="btn btn-ghost btn-sm int-disconnect" type="button" onClick={onDisconnect}>
              Disconnect
            </button>
            <span className="error-text">{error}</span>
          </span>
          <span className="row" style={{ gap: 8, flexWrap: 'nowrap' }}>
            <button className="btn btn-ghost" onClick={onClose}>
              Cancel
            </button>
            <button className="btn btn-primary" onClick={save} disabled={saving || !sheet || !cols.phone}>
              {saving ? <Spinner /> : null} Save and import
            </button>
          </span>
        </>
      }
    >
      <Section icon="list" title="Your lead sheet" description="The first row must be the column names. Share access is through the Google account you connected." single>
        <Field label="Spreadsheet link" hint="Copy it from the browser’s address bar while the sheet is open.">
          <div className="row" style={{ gap: 8, flexWrap: 'nowrap' }}>
            <input value={link} onChange={(e) => setLink(e.target.value)} placeholder="https://docs.google.com/spreadsheets/d/…" />
            <button className="btn btn-secondary" type="button" disabled={!link.trim() || loading} onClick={() => void load(link, '', true)}>
              {loading ? <Spinner /> : <Icon name="search" size={14} />} Open
            </button>
          </div>
        </Field>
        {sheet && (
          <Field label={`Tab in “${sheet.title}”`}>
            <select value={tab} onChange={(e) => void load(link, e.target.value, true)}>
              {sheet.tabs.map((t) => (
                <option key={t} value={t}>
                  {t}
                </option>
              ))}
            </select>
          </Field>
        )}
      </Section>

      {sheet && (
        <>
          <Section icon="idCard" title="Columns">
            {column('phone', 'Phone number *')}
            {column('email', 'Email')}
            {column('full_name', 'Full name', 'Or first and last name below.')}
            {column('first_name', 'First name')}
            {column('last_name', 'Last name')}
            <p className="muted small wide">Other columns become lead details your agents can use, like {'{{city}}'} in the greeting.</p>
          </Section>
          <Section icon="refresh" title="Calling and results" single>
            <Toggle
              checked={writeBack}
              onChange={setWriteBack}
              label="Write call results back to the sheet"
              hint="Adds “Call status”, “Call summary” and “Last called” columns and fills them after each call."
            />
            <Toggle
              checked={callExisting}
              onChange={setCallExisting}
              label="Call the rows already in the sheet"
              hint={
                integration.sync_cursor && link.includes(String(integration.settings.spreadsheet_id ?? '~'))
                  ? 'The first import has run; this applies if you choose a different sheet or tab.'
                  : 'Off: rows already there come in as “Already in CRM”, and only rows added later are called.'
              }
            />
          </Section>
        </>
      )}
    </Modal>
  )
}
