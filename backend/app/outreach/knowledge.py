"""Knowledge base: documents a client's agents answer from.

How an agent uses them, per call:
- small (all its documents together fit in KB_PROMPT_CHARS): added to the system prompt. No extra
  latency; repeated prompt text is billed at the provider's cheap cached-token rate.
- larger: the agent gets a search_knowledge_base tool. Search is keyword ranking (BM25) over
  paragraph-sized chunks, done in Python: a client's documents are small enough, and there is no
  index to keep in sync.
"""

import io
import math
import os
import re
import zipfile
from collections import Counter
from dataclasses import dataclass
from html.parser import HTMLParser
from xml.etree import ElementTree

import httpx
from fastapi import HTTPException
from sqlmodel import Session, select

from app.core.db import Agent, KnowledgeDoc
from app.core.netguard import UnsafeUrl, check_public_url

KB_PROMPT_CHARS = int(os.getenv("KB_PROMPT_CHARS", "24000"))  # up to this, documents go in the prompt
MAX_DOC_CHARS = 200_000
MAX_CLIENT_CHARS = 1_000_000
MAX_UPLOAD_BYTES = 8 * 1024 * 1024
SEARCH_TOOL = "search_knowledge_base"
SEARCH_PARAMETERS = {"query": {"type": "string", "description": "What to look up, in a few English keywords"}}
SEARCH_DESCRIPTION = (
    "Search the business's knowledge base (products, prices, policies, FAQs, locations, timings). "
    "Use it whenever the caller asks something these instructions don't answer, before saying you don't know."
)


# ---------------------------------------------------------------- getting text in


def clean_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"[ \t ]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def extract_file(filename: str, data: bytes) -> str:
    """Text from an uploaded PDF, Word (.docx) or text file."""
    name = filename.lower()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "That file is larger than 8 MB.")
    if name.endswith(".pdf"):
        from pypdf import PdfReader

        try:
            reader = PdfReader(io.BytesIO(data))
            text = "\n\n".join(page.extract_text() or "" for page in reader.pages)
        except Exception as e:
            raise HTTPException(422, f"Couldn't read that PDF: {e}") from e
        if not text.strip():
            raise HTTPException(422, "That PDF has no text layer (it may be scanned images). Paste the text instead.")
        return clean_text(text)
    if name.endswith(".docx"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                root = ElementTree.fromstring(z.read("word/document.xml"))
        except Exception as e:
            raise HTTPException(422, f"Couldn't read that Word file: {e}") from e
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        paragraphs = ["".join(t.text or "" for t in p.iter(f"{ns}t")) for p in root.iter(f"{ns}p")]
        return clean_text("\n".join(paragraphs))
    if name.endswith((".txt", ".md", ".csv", ".json")):
        return clean_text(data.decode("utf-8", errors="replace"))
    raise HTTPException(422, "Upload a PDF, Word (.docx), .txt, .md or .csv file.")


class _PageText(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "nav", "footer", "header", "form"}
    BLOCK = {"p", "div", "section", "article", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.parts.append(data)


async def fetch_url(url: str) -> tuple[str, str]:
    """(title, text) of a public web page or PDF. Every redirect is checked too."""
    current = url
    async with httpx.AsyncClient(timeout=20, follow_redirects=False, headers={"User-Agent": "VoicePilot-KnowledgeBase/1.0"}) as client:
        for _ in range(4):
            try:
                await check_public_url(current)
            except UnsafeUrl as e:
                raise HTTPException(422, str(e)) from e
            try:
                resp = await client.get(current)
            except httpx.HTTPError as e:
                raise HTTPException(422, f"Couldn't open that page: {e}") from e
            if resp.is_redirect and resp.headers.get("location"):
                current = str(resp.url.join(resp.headers["location"]))
                continue
            break
        else:
            raise HTTPException(422, "That page redirects too many times.")
    if resp.status_code >= 400:
        raise HTTPException(422, f"That page answered with error {resp.status_code}.")
    if len(resp.content) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "That page is larger than 8 MB.")
    kind = resp.headers.get("content-type", "").lower()
    if "pdf" in kind or current.lower().endswith(".pdf"):
        return current.rsplit("/", 1)[-1] or current, extract_file("page.pdf", resp.content)
    if "html" in kind or "<html" in resp.text[:500].lower():
        parser = _PageText()
        parser.feed(resp.text)
        return clean_text(parser.title) or current, clean_text("".join(parser.parts))
    return current, clean_text(resp.text)


def check_sizes(db: Session, client_id: str, content: str, replacing: str = "") -> None:
    if not content.strip():
        raise HTTPException(422, "The document is empty.")
    if len(content) > MAX_DOC_CHARS:
        raise HTTPException(413, f"A document can have up to {MAX_DOC_CHARS:,} characters; this one has {len(content):,}. Split it in parts.")
    others = sum(d.chars for d in db.exec(select(KnowledgeDoc).where(KnowledgeDoc.client_id == client_id)).all() if d.id != replacing)
    if others + len(content) > MAX_CLIENT_CHARS:
        raise HTTPException(413, f"The knowledge base is limited to {MAX_CLIENT_CHARS:,} characters per client.")


# ---------------------------------------------------------------- using it on calls


def docs_for_agent(db: Session, agent: Agent) -> list[KnowledgeDoc]:
    docs = db.exec(select(KnowledgeDoc).where(KnowledgeDoc.client_id == agent.client_id).order_by(KnowledgeDoc.created_at)).all()
    return [d for d in docs if d.all_agents or agent.id in (d.agent_ids or [])]


@dataclass
class Knowledge:
    prompt: str  # added to the system prompt ("" if none, or if it's too big and searched instead)
    search_docs: list[KnowledgeDoc]  # non-empty = give the agent the search tool


def knowledge_for(docs: list[KnowledgeDoc]) -> Knowledge:
    if not docs:
        return Knowledge("", [])
    if sum(d.chars for d in docs) <= KB_PROMPT_CHARS:
        body = "\n\n".join(f"### {d.title}\n{d.content}" for d in docs)
        return Knowledge(
            "Knowledge base. Answer questions about the business from this information. If something isn't "
            "covered here or in your instructions, say you'll check and get back, and never make up "
            f"details like prices or dates.\n\n{body}",
            [],
        )
    return Knowledge(
        f"A knowledge base about the business is available through the {SEARCH_TOOL} tool. Use it whenever the "
        "caller asks about products, prices, policies or other details not in these instructions, and answer "
        "from what it returns. If it finds nothing, say you'll check and get back; never make up details.",
        docs,
    )


_WORD = re.compile(r"\w+", re.UNICODE)
_chunk_cache: dict[tuple[str, str], list[str]] = {}


def _chunks(doc: KnowledgeDoc, size: int = 900) -> list[str]:
    key = (doc.id, str(doc.updated_at))
    if key not in _chunk_cache:
        out, current = [], ""
        for para in doc.content.split("\n"):
            if current and len(current) + len(para) > size:
                out.append(current)
                current = ""
            current = f"{current}\n{para}" if current else para
            while len(current) > size * 2:  # one very long paragraph
                out.append(current[:size])
                current = current[size:]
        if current.strip():
            out.append(current)
        _chunk_cache[key] = out
    return _chunk_cache[key]


def search(docs: list[KnowledgeDoc], query: str, limit: int = 3) -> list[dict]:
    """The best-matching passages (BM25 over word tokens)."""
    terms = [t.lower() for t in _WORD.findall(query) if len(t) > 1]
    if not terms:
        return []
    passages = [(d.title, c, Counter(t.lower() for t in _WORD.findall(c))) for d in docs for c in _chunks(d)]
    if not passages:
        return []
    n = len(passages)
    avg = sum(sum(p[2].values()) for p in passages) / n or 1
    df = {t: sum(1 for p in passages if t in p[2]) for t in set(terms)}
    scored = []
    for title, text, counts in passages:
        length = sum(counts.values()) or 1
        score = 0.0
        for t in terms:
            if not counts.get(t):
                continue
            idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
            tf = counts[t]
            score += idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * length / avg))
        if score > 0:
            scored.append((score, title, text))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [{"document": title, "text": text.strip()} for _, title, text in scored[:limit]]


def search_result(docs: list[KnowledgeDoc], query: str) -> dict:
    hits = search(docs, query)
    if not hits:
        return {"results": [], "note": "Nothing in the knowledge base matches. Say you'll check and get back."}
    return {"results": hits}
