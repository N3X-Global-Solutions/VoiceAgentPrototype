import { useMemo, useRef, useState } from 'react'
import { Icon } from '@/components/Icon'
import { Modal } from '@/components/Modal'
import { Field, IconChip, Spinner } from '@/components/ui'
import { api, type Client, type ImportResult, type LeadInput } from '@/lib/api'
import { guessColumn, parseCsv } from '@/lib/csv'

const BATCH = 2000
const NONE = -1

type Mapping = { phone: number; first: number; last: number; full: number; email: number }

/** fieldKey mirrors the server: "Budget (INR)" -> "budget_inr". */
function fieldKey(name: string) {
  return name
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .slice(0, 40)
}

/** Import leads from a CSV: choose the file, map its columns, import. */
export function ImportLeadsModal({ client, onClose, onImported }: { client: Client; onClose: () => void; onImported: () => void }) {
  const fileRef = useRef<HTMLInputElement>(null)
  const [fileName, setFileName] = useState('')
  const [table, setTable] = useState<string[][] | null>(null)
  const [map, setMap] = useState<Mapping>({ phone: NONE, first: NONE, last: NONE, full: NONE, email: NONE })
  const [extra, setExtra] = useState<Set<number>>(new Set())
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [result, setResult] = useState<ImportResult | null>(null)

  const headers = table?.[0] ?? []
  const rows = useMemo(() => table?.slice(1) ?? [], [table])
  const used = new Set(Object.values(map).filter((i) => i >= 0))

  const load = async (file: File) => {
    setError('')
    if (file.size > 20 * 1024 * 1024) return setError('That file is larger than 20 MB.')
    const parsed = parseCsv(await file.text())
    if (parsed.length < 2) return setError('The file needs a header row and at least one lead.')
    const h = parsed[0]
    const guess: Mapping = {
      phone: guessColumn(h, /^(phone|mobile|contact|number|phone number|mobile number|whatsapp)$/, /phone|mobile|contact no|number/),
      first: guessColumn(h, /^first[ _]?name$/, /^first$/),
      last: guessColumn(h, /^last[ _]?name$/, /^(surname|last)$/),
      full: NONE,
      email: guessColumn(h, /^e-?mail/, /mail/),
    }
    if (guess.first < 0) guess.full = guessColumn(h, /^(full[ _]?name|name|customer name|lead name|customer)$/, /name/)
    const taken = new Set(Object.values(guess).filter((i) => i >= 0))
    setFileName(file.name)
    setTable(parsed)
    setMap(guess)
    setExtra(new Set(h.map((_, i) => i).filter((i) => !taken.has(i) && h[i].trim())))
  }

  const toLead = (row: string[]): LeadInput => {
    const at = (i: number) => (i >= 0 ? (row[i] ?? '').trim() : '')
    let first = at(map.first)
    let last = at(map.last)
    if (!first && !last && map.full >= 0) {
      const parts = at(map.full).split(/\s+/).filter(Boolean)
      first = parts[0] ?? ''
      last = parts.slice(1).join(' ')
    }
    const fields: Record<string, string> = {}
    for (const i of extra) if (!used.has(i) && at(i)) fields[headers[i]] = at(i)
    return { phone: at(map.phone), first_name: first, last_name: last, email: at(map.email), notes: '', fields }
  }

  const run = async () => {
    setBusy(true)
    setError('')
    const total: ImportResult = { added: 0, updated: 0, skipped: 0, errors: [] }
    try {
      for (let start = 0; start < rows.length; start += BATCH) {
        const part = await api.importLeads(client.id, rows.slice(start, start + BATCH).map(toLead))
        total.added += part.added
        total.updated += part.updated
        total.skipped += part.skipped
        total.errors.push(...part.errors.map((e) => ({ ...e, row: e.row + start + 1 }))) // +1: the header row
      }
      setResult(total)
      onImported()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  const column = (key: keyof Mapping, label: string, hint?: string) => (
    <Field label={label} hint={hint}>
      <select value={map[key]} onChange={(e) => setMap({ ...map, [key]: Number(e.target.value) })}>
        <option value={NONE}>{key === 'phone' ? 'Choose a column' : 'Not in the file'}</option>
        {headers.map((h, i) => (
          <option key={i} value={i}>
            {h || `Column ${i + 1}`}
          </option>
        ))}
      </select>
    </Field>
  )

  if (result) {
    return (
      <Modal
        size="md"
        title="Import finished"
        subtitle={fileName}
        leading={<IconChip icon="check" tone="green" />}
        onClose={onClose}
        footer={
          <>
            <span />
            <button className="btn btn-primary" onClick={onClose}>
              Done
            </button>
          </>
        }
      >
        <div className="credit-form">
          <div className="import-stats">
            <div>
              <strong>{result.added.toLocaleString()}</strong>
              <span>new leads</span>
            </div>
            <div>
              <strong>{result.updated.toLocaleString()}</strong>
              <span>already there, details updated</span>
            </div>
            <div>
              <strong>{result.skipped.toLocaleString()}</strong>
              <span>skipped</span>
            </div>
          </div>
          {result.updated > 0 && (
            <p className="muted small">Existing leads keep their status and call history, so an old lead doesn't come back as new.</p>
          )}
          {result.errors.length > 0 && (
            <div>
              <span className="field-label">Skipped rows</span>
              <ul className="import-errors">
                {result.errors.slice(0, 20).map((e, i) => (
                  <li key={i}>
                    <span className="mono">Row {e.row}</span> {e.reason}
                  </li>
                ))}
                {result.errors.length > 20 && <li className="muted">…and {result.errors.length - 20} more</li>}
              </ul>
            </div>
          )}
        </div>
      </Modal>
    )
  }

  return (
    <Modal
      size="md"
      title="Import leads from CSV"
      subtitle={table ? `${fileName} · ${rows.length.toLocaleString()} rows` : client.name}
      leading={<IconChip icon="upload" tone="brand" />}
      onClose={onClose}
      footer={
        <>
          <span className="error-text">{error}</span>
          <span className="row" style={{ gap: 8, flexWrap: 'nowrap' }}>
            <button className="btn btn-ghost" onClick={table ? () => setTable(null) : onClose} disabled={busy}>
              {table ? 'Choose another file' : 'Cancel'}
            </button>
            {table && (
              <button className="btn btn-primary" onClick={run} disabled={busy || map.phone < 0}>
                {busy ? <Spinner /> : <Icon name="upload" size={15} />} Import {rows.length.toLocaleString()} rows
              </button>
            )}
          </span>
        </>
      }
    >
      {!table ? (
        <div className="credit-form">
          <button type="button" className="drop-zone" onClick={() => fileRef.current?.click()}>
            <IconChip icon="upload" tone="brand" size="lg" />
            <strong>Choose a CSV file</strong>
            <span className="muted small">Export it from Excel, Google Sheets or your CRM. The first row must be the column names.</span>
          </button>
          <input
            ref={fileRef}
            type="file"
            accept=".csv,.txt,text/csv"
            hidden
            onChange={(e) => {
              const f = e.target.files?.[0]
              if (f) void load(f)
              e.target.value = ''
            }}
          />
          <p className="muted small">
            Phone numbers without a country code are taken as Indian. A number that's already a lead updates that lead instead of adding it twice.
          </p>
        </div>
      ) : (
        <div className="credit-form">
          <div className="section-body">
            {column('phone', 'Phone number *')}
            {column('email', 'Email')}
            {column('first', 'First name')}
            {column('last', 'Last name')}
            {map.first < 0 && map.last < 0 && column('full', 'Full name', 'Split into first and last name.')}
          </div>
          {headers.some((_, i) => !used.has(i)) && (
            <div>
              <span className="field-label">Other columns: keep as lead details</span>
              <span className="field-hint" style={{ display: 'block', marginBottom: 8 }}>
                The agent can use them on the call, e.g. {'{{'}
                {fieldKey(headers.find((_, i) => !used.has(i)) || 'city')}
                {'}}'} in its greeting or prompt.
              </span>
              <div className="chips">
                {headers.map((h, i) =>
                  used.has(i) || !h.trim() ? null : (
                    <label key={i} className={`chip-toggle${extra.has(i) ? ' on' : ''}`}>
                      <input
                        type="checkbox"
                        checked={extra.has(i)}
                        onChange={(e) => {
                          const next = new Set(extra)
                          if (e.target.checked) next.add(i)
                          else next.delete(i)
                          setExtra(next)
                        }}
                      />
                      {h}
                    </label>
                  ),
                )}
              </div>
            </div>
          )}
          <div>
            <span className="field-label">Preview</span>
            <div className="table-wrap preview-table">
              <table className="compact">
                <thead>
                  <tr>
                    <th>Phone</th>
                    <th>Name</th>
                    <th>Email</th>
                    <th>Details</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.slice(0, 5).map((r, i) => {
                    const lead = toLead(r)
                    return (
                      <tr key={i}>
                        <td className="mono nowrap">{lead.phone || <span className="error-text">missing</span>}</td>
                        <td>{[lead.first_name, lead.last_name].filter(Boolean).join(' ') || <span className="faint">–</span>}</td>
                        <td className="truncate" style={{ maxWidth: 160 }}>
                          {lead.email || <span className="faint">–</span>}
                        </td>
                        <td className="muted small truncate" style={{ maxWidth: 200 }}>
                          {Object.entries(lead.fields)
                            .map(([k, v]) => `${k}: ${v}`)
                            .join(' · ') || '–'}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      )}
    </Modal>
  )
}
