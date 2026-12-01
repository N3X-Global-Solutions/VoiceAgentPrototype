import { useEffect, useRef, useState } from 'react'
import { Icon } from '@/components/Icon'
import { Modal } from '@/components/Modal'
import { Field, IconChip, Spinner, Toggle } from '@/components/ui'
import { api, type Client, type KnowledgeDoc } from '@/lib/api'
import { words } from '@/lib/format'

type Kind = KnowledgeDoc['kind']

function toBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result).split(',', 2)[1] ?? '')
    reader.onerror = () => reject(reader.error)
    reader.readAsDataURL(file)
  })
}

/** Add a document (write, upload, or import a web page), or edit one: text, title and which agents use it. */
export function DocModal({ client, docId, onClose, onChanged }: { client: Client; docId: string | null; onClose: () => void; onChanged: () => void }) {
  const [doc, setDoc] = useState<KnowledgeDoc | null>(null)
  const [kind, setKind] = useState<Kind>('text')
  const [title, setTitle] = useState('')
  const [content, setContent] = useState('')
  const [url, setUrl] = useState('')
  const [file, setFile] = useState<File | null>(null)
  const [allAgents, setAllAgents] = useState(true)
  const [agentIds, setAgentIds] = useState<string[]>([])
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const fileRef = useRef<HTMLInputElement>(null)
  const editing = doc !== null

  useEffect(() => {
    if (!docId) return
    api
      .knowledgeDoc(docId)
      .then((d) => {
        setDoc(d)
        setTitle(d.title)
        setContent(d.content)
        setAllAgents(d.all_agents)
        setAgentIds(d.agent_ids)
      })
      .catch((e) => setError(e instanceof Error ? e.message : String(e)))
  }, [docId])

  const agentsOk = allAgents || agentIds.length > 0
  const canAdd = agentsOk && (kind === 'text' ? content.trim().length > 0 : kind === 'file' ? !!file : /^https?:\/\/\S+\.\S+/.test(url.trim()))
  const dirty = doc && (title !== doc.title || content !== doc.content || allAgents !== doc.all_agents || JSON.stringify(agentIds) !== JSON.stringify(doc.agent_ids))

  const add = async () => {
    setBusy('add')
    setError('')
    try {
      const base = { kind, title: title.trim(), all_agents: allAgents, agent_ids: agentIds }
      const created =
        kind === 'text'
          ? await api.addKnowledge(client.id, { ...base, content })
          : kind === 'file' && file
            ? await api.addKnowledge(client.id, { ...base, filename: file.name, data_base64: await toBase64(file) })
            : await api.addKnowledge(client.id, { ...base, url: url.trim() })
      onChanged()
      // Show what was read from the file or page, so it can be checked and tidied.
      setDoc(created)
      setTitle(created.title)
      setContent(created.content)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy('')
    }
  }

  const save = async () => {
    if (!doc) return
    setBusy('save')
    setError('')
    try {
      const saved = await api.updateKnowledge(doc.id, { title: title.trim() || doc.title, content, all_agents: allAgents, agent_ids: agentIds })
      setDoc(saved)
      onChanged()
      onClose()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy('')
    }
  }

  const remove = async () => {
    if (!doc || !confirm(`Delete "${doc.title}"? Agents stop using it on their next call.`)) return
    setBusy('delete')
    try {
      await api.deleteKnowledge(doc.id)
      onChanged()
      onClose()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
      setBusy('')
    }
  }

  if (docId && !doc) {
    return (
      <Modal title="Document" size="md" onClose={onClose}>
        <div className="splash" style={{ minHeight: 200 }}>
          {error ? <span className="error-text">{error}</span> : <Spinner />}
        </div>
      </Modal>
    )
  }

  const agentPicker = (
    <div className="field">
      <span className="field-label">Used by</span>
      <Toggle checked={allAgents} onChange={setAllAgents} label="All agents" hint="Including agents added later." />
      {!allAgents && (
        <div className="chips" style={{ marginTop: 10 }}>
          {client.agents.map((a) => (
            <label key={a.id} className={`chip-toggle${agentIds.includes(a.id) ? ' on' : ''}`}>
              <input type="checkbox" checked={agentIds.includes(a.id)} onChange={(e) => setAgentIds(e.target.checked ? [...agentIds, a.id] : agentIds.filter((x) => x !== a.id))} />
              {a.name}
            </label>
          ))}
        </div>
      )}
    </div>
  )

  return (
    <Modal
      size="md"
      title={editing ? doc.title : 'Add a document'}
      subtitle={editing ? `${doc.source || 'Written'} · ~${words(content.length)} words` : client.name}
      leading={<IconChip icon="book" tone="brand" />}
      onClose={onClose}
      footer={
        <>
          <span className="error-text">{error}</span>
          <span className="row" style={{ gap: 8, flexWrap: 'nowrap' }}>
            {editing ? (
              <>
                <button className="btn btn-danger btn-sm" onClick={remove} disabled={!!busy}>
                  <Icon name="trash" size={14} /> Delete
                </button>
                <button className="btn btn-ghost" onClick={onClose}>
                  {dirty ? 'Cancel' : 'Close'}
                </button>
                <button className="btn btn-primary" onClick={save} disabled={!dirty || !!busy || !content.trim() || !agentsOk}>
                  {busy === 'save' ? <Spinner /> : null} Save
                </button>
              </>
            ) : (
              <>
                <button className="btn btn-ghost" onClick={onClose}>
                  Cancel
                </button>
                <button className="btn btn-primary" onClick={add} disabled={!canAdd || !!busy}>
                  {busy === 'add' ? (
                    <>
                      <Spinner /> {kind === 'url' ? 'Reading the page…' : kind === 'file' ? 'Reading the file…' : 'Adding…'}
                    </>
                  ) : (
                    <>
                      <Icon name="plus" size={15} /> Add
                    </>
                  )}
                </button>
              </>
            )}
          </span>
        </>
      }
    >
      <div className="credit-form">
        {!editing && (
          <div className="segmented full">
            <button type="button" className={kind === 'text' ? 'active' : ''} onClick={() => setKind('text')}>
              <Icon name="fileText" size={14} /> Write
            </button>
            <button type="button" className={kind === 'file' ? 'active' : ''} onClick={() => setKind('file')}>
              <Icon name="upload" size={14} /> Upload file
            </button>
            <button type="button" className={kind === 'url' ? 'active' : ''} onClick={() => setKind('url')}>
              <Icon name="globe" size={14} /> Web page
            </button>
          </div>
        )}

        <Field label="Title" hint={!editing && kind !== 'text' ? 'Optional: taken from the file or page.' : undefined}>
          <input value={title} onChange={(e) => setTitle(e.target.value)} placeholder="e.g. Prices and offers" />
        </Field>

        {editing || kind === 'text' ? (
          <Field
            label="Content"
            hint={
              editing
                ? 'This is what the agent reads. Tidy it up: remove menus, footers and anything irrelevant.'
                : 'Plain text works best: short paragraphs or question-and-answer pairs.'
            }
          >
            <textarea
              className="prompt"
              rows={editing ? 16 : 12}
              value={content}
              onChange={(e) => setContent(e.target.value)}
              placeholder={'Opening hours: Monday to Saturday, 10 AM to 8 PM.\n\nQ: Do you offer EMI?\nA: Yes, on orders above 50,000 rupees.'}
            />
          </Field>
        ) : kind === 'file' ? (
          <>
            <button type="button" className="drop-zone" onClick={() => fileRef.current?.click()}>
              <IconChip icon="upload" tone="brand" size="lg" />
              <strong>{file ? file.name : 'Choose a file'}</strong>
              <span className="muted small">{file ? `${(file.size / 1024).toFixed(0)} KB · click to change` : 'PDF, Word (.docx), .txt or .md, up to 8 MB'}</span>
            </button>
            <input
              ref={fileRef}
              type="file"
              accept=".pdf,.docx,.txt,.md,.csv"
              hidden
              onChange={(e) => {
                setFile(e.target.files?.[0] ?? null)
                e.target.value = ''
              }}
            />
            <p className="muted small">Scanned PDFs (images only) have no text to read; paste their text with Write instead.</p>
          </>
        ) : (
          <Field label="Page address" hint="A public page, e.g. your pricing or FAQ page. Its text is copied in once; add it again to refresh it.">
            <input value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://www.example.com/faq" inputMode="url" />
          </Field>
        )}

        {agentPicker}
      </div>
    </Modal>
  )
}
