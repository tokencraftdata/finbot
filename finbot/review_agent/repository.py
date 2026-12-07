"""Read committed Git objects, never import or execute the reviewed repository."""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path, PurePosixPath


class Repository:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        origin = self.git("config", "--get", "remote.origin.url", check=False).strip()
        self.identity = hashlib.sha256((origin or str(self.root)).encode()).hexdigest()
        self._files: dict[str, list[str]] = {}
        self._contents: dict[tuple[str, str], str] = {}

    def git(self, *args: str, check: bool = True) -> str:
        # Arguments are separate, never shell-expanded. Callers use resolved SHAs for refs.
        result = subprocess.run(  # noqa: S603
            ["git", "--no-pager", "--no-replace-objects", "-C", str(self.root), *args],  # noqa: S607
            capture_output=True, text=True, timeout=30, check=False,
        )
        if check and result.returncode:
            raise ValueError("Git operation failed: " + result.stderr[:500])
        return result.stdout

    def resolve(self, ref: str) -> str:
        return self.git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").strip()

    def ancestor(self, older: str, newer: str) -> bool:
        older, newer = self.resolve(older), self.resolve(newer)
        return self.git("merge-base", older, newer, check=False).strip() == older

    @staticmethod
    def allowed(path: str) -> bool:
        p = PurePosixPath(path)
        explicit_context = {
            ".claude/skills/connectors-overview/SKILL.md",
            ".claude/skills/connector-testing/SKILL.md",
        }
        return (not p.is_absolute() and ".." not in p.parts and
                (path in explicit_context or not any(part.startswith(".") for part in p.parts)) and
                not any(word in p.name.lower() for word in ("secret", "credential", "private_key")) and
                (p.name in {"justfile", "Makefile"} or
                 p.suffix in {".py", ".md", ".toml", ".yaml", ".yml", ".txt", ".rs", ".json",
                              ".go", ".java", ".cs", ".cpp", ".cc", ".c", ".h", ".hpp", ".ts", ".tsx",
                              ".js", ".php", ".feature"}))

    def files(self, sha: str) -> list[str]:
        if sha not in self._files:
            if len(self._files) >= 8:
                self._files.clear()
            self._files[sha] = [p for p in self.git("ls-tree", "-r", "--name-only", "-z", sha).split("\0")
                               if p and self.allowed(p)]
        return self._files[sha]

    def read(self, sha: str, path: str) -> str:
        key = (sha, path)
        if key in self._contents:
            return self._contents[key]
        if path not in self.files(sha):
            raise ValueError("Path is not an allowed tracked text file")
        entry = self.git("ls-tree", sha, "--", path)
        if not entry.startswith(("100644 ", "100755 ")):
            raise ValueError("Only regular Git blobs may be read")
        spec = f"{sha}:{path}"
        if int(self.git("cat-file", "-s", spec)) > 200_000:
            raise ValueError("File exceeds 200 KB review limit")
        content = self.git("show", spec)
        if len(self._contents) >= 256:
            self._contents.clear()
        self._contents[key] = content
        return content

    def changes(self, base: str, head: str) -> tuple[list[str], str]:
        names = [p for p in self.git("diff", "--name-only", "-z", base, head, "--").split("\0") if p]
        allowed = [p for p in names if self.allowed(p)]
        diff = self.git("diff", "--no-ext-diff", "--no-textconv", "--unified=3", base, head, "--", *allowed) \
            if allowed else ""
        if len(diff) > 100_000:
            raise ValueError("Diff exceeds 100 KB; split the review into smaller commits")
        return names, diff
