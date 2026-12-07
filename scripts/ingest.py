"""Ingest any source into any vector store (re-runs are incremental by document version and
by who may read the document).

Every run ingests for one owner, and says who may read what it ingests:

  --tenant   the tenant that owns these documents, or "*" for pages shared with every tenant
  --groups   who may read documents that carry no access list of their own: group names,
             or "*" for everyone the owner allows. A document with neither is not indexed.

  # the bundled help pages (they state their own owner and access) -> local JSON vectors (demo)
  python scripts/ingest.py --tenant '*' --source local:data/kb_pages.json --store local:kb_vectors.json \
      --embed hashing

  # one tenant's S3 prefix -> OpenSearch Serverless, Titan v2 embeddings, Claude context per chunk
  python scripts/ingest.py --tenant m_100 --groups support \
      --source s3:my-bucket/m_100/policies/ --store opensearch:https://abc.us-east-1.aoss.amazonaws.com/finbot-kb \
      --embed bedrock:amazon.titan-embed-text-v2:0@1024 --contextualize bedrock:anthropic.claude-haiku-5-5

  # SharePoint / web
  --source sharepoint:<site_id>/<drive_id>   --source web:https://docs.example.com/

  # Managed: Bedrock Knowledge Base does chunk + embed + write itself. Use this for wiki
  # tools (its managed connectors handle auth, crawling and incremental sync)
  python scripts/ingest.py --bedrock-kb KBID --data-source DSID
"""
import argparse
import json
import os
import sys
from dataclasses import asdict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from finbot.config import Settings  # noqa: E402
from finbot.ingestion import (  # noqa: E402
    BedrockKnowledgeBase,
    ClaudeContextualizer,
    HeadingChunker,
    IngestionPipeline,
    embedder_from,
    source_from,
    store_from,
)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--source", action="append", default=[], help="repeatable source spec")
    p.add_argument("--store", default="local:kb_vectors.json")
    p.add_argument("--embed", default="bedrock:amazon.titan-embed-text-v2:0@1024")
    p.add_argument("--tenant", default="", help='owner of the documents: a tenant id, or "*" for shared pages')
    p.add_argument("--groups", default="", help='who may read documents without their own access list: '
                                                'group names, or "*"; none: such documents are refused')
    p.add_argument("--contextualize", default="", help="provider:model for Claude chunk context, e.g. "
                                                       "bedrock:anthropic.claude-haiku-5-5")
    p.add_argument("--full-sync", action="store_true", help="delete docs that vanished from the source")
    p.add_argument("--holds", choices=["none", "store"], default="none",
                   help="store: withhold a page from search, through the session store, until its old "
                        "access is confirmed removed; none: a failed removal is only reported")
    p.add_argument("--confirm-wait", type=float, default=0, metavar="SECONDS",
                   help="after removing a page's old access, wait up to this long for searches to stop "
                        "finding it (an index that refreshes about once a minute needs 90)")
    p.add_argument("--bedrock-kb", default="")
    p.add_argument("--data-source", default="")
    a = p.parse_args()
    s = Settings()

    if a.bedrock_kb:
        print(json.dumps(BedrockKnowledgeBase(a.bedrock_kb, s.aws_region).sync(a.data_source), indent=2, default=str))
        return

    if not a.tenant:
        p.error('--tenant is required: a tenant id, or "*" for pages shared with every tenant')
    embedder = embedder_from(a.embed, region=s.aws_region)
    store = store_from(a.store, region=s.aws_region, dims=getattr(embedder, "dims", 1024))
    chunker = HeadingChunker()
    if a.contextualize:
        from finbot.llm import make_client
        provider, _, model = a.contextualize.partition(":")
        chunker = ClaudeContextualizer(chunker, make_client(provider, model, s.aws_region, effort="low"))
    groups = [g for g in a.groups.split(",") if g]
    holds = None
    if a.holds == "store":
        from finbot.container import Container
        from finbot.ingestion import Holds
        holds = Holds(Container(s).store)
    still_readable, withheld, failed = [], [], []
    for spec in a.source or [f"local:{os.path.join(s.data_dir, 'kb_pages.json')}"]:
        rep = IngestionPipeline(source_from(spec, access=groups, region=s.aws_region), chunker, embedder,
                                store, tenant_id=a.tenant, holds=holds,
                                confirm_s=a.confirm_wait).run(full_sync=a.full_sync)
        print(spec, json.dumps(asdict(rep), indent=2))
        still_readable += rep.still_readable
        withheld += rep.withheld
        failed += [doc for doc, _why in rep.failed]
    if withheld:
        # Safe, and not fine: nobody can find these pages until a run confirms the removal.
        print(f"withheld from search until confirmed: {', '.join(sorted(set(withheld)))}", file=sys.stderr)
    if still_readable:
        # Access that was taken away is still in force for these pages: the job must not look fine.
        sys.exit(f"access could not be removed from: {', '.join(sorted(set(still_readable)))}")
    if failed:
        sys.exit(f"not ingested: {', '.join(sorted(set(failed)))}")


if __name__ == "__main__":
    main()
