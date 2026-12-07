"""Knowledge base: structure-aware chunking and hybrid retrieval.

Design choices (each avoids a common RAG shortcut):
  * chunks follow document structure (headings) with overlap, so a chunk is a
    self-contained answer unit and carries its section path as context;
  * every chunk keeps provenance (page id, version, url, updated time) so answers
    can cite sources and stale pages can be re-ingested by version;
  * retrieval is hybrid: BM25 (exact terms like error codes "05", "AVS_MISMATCH")
    plus optional dense embeddings (Bedrock Titan) fused with reciprocal rank;
  * a minimum-score threshold means "no good match" is reported as such instead
    of feeding the LLM the least-bad chunk.

The index is a JSON file for portability. Swap `Index` for OpenSearch / pgvector /
Bedrock Knowledge Bases in production; the interface is search(query, k, groups, tenant).

Who may read a page is stated on the page, in two parts, and nothing is assumed:

    tenant_id   the tenant that owns it, or SHARED ("*") for a page every tenant may read
    access      the groups that may read it, or PUBLIC ("*") for everyone the owner allows

A page with no owner or no access list is readable by nobody. Both are checked inside the
search, before ranking, by every backend (visible() here; the same filter in each vector
store's query).
"""
from __future__ import annotations

import hashlib
import html
import inspect
import json
import math
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from urllib.parse import quote

from .pii import mask_pii

TOKEN = re.compile(r"[a-z0-9_]+")
# Bounded on purpose. With open-ended parts, a page of unclosed "<h1>" tags made every tag scan
# to the end of the page: seconds for 100 KB. A heading is at most 500 characters here.
HEADING = re.compile(r"<h([1-4])[^<>]{0,200}>(.{0,500}?)</h\1>", re.I | re.S)
TAG = re.compile(r"<[^<>]+>")


SHARED = "*"    # tenant_id of a page every tenant may read
PUBLIC = "*"    # in `access`: every group


def visible(owner: str, access: list[str] | None, tenant: str, groups: list[str] | None) -> bool:
    """May a caller of `tenant`, in `groups`, read a page owned by `owner` with this access list?"""
    if not owner or owner not in (SHARED, tenant):
        return False
    return PUBLIC in (access or []) or bool(set(access or []) & set(groups or []))


def acl_of(owner: str, access: list[str] | None) -> str:
    """One value for "who may read this", so a change of access is seen without comparing text."""
    return hashlib.sha256(json.dumps([owner, sorted(set(access or []))]).encode()).hexdigest()[:16]


def chunk_id(owner: str, doc_id: object, version: object, n: int) -> str:
    """One chunk's id: <page id>:v<version>:<n> for a shared page, with "<owner>/" in front for
    any other. The page id and version are percent-encoded, so an id holds a "/" only after an
    owner and a ":" only between its parts. Two different chunks then never share an id: not
    a shared page named "m_100/fees" and tenant m_100's page "fees", nor page "a:v1" at
    version 2 and page "a" at version "1:v2". An owner is a tenant id and holds neither
    character. Ids of shared pages with plain names are what they always were."""
    local = f"{quote(str(doc_id), safe='')}:v{quote(str(version), safe='')}:{n}"
    return local if owner == SHARED else f"{owner}/{local}"


def require_tenant_aware(kb) -> None:
    """Refuse a search backend whose search() has no `tenant` parameter: one that swallowed it
    in **kwargs would answer every tenant from the same pages."""
    search = getattr(kb, "search", None)
    if search is None or "tenant" not in inspect.signature(search).parameters:
        raise TypeError(f"{type(kb).__name__}.search must take `tenant`: knowledge is searched per tenant")


STOP = frozenset("""
    a an the is are was were be of to in on for and or but what how why does do did can i my me you your it
    this that with about explain tell please mean means work works look like general generally kind sort any
    some show give long take takes taking much often usually
""".split())


def tokenize(text: str) -> list[str]:
    return TOKEN.findall(text.lower())


def lexical_form(token: str) -> str:
    """Conservative plural normalization shared by ranking and coverage, not query expansion.

    Keep codes and singular endings such as 'status', 'business' and 'analysis'.
    This deliberately does not attempt general stemming or synonym resolution.
    """
    if token.isalpha() and len(token) > 3:
        if token.endswith("ies"):
            return token[:-3] + "y"
        if token.endswith("s") and not token.endswith(("ss", "us", "is")):
            return token[:-1]
    return token


def content_terms(text: str) -> set[str]:
    return {lexical_form(t) for t in tokenize(text) if t not in STOP}


@dataclass
class Chunk:
    id: str
    text: str
    title: str
    section: str
    source_url: str
    page_id: str
    version: int
    updated: str
    space: str = ""
    access: list[str] = field(default_factory=list)  # groups allowed to see it; empty: nobody
    tenant_id: str = ""                               # owner, or SHARED; empty: nobody
    embedding: list[float] | None = None
    # Retrieval-only context (e.g. written by Claude at ingestion). Used for embedding
    # and ranking, NEVER returned as evidence: grounding must be the source text itself.
    context: str = ""
    source: str = ""                                  # connector that produced it (local, s3, ...)


# ---------------------------------------------------------------- ingestion

def _clean(fragment: str) -> str:
    text = re.sub(r"<(br|/p|/li|/tr)[^>]*>", "\n", fragment, flags=re.I)
    text = html.unescape(TAG.sub(" ", text))
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", text)).strip()


def chunk_page(page: dict, max_words: int = 220, overlap: int = 40) -> list[Chunk]:
    """Split by headings first, then by word windows with overlap inside a section."""
    body = page["html"]
    sections: list[tuple[str, str]] = []
    path: list[tuple[int, str]] = []   # (level, heading); a heading closes deeper and same-level ones
    last = 0
    current = page["title"]
    for m in HEADING.finditer(body):
        sections.append((current, body[last:m.start()]))
        level, heading = int(m.group(1)), _clean(m.group(2))
        path = [(lv, h) for lv, h in path if lv < level] + [(level, heading)]
        current = " > ".join([page["title"], *(h for _, h in path)])
        last = m.end()
    sections.append((current, body[last:]))

    owner = str(page.get("tenant_id") or "")
    chunks: list[Chunk] = []
    for section, raw in sections:
        words = _clean(raw).split()
        if not words:
            continue
        step = max(1, max_words - overlap)
        for i in range(0, len(words), step):
            window = words[i : i + max_words]
            chunks.append(Chunk(
                id=chunk_id(owner, page["page_id"], page["version"], len(chunks)),
                text=" ".join(window), title=page["title"], section=section,
                source_url=page["url"], page_id=page["page_id"], version=page["version"],
                updated=page["updated"], space=page.get("space", ""),
                access=list(page.get("access") or []), tenant_id=owner,
            ))
            if i + max_words >= len(words):
                break
    return chunks


# ---------------------------------------------------------------- embeddings

def titan_embedder(region: str, model_id: str) -> Callable[[str], list[float]]:
    from . import aws  # lazy: boto3 is optional

    client = aws.client("bedrock-runtime", region, read_s=10, attempts=3)

    def embed(text: str) -> list[float]:
        resp = client.invoke_model(modelId=model_id, body=json.dumps(
            {"inputText": text[:8000], "dimensions": 512, "normalize": True}))
        return json.loads(resp["body"].read())["embedding"]

    return embed


def _cos(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


# ---------------------------------------------------------------- index

class Index:
    _generation: str | None

    def __init__(self, chunks: list[Chunk] | None = None, embed: Callable[[str], list[float]] | None = None):
        self.embed = embed
        self._reset(chunks or [])

    @property
    def generation(self) -> str:
        """Changes whenever a chunk, its owner or its access list does. It is derived from the
        content, not counted, so it is the same after a restart only if the index is the same:
        a shared cache then never serves a result from before an access change."""
        if self._generation is None:
            h = hashlib.sha256()
            for c in sorted(self.chunks, key=lambda c: c.id):
                h.update(f"{c.id}|{acl_of(c.tenant_id, c.access)}|{hashlib.sha256(c.text.encode()).hexdigest()}\n"
                         .encode())
            self._generation = h.hexdigest()[:16]
        return self._generation

    def _reset(self, chunks: list[Chunk]) -> None:
        """Rebuild every index structure from `chunks`."""
        self.chunks: list[Chunk] = []
        self._generation: str | None = None
        self._df: Counter = Counter()
        self._tf: list[Counter] = []
        self._len: list[int] = []
        for c in chunks:
            self.add(c)

    def upsert_page(self, page: dict) -> int:
        """Replace all chunks of a page (idempotent re-ingest on new versions). The same page id
        under another owner is another page and is left alone."""
        owner = str(page.get("tenant_id") or "")
        keep = [c for c in self.chunks if (c.page_id, c.tenant_id) != (page["page_id"], owner)]
        page = {**page, "html": mask_pii(page.get("html", ""))[0], "title": mask_pii(page.get("title", ""))[0]}
        new = chunk_page(page)
        if self.embed:
            for c in new:
                c.embedding = self.embed(f"{c.section}\n{c.text}")
        self._reset(keep)
        for c in new:
            self.add(c)
        return len(new)

    def add(self, c: Chunk) -> None:
        self._generation = None                                # any change invalidates cached searches
        toks = [lexical_form(t) for t in tokenize(f"{c.section} {c.text}")]
        tf = Counter(toks)
        self.chunks.append(c)
        self._tf.append(tf)
        self._len.append(len(toks))
        self._df.update(tf.keys())

    def _bm25(self, query: str, k1: float = 1.4, b: float = 0.75) -> list[float]:
        n = len(self.chunks) or 1
        avg = (sum(self._len) / n) or 1.0
        q = [lexical_form(t) for t in tokenize(query)]
        scores = []
        for tf, ln in zip(self._tf, self._len, strict=True):
            s = 0.0
            for t in q:
                if t in tf:
                    idf = math.log(1 + (n - self._df[t] + 0.5) / (self._df[t] + 0.5))
                    s += idf * tf[t] * (k1 + 1) / (tf[t] + k1 * (1 - b + b * ln / avg))
            scores.append(s)
        return scores

    def search(self, query: str, k: int = 4, groups: list[str] | None = None,
               min_bm25: float = 1.0, min_coverage: float = 0.5, tenant: str = "") -> list[dict]:
        """Hybrid search with owner and access filtering BEFORE ranking. Without `tenant` only
        pages shared with every tenant are searched.

        min_coverage: share of the query's content words a chunk must contain.
        Stops one incidental word ("standard") from counting as a match.
        """
        q_terms = content_terms(query)
        allowed = [i for i, c in enumerate(self.chunks) if visible(c.tenant_id, c.access, tenant, groups)]
        if not allowed:
            return []
        bm = self._bm25(query)
        lex = sorted(allowed, key=lambda i: bm[i], reverse=True)
        rankings = [lex]
        if self.embed and all(self.chunks[i].embedding for i in allowed):
            qv = self.embed(query)
            dense = sorted(allowed, key=lambda i: _cos(qv, self.chunks[i].embedding or []), reverse=True)
            rankings.append(dense)
        fused: dict[int, float] = {}
        for ranking in rankings:  # reciprocal rank fusion
            for r, i in enumerate(ranking):
                fused[i] = fused.get(i, 0.0) + 1.0 / (60 + r)
        out = []
        for i, _ in sorted(fused.items(), key=lambda kv: kv[1], reverse=True):
            if bm[i] < min_bm25 and len(rankings) == 1:
                continue  # lexical-only mode: drop non-matches instead of padding
            if q_terms and len(q_terms & set(self._tf[i])) / len(q_terms) < min_coverage:
                continue  # too few of the query's content words: not an answer
            c = self.chunks[i]
            out.append({"chunk_id": c.id, "title": c.title, "section": c.section,
                        "text": c.text, "source_url": c.source_url,
                        "version": c.version, "updated": c.updated,
                        "score": round(bm[i], 3)})
            if len(out) == k:
                break
        return out

    def save(self, path: str) -> None:
        with open(path, "w") as f:
            json.dump([asdict(c) for c in self.chunks], f)

    @classmethod
    def load(cls, path: str, embed=None) -> Index:
        with open(path) as f:
            return cls([Chunk(**d) for d in json.load(f)], embed)
