"""Ingestion pipeline (template method): source -> screen -> chunk -> embed -> vector DB.

    A run ingests for ONE owner (`tenant_id`: a tenant, or "*" for pages shared with every
    tenant). It lists, replaces and deletes that owner's documents only.

    for each document from the source:
      0. refuse it if it names another owner, or says nobody may read it (no access list)
      1. skip if its version AND its access list are already indexed   (incremental, idempotent)
      2. screen: prompt-injection text -> QUARANTINE        (never indexed; human review)
                 card numbers / secrets  -> masked before embedding
      3. chunk (strategy; optionally Claude-contextualised)
      4. embed in batches (Bedrock; retries + breaker)
      5. upsert new chunk ids, THEN delete the doc's old ids (no window with zero chunks)
         If who may read it changed, the old chunks are deleted as soon as that is known,
         before screening, chunking or embedding: whatever fails afterwards, the page is
         missing, never readable by a group that lost access. If that deletion itself
         fails, the page is listed under `still_readable` for an operator.
    full_sync=True: docs that vanished from the source are deleted from the index.

Access is not part of a document's version: a source can change who may read a page
without touching its text. So the access list is compared on every run (records carry
`acl`, a hash of owner and groups), and a change re-indexes the page.

A failure on one document is recorded and the run continues; the report lists
indexed / skipped / quarantined / failed / deleted so an operator can act.
Model-written answers are never a source: the human review queue
(Chatbot.feedback) fixes the source docs, which then flow back through here.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from ..guardrails import INJECTION
from ..knowledge import Chunk, acl_of
from ..pii import mask_pii

log = logging.getLogger("finbot.ingest")


@dataclass
class IngestReport:
    indexed_docs: int = 0
    chunks: int = 0
    skipped_unchanged: int = 0
    quarantined: list = field(default_factory=list)   # (doc_id, reason)
    failed: list = field(default_factory=list)        # (doc_id, error)
    deleted_docs: int = 0
    masked_pii: int = 0
    access_changed: int = 0                           # re-indexed because who may read it changed
    still_readable: list = field(default_factory=list)   # doc ids whose old access could not be removed
    withheld: list = field(default_factory=list)      # doc ids kept out of every search until cleanup is confirmed
    seconds: float = 0.0


class IngestionPipeline:
    def __init__(self, source, chunker, embedder, store, batch_size: int = 32, *, tenant_id: str, holds=None,
                 confirm_s: float = 0, sleep=time.sleep):
        """`holds` (holds.Holds): where a page is marked "not to be found" while its old access
        is being removed. Without it, a failed removal is reported and the page stays readable.
        `confirm_s`: how long to wait, after a removal, for searches to stop finding the chunks.
        A store that shows a delete to searches only after a refresh needs some; with none, the
        page stays withheld until the next run confirms it."""
        self.confirm_s, self.sleep = confirm_s, sleep
        if not tenant_id:
            raise ValueError('an ingestion run needs an owner: a tenant id, or "*" for shared pages')
        self.source, self.chunker, self.embedder, self.store = source, chunker, embedder, store
        self.batch_size, self.tenant_id, self.holds = batch_size, tenant_id, holds

    def screen(self, doc: dict) -> str | None:
        """Reason to quarantine, or None. Retrieved text is untrusted input to the model."""
        from ..knowledge import _clean
        if INJECTION.search(_clean(doc["html"])):
            return "prompt_injection_pattern"
        return None

    def _pull(self, have: dict, doc_id: str, rep: IngestReport) -> None:
        """Remove a document's indexed chunks because they must no longer be read.

        With holds, the page is first withheld from every search, and stays so until the store
        has removed the chunks and none can still be found: a delete that fails, half happens
        or has not reached searches yet leaves it withheld (`rep.withheld`), not readable.
        Without holds, or if the hold itself could not be placed, the page is still readable
        as it was, and the report says so (`rep.still_readable`)."""
        if not have:
            return
        held = False
        if self.holds is not None:
            try:
                self.holds.place(self.tenant_id, doc_id, have["ids"], have.get("acl"))
                held = True
            except Exception as e:  # noqa: BLE001 - go on to the delete; the report says which protection held
                log.error("could not withhold %s before removing its access: %s", doc_id, type(e).__name__)
        unsure = rep.withheld if held else rep.still_readable
        try:
            self.store.delete_ids(have["ids"])
            found = self._still_found(have)
        except Exception:
            unsure.append(doc_id)
            raise
        if found:                                  # deleted, but searches have not caught up
            unsure.append(doc_id)
        elif held:
            self.holds.lift(self.tenant_id, doc_id)

    def _still_found(self, have: dict) -> bool:
        """Whether a search can still find the removed chunks, asked again for up to `confirm_s`."""
        lingering = getattr(self.store, "lingering", None)
        if lingering is None:
            return False
        waited, step = 0.0, min(5.0, max(1.0, self.confirm_s / 10))
        while lingering(have["ids"], have.get("acl")):
            if waited >= self.confirm_s:
                return True
            self.sleep(step)
            waited += step
        return False

    def _finish_holds(self, rep: IngestReport) -> None:
        """Holds an earlier run left: try the removal again, and lift what is now clean."""
        if self.holds is None:
            return
        lingering = getattr(self.store, "lingering", None)
        for doc_id, hold in self.holds.held(self.tenant_id).items():
            try:
                if lingering and not lingering(hold["ids"], hold.get("acl")):
                    self.holds.lift(self.tenant_id, doc_id)    # the earlier delete has reached searches
                    continue
                self._pull(hold, doc_id, rep)
            except Exception as e:  # noqa: BLE001 - it stays withheld; the next run tries again
                rep.failed.append((doc_id, f"{type(e).__name__}: {e}"[:200]))

    def to_record(self, doc: dict, c: Chunk, vector: list[float]) -> dict:
        return {"id": c.id, "doc_id": doc["page_id"], "tenant_id": self.tenant_id,
                "version": str(doc["version"]), "acl": acl_of(self.tenant_id, doc["access"]), "text": c.text,
                "context": c.context, "title": c.title, "section": c.section, "source_url": c.source_url,
                "updated": c.updated, "source": doc.get("source", ""), "access": list(doc["access"]),
                "embed_model": self.embedder.name, "vector": vector}

    def run(self, full_sync: bool = False) -> IngestReport:
        t0, rep = time.time(), IngestReport()
        self._finish_holds(rep)                    # before reading the index: this may remove chunks
        existing = self.store.doc_index(self.tenant_id)
        seen: set[str] = set()
        for doc in self.source.documents():
            doc_id = doc["page_id"]
            seen.add(doc_id)
            try:
                have = existing.get(doc_id, {})
                owner, access = doc.get("tenant_id") or self.tenant_id, list(doc.get("access") or [])
                if owner != self.tenant_id:
                    raise ValueError(f"belongs to {owner!r}, this run ingests for {self.tenant_id!r}")
                if not access:
                    # Nobody is named, and nobody is not everybody. Pull what was indexed too:
                    # the page may have been readable until now.
                    self._pull(have, doc_id, rep)
                    raise ValueError('no access list: name the groups that may read it, or "*"')
                acl = acl_of(owner, access)
                if have.get("version") == str(doc["version"]) and have.get("acl") == acl:
                    rep.skipped_unchanged += 1
                    continue
                if have and have.get("acl") != acl:
                    # Access changed: the old chunks go now. Nothing below (a model call to
                    # write context, an embedding call, the write) may keep them readable.
                    self._pull(have, doc_id, rep)
                    rep.access_changed += 1
                    have = {}
                reason = self.screen(doc)
                if reason:
                    rep.quarantined.append((doc_id, reason))
                    self._pull(have, doc_id, rep)    # a previously clean doc turned bad
                    continue
                # Mask the whole document BEFORE chunking: a card number split across a chunk
                # boundary or an overlap would otherwise survive in both halves.
                doc = {**doc, "tenant_id": owner, "access": access}
                for key in ("html", "title"):
                    doc[key], found = mask_pii(str(doc.get(key, "")))
                    rep.masked_pii += len(found)
                chunks = self.chunker.chunk(doc)
                for c in chunks:   # Claude-written context could repeat a number: mask that too
                    c.context, found = mask_pii(c.context or "")
                    rep.masked_pii += len(found)
                records = []
                for i in range(0, len(chunks), self.batch_size):
                    batch = chunks[i:i + self.batch_size]
                    vecs = self.embedder.embed_documents(
                        [f"{c.title} > {c.section}\n{c.context}\n{c.text}".strip() for c in batch])
                    records += [self.to_record(doc, c, v) for c, v in zip(batch, vecs, strict=True)]
                self.store.upsert(records)
                stale = set(have.get("ids", [])) - {r["id"] for r in records}
                if stale:
                    self.store.delete_ids(sorted(stale))
                rep.indexed_docs += 1
                rep.chunks += len(records)
            except Exception as e:  # noqa: BLE001 - one bad doc must not stop the sync
                rep.failed.append((doc_id, f"{type(e).__name__}: {e}"[:200]))
        if full_sync:
            for doc_id, info in existing.items():
                if doc_id not in seen:
                    try:
                        self._pull(info, doc_id, rep)      # a page that is gone must stop being read
                        rep.deleted_docs += 1
                    except Exception as e:  # noqa: BLE001 - reported; the other pages still go
                        rep.failed.append((doc_id, f"{type(e).__name__}: {e}"[:200]))
        rep.seconds = round(time.time() - t0, 2)
        return rep
