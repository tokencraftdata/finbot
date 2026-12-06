"""Pages withheld from search while their old access is still in the index.

Taking access away from a page means deleting its indexed chunks, and a delete can fail or take
time to show in searches. Until it is known to be done, the page must not be found by the old
readers. A hold says so somewhere the index's failure cannot reach: the ingestion run places it
before it deletes, and lifts it only after the delete succeeded and none of the old chunks can
still be searched. Every search drops held pages (retrieval.VectorKnowledge), for everyone:
a page that is briefly missing is the safe side of this.

    Holds(store)     kept in the session store's control values, one per owner, so the
                     ingestion job and every API or worker pod read the same list
    MemoryHolds()    one process: tests and a single box
"""
from __future__ import annotations

import threading
from typing import Any


class MemoryHolds:
    def __init__(self) -> None:
        self._held: dict[str, dict[str, dict]] = {}
        self._lock = threading.Lock()

    def place(self, tenant: str, doc_id: str, ids: list[str], acl: str | None) -> None:
        with self._lock:
            self._held.setdefault(tenant, {})[doc_id] = {"ids": list(ids), "acl": acl}

    def lift(self, tenant: str, doc_id: str) -> None:
        with self._lock:
            self._held.get(tenant, {}).pop(doc_id, None)

    def held(self, tenant: str) -> dict[str, dict]:
        """doc_id -> {"ids": the chunks to remove, "acl": the access they carry}."""
        with self._lock:
            return {d: dict(h) for d, h in self._held.get(tenant, {}).items()}


class Holds:
    """The same, in the shared store (ports.SessionStorePort control values)."""

    def __init__(self, store: Any):
        self.store = store

    @staticmethod
    def _key(tenant: str) -> str:
        return f"kb_holds:{tenant}"

    def place(self, tenant: str, doc_id: str, ids: list[str], acl: str | None) -> None:
        self.store.update_control(self._key(tenant),
                                  lambda v: {**(v or {}), doc_id: {"ids": list(ids), "acl": acl}})

    def lift(self, tenant: str, doc_id: str) -> None:
        self.store.update_control(self._key(tenant), lambda v: {d: h for d, h in (v or {}).items() if d != doc_id})

    def held(self, tenant: str) -> dict[str, dict]:
        return dict(self.store.read_control(self._key(tenant)) or {})
