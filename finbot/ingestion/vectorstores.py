"""Vector stores (adapters behind one port). Ingestion ends here; the chatbot reads here.

    local       JSON file, brute-force cosine. Dev/tests and small corpora.
    opensearch  Amazon OpenSearch Serverless (vector search collection), k-NN with
                filter, SigV4 auth from the IAM role.
    pgvector    Postgres / Aurora with the pgvector extension (HNSW index).
    chroma      ChromaDB, a common self-hosted option.

Record = one chunk: id, doc_id, tenant_id, version, acl, text, context, title, section,
source_url, updated, source, access, embed_model, vector.

One store holds every tenant's chunks. Each record names its owner (`tenant_id`, or "*"
for pages shared with every tenant) and its access list ("*" for every group), and both
are filtered INSIDE the query, so another tenant's chunk, or a restricted one, never
reaches the model. Chroma metadata cannot hold lists, so that adapter filters the owner
in the query, over-fetches, and filters access in code before returning.

doc_index(tenant) lists one owner's documents only: a sync or a deletion for one tenant
cannot see, and so cannot touch, another's. A record written before owners existed has
no `tenant_id`; it is listed and returned for nobody.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from typing import Protocol

from ..knowledge import PUBLIC, SHARED, acl_of, visible


class VectorStore(Protocol):
    def upsert(self, records: list[dict]) -> None: ...

    # Every id is gone when this returns, or it raises: a delete that half happened is a failure.
    def delete_ids(self, ids: list[str]) -> None: ...

    # Optional, for a store whose deletes show in searches later:
    #   lingering(ids, acl) -> bool    can a search still find any of `ids` carrying `acl`

    # doc_id -> {"version": v, "acl": a, "ids": [...]}, for the documents `tenant` owns
    def doc_index(self, tenant: str) -> dict[str, dict]: ...

    def query(self, vector: list[float], k: int, groups: list[str], tenant: str) -> list[tuple[float, dict]]: ...


class DeleteFailed(RuntimeError):
    """Some chunks that were to be removed are still in the index."""


def _owners(tenant: str) -> list[str]:
    """Whose pages a caller of `tenant` may be shown: its own and the shared ones."""
    return [SHARED, tenant] if tenant and tenant != SHARED else [SHARED]


def _index(rows) -> dict[str, dict]:
    """rows: (chunk id, doc_id, version, acl) of one owner's chunks."""
    out: dict[str, dict] = {}
    for i, doc, version, acl in rows:
        out.setdefault(doc, {"version": version, "acl": acl, "ids": []})["ids"].append(i)
    return out


def _cos(a, b):
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    return dot / ((math.sqrt(sum(x * x for x in a)) or 1) * (math.sqrt(sum(y * y for y in b)) or 1))


class LocalVectorStore:
    def __init__(self, path: str = ""):
        self.path = path
        self.records: dict[str, dict] = {}
        if path and os.path.exists(path):
            with open(path) as f:
                self.records = {r["id"]: r for r in json.load(f)}

    def upsert(self, records):
        for r in records:
            self.records[r["id"]] = r
        self._save()

    def delete_ids(self, ids):
        for i in ids:
            self.records.pop(i, None)
        self._save()

    @property
    def generation(self) -> str:
        """Changes with any chunk, owner or access list, and is the same after a restart only
        if the store is: what a search cache may key on (cache.CachedKnowledge)."""
        h = hashlib.sha256()
        for i in sorted(self.records):
            r = self.records[i]
            h.update(f"{i}|{r.get('version')}|{acl_of(r.get('tenant_id', ''), r.get('access'))}\n".encode())
        return h.hexdigest()[:16]

    def doc_index(self, tenant):
        return _index((r["id"], r["doc_id"], r["version"], r.get("acl")) for r in self.records.values()
                      if tenant and r.get("tenant_id") == tenant)

    def query(self, vector, k, groups, tenant):
        for r in self.records.values():   # one check, before scoring: mismatched sizes give meaningless scores
            if len(r["vector"]) != len(vector):
                raise RuntimeError(f"index built with {len(r['vector'])}-dim vectors ({r.get('embed_model')}), "
                                   f"query vector has {len(vector)}")
            break
        scored = [(_cos(vector, r["vector"]), r) for r in self.records.values()
                  if visible(r.get("tenant_id", ""), r.get("access"), tenant, groups)]
        return sorted(scored, key=lambda x: x[0], reverse=True)[:k]

    def _save(self):
        if self.path:
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(list(self.records.values()), f)
            os.replace(tmp, self.path)  # atomic: a crash never leaves a half-written index


class OpenSearchVectorStore:
    """Amazon OpenSearch Serverless. Index mapping: see MAPPING (create once)."""

    def __init__(self, endpoint: str, index: str, region: str, dims: int):
        import boto3
        from opensearchpy import AWSV4SignerAuth, OpenSearch, RequestsHttpConnection  # lazy: pip install opensearch-py
        auth = AWSV4SignerAuth(boto3.Session().get_credentials(), region, "aoss")
        self.os = OpenSearch(hosts=[{"host": endpoint.replace("https://", ""), "port": 443}], http_auth=auth,
                             use_ssl=True, verify_certs=True, connection_class=RequestsHttpConnection, timeout=30)
        self.index, self.dims = index, dims

    def mapping(self) -> dict:
        return {"settings": {"index.knn": True},
                "mappings": {"properties": {
                    "vector": {"type": "knn_vector", "dimension": self.dims,
                               "method": {"name": "hnsw", "engine": "faiss", "space_type": "innerproduct"}},
                    "doc_id": {"type": "keyword"}, "version": {"type": "keyword"}, "access": {"type": "keyword"},
                    "tenant_id": {"type": "keyword"}, "acl": {"type": "keyword"},
                    "text": {"type": "text"}, "context": {"type": "text"}, "source": {"type": "keyword"}}}}

    @staticmethod
    def filter(groups, tenant) -> dict:
        """Owner and access, both inside the k-NN query. A record with no `tenant_id` matches neither."""
        return {"bool": {"filter": [{"terms": {"tenant_id": _owners(tenant)}},
                                    {"terms": {"access": [PUBLIC, *(groups or [])]}}]}}

    def upsert(self, records):
        from opensearchpy import helpers
        helpers.bulk(self.os, ({"_index": self.index, "_id": r["id"], "_source": r} for r in records))

    def delete_ids(self, ids):
        """Raises DeleteFailed unless every id is gone. A bulk request answers 200 even when
        single deletes were refused (403), throttled (429) or failed, so each result is read;
        an id that was not there (404) is gone already."""
        from opensearchpy import helpers
        _done, problems = helpers.bulk(self.os, ({"_op_type": "delete", "_index": self.index, "_id": i} for i in ids),
                                       raise_on_error=False, raise_on_exception=False)
        failed = sorted({str((p.get("delete") or {}).get("status", "error")) for p in problems or []
                         if (p.get("delete") or {}).get("status") != 404})
        if failed:
            raise DeleteFailed(f"{len(problems)} of {len(ids)} deletes did not happen (status {', '.join(failed)})")

    def lingering(self, ids, acl) -> bool:
        """Whether a search can still find any of `ids` carrying `acl`. A delete shows in
        searches only after the index refreshes, so "deleted" is not yet "not found"."""
        # A chunk indexed before access lists were recorded has no `acl` to match on: then any
        # of the ids still being found counts.
        match = [{"ids": {"values": list(ids)}}, *([{"term": {"acl": acl}}] if acl else [])]
        body = {"size": 0, "track_total_hits": True, "query": {"bool": {"filter": match}}}
        total = self.os.search(index=self.index, body=body)["hits"]["total"]
        return bool(total["value"] if isinstance(total, dict) else total)

    def doc_index(self, tenant):
        rows = []
        body = {"_source": ["doc_id", "version", "acl"], "query": {"term": {"tenant_id": tenant}}, "size": 1000}
        r = self.os.search(index=self.index, body=body, scroll="2m")
        while r["hits"]["hits"]:
            rows += [(h["_id"], h["_source"]["doc_id"], h["_source"]["version"], h["_source"].get("acl"))
                     for h in r["hits"]["hits"]]
            r = self.os.scroll(scroll_id=r["_scroll_id"], scroll="2m")
        return _index(rows)

    def query(self, vector, k, groups, tenant):
        body = {"size": k, "_source": {"excludes": ["vector"]}, "query": {"knn": {"vector": {
            "vector": vector, "k": k, "filter": self.filter(groups, tenant)}}}}
        r = self.os.search(index=self.index, body=body)
        return [(h["_score"], h["_source"]) for h in r["hits"]["hits"]]


class PgVectorStore:
    """Postgres/Aurora + pgvector. DDL in self.ddl(); vectors normalised, so <#> = -inner product."""

    def __init__(self, dsn: str, table: str = "kb_chunks", dims: int = 1024):
        # The table name is spliced into SQL (identifiers can't be bound parameters), so it must be a
        # plain identifier; every value goes through bound parameters.
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", table):
            raise ValueError(f"invalid table name {table!r}")
        import psycopg  # lazy: pip install "psycopg[binary]"
        self.conn = psycopg.connect(dsn, autocommit=True)
        self.table, self.dims = table, int(dims)

    def ddl(self) -> str:
        return (f"CREATE EXTENSION IF NOT EXISTS vector; CREATE TABLE IF NOT EXISTS {self.table} ("
                f"id text PRIMARY KEY, doc_id text NOT NULL, version text NOT NULL, access text[] NOT NULL, "
                f"tenant_id text NOT NULL, acl text NOT NULL, "
                f"record jsonb NOT NULL, vector vector({self.dims}) NOT NULL); "
                f"CREATE INDEX IF NOT EXISTS {self.table}_hnsw ON {self.table} USING hnsw (vector vector_ip_ops); "
                f"CREATE INDEX IF NOT EXISTS {self.table}_doc ON {self.table} (tenant_id, doc_id);")

    def upsert(self, records):
        with self.conn.cursor() as cur:
            for r in records:
                rec = {k: v for k, v in r.items() if k != "vector"}
                cur.execute(f"INSERT INTO {self.table} (id, doc_id, version, access, tenant_id, acl, record, vector) "  # noqa: S608 - table name validated in __init__ # nosec B608
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s::vector) ON CONFLICT (id) DO UPDATE "
                            "SET doc_id=EXCLUDED.doc_id, version=EXCLUDED.version, access=EXCLUDED.access, "
                            "tenant_id=EXCLUDED.tenant_id, acl=EXCLUDED.acl, "
                            "record=EXCLUDED.record, vector=EXCLUDED.vector",
                            (r["id"], r["doc_id"], str(r["version"]), r["access"], r["tenant_id"], r["acl"],
                             json.dumps(rec), str(r["vector"])))

    def delete_ids(self, ids):
        with self.conn.cursor() as cur:
            cur.execute(f"DELETE FROM {self.table} WHERE id = ANY(%s)", (ids,))  # noqa: S608 - table name validated in __init__ # nosec B608

    def doc_index(self, tenant):
        with self.conn.cursor() as cur:
            return _index(cur.execute(f"SELECT id, doc_id, version, acl FROM {self.table} WHERE tenant_id = %s",  # noqa: S608 - table name validated in __init__ # nosec B608
                                      (tenant,)).fetchall())

    def query(self, vector, k, groups, tenant):
        with self.conn.cursor() as cur:
            rows = cur.execute(f"SELECT record, -(vector <#> %s::vector) AS score FROM {self.table} "  # noqa: S608 - table name validated in __init__ # nosec B608
                               "WHERE tenant_id = ANY(%s) AND access && %s ORDER BY vector <#> %s::vector LIMIT %s",
                               (str(vector), _owners(tenant), [PUBLIC, *(groups or [])], str(vector), k)).fetchall()
        return [(float(s), rec) for rec, s in rows]


class ChromaVectorStore:
    def __init__(self, path: str, collection: str = "finbot_kb"):
        import chromadb  # lazy
        self.col = chromadb.PersistentClient(path=path).get_or_create_collection(
            collection, metadata={"hnsw:space": "cosine"})

    def upsert(self, records):
        # Chroma metadata can't hold lists: access is stored as ",grp1,grp2," for $contains-free exact checks.
        self.col.upsert(ids=[r["id"] for r in records], embeddings=[r["vector"] for r in records],
                        documents=[r["text"] for r in records],
                        metadatas=[{**{k: v for k, v in r.items() if k not in ("vector", "text", "access")},
                                    "version": str(r["version"]), "access": "," + ",".join(r["access"]) + ","}
                                   for r in records])

    def delete_ids(self, ids):
        self.col.delete(ids=ids)

    def doc_index(self, tenant):
        got = self.col.get(where={"tenant_id": tenant}, include=["metadatas"])
        return _index((i, m["doc_id"], m["version"], m.get("acl"))
                      for i, m in zip(got["ids"], got["metadatas"], strict=True))

    def query(self, vector, k, groups, tenant):
        r = self.col.query(query_embeddings=[vector], n_results=max(k * 4, 20),
                           where={"tenant_id": {"$in": _owners(tenant)}},      # the owner, inside the query
                           include=["metadatas", "documents", "distances"])
        out = []
        for m, doc, dist in zip(r["metadatas"][0], r["documents"][0], r["distances"][0], strict=True):
            access = [a for a in m["access"].split(",") if a]
            if visible(m.get("tenant_id", ""), access, tenant, groups):   # access: over-fetch above, then trim
                out.append((1 - dist, {**m, "text": doc, "access": access}))
        return out[:k]
