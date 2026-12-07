"""SQLite lessons: human acceptance, provenance, temporal filtering and retirement."""
from __future__ import annotations

import fnmatch
import hashlib
import json
import sqlite3
from pathlib import Path

from .repository import Repository


def validate_lesson(value: dict) -> dict:
    for key in ("rule", "condition", "exceptions", "review_action", "source", "comment"):
        if not isinstance(value.get(key), str) or not value[key].strip() or len(value[key]) > 4000:
            raise ValueError(f"Lesson needs a nonempty {key} (at most 4000 characters)")
    scopes = value.get("paths")
    if (not isinstance(scopes, list) or not 1 <= len(scopes) <= 20 or
            any(not isinstance(p, str) or not p or p.startswith("/") or ".." in p.split("/") for p in scopes)):
        raise ValueError("Lesson needs 1-20 repository-relative path patterns")
    return {key: value[key] for key in
            ("rule", "condition", "exceptions", "review_action", "source", "comment", "paths")}


class Memory:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE IF NOT EXISTS lessons (
            id TEXT PRIMARY KEY, repository TEXT NOT NULL, body TEXT NOT NULL,
            available_at TEXT NOT NULL, reviewer TEXT NOT NULL, retired_at TEXT)""")

    def close(self):
        self.db.close()

    def accept(self, repo: Repository, value: dict, available_at: str, reviewer: str) -> str:
        value = validate_lesson(value)
        if not reviewer.strip():
            raise ValueError("A human reviewer identity is required")
        commit = repo.resolve(available_at)
        body = json.dumps(value, sort_keys=True)
        key = hashlib.sha256((repo.identity + commit + body).encode()).hexdigest()[:20]
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO lessons VALUES (?, ?, ?, ?, ?, NULL)",
                            (key, repo.identity, body, commit, reviewer))
        return key

    def retire(self, repo: Repository, key: str, at: str):
        at = repo.resolve(at)
        row = self.db.execute("SELECT * FROM lessons WHERE id=? AND repository=?", (key, repo.identity)).fetchone()
        if row is None or not repo.ancestor(row["available_at"], at):
            raise ValueError("Unknown lesson or retirement before availability")
        if row["retired_at"]:
            raise ValueError("Lesson already retired; history is immutable")
        with self.db:
            self.db.execute("UPDATE lessons SET retired_at=? WHERE id=?", (at, key))

    def retrieve(self, repo: Repository, base: str, paths: list[str], limit: int = 8) -> list[dict]:
        found = []
        for row in self.db.execute("SELECT * FROM lessons WHERE repository=? ORDER BY id", (repo.identity,)):
            if not repo.ancestor(row["available_at"], base):
                continue
            if row["retired_at"] and repo.ancestor(row["retired_at"], base):
                continue
            body = json.loads(row["body"])
            matches = sum(any(fnmatch.fnmatchcase(p, pattern) for pattern in body["paths"]) for p in paths)
            if matches:
                found.append((matches, {**body, "id": row["id"], "available_at": row["available_at"],
                                        "reviewer": row["reviewer"]}))
        return [body for _, body in sorted(found, key=lambda item: (-item[0], item[1]["id"]))[:limit]]
