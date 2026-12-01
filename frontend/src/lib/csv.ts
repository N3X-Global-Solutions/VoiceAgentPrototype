/** Parse CSV text (RFC 4180: quoted fields, "" escapes, commas and newlines inside quotes).
 *  Also accepts semicolon- or tab-separated files (as Excel exports in some locales). */
export function parseCsv(text: string): string[][] {
  const clean = text.replace(/^﻿/, '') // Excel's byte-order mark
  const firstLine = clean.split(/\r?\n/, 1)[0] ?? ''
  const delimiter = [',', ';', '\t'].reduce((best, d) => (firstLine.split(d).length > firstLine.split(best).length ? d : best), ',')
  const rows: string[][] = []
  let row: string[] = []
  let field = ''
  let quoted = false
  for (let i = 0; i < clean.length; i++) {
    const ch = clean[i]
    if (quoted) {
      if (ch === '"' && clean[i + 1] === '"') {
        field += '"'
        i++
      } else if (ch === '"') {
        quoted = false
      } else {
        field += ch
      }
    } else if (ch === '"' && field === '') {
      quoted = true
    } else if (ch === delimiter) {
      row.push(field)
      field = ''
    } else if (ch === '\n' || ch === '\r') {
      if (ch === '\r' && clean[i + 1] === '\n') i++
      row.push(field)
      if (row.some((c) => c.trim())) rows.push(row)
      row = []
      field = ''
    } else {
      field += ch
    }
  }
  row.push(field)
  if (row.some((c) => c.trim())) rows.push(row)
  return rows.map((r) => r.map((c) => c.trim()))
}

/** The column that most likely holds a value, by header name. */
export function guessColumn(headers: string[], ...patterns: RegExp[]): number {
  for (const pattern of patterns) {
    const i = headers.findIndex((h) => pattern.test(h.trim().toLowerCase()))
    if (i >= 0) return i
  }
  return -1
}
