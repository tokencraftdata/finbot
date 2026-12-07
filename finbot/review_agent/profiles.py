"""Repository context selectors, not automatic findings or executable policy."""
from __future__ import annotations

from .repository import Repository

PROFILES = ("auto", "generic", "finbot", "iggy")
COMMON = ("AGENTS.md", "CONTRIBUTING.md")
CONVENTIONS = {
    "generic": COMMON + ("pyproject.toml", "Cargo.toml", "package.json"),
    "finbot": COMMON + ("pyproject.toml", "docs/engineering-principles.md"),
    "iggy": COMMON + ("Cargo.toml", "rust-toolchain.toml", "justfile"),
}


def repository_context(repo: Repository, base: str, head: str, paths: list[str], profile: str = "auto") -> dict:
    if profile not in PROFILES:
        raise ValueError("Unknown repository profile")
    files = set(repo.files(base))
    if profile == "auto":
        if {"Cargo.toml", "core/server/Cargo.toml", "core/sdk/Cargo.toml"} <= files:
            profile = "iggy"
        elif {"finbot/orchestrator.py", "pyproject.toml"} <= files:
            profile = "finbot"
        else:
            profile = "generic"
    selected = list(CONVENTIONS[profile])
    focus = []
    if profile == "iggy":
        rules = (
            (("core/binary_protocol/", "core/sdk/", "foreign/"),
             "Trace encoders and independently implemented SDK decoders; inspect compatibility and BDD coverage."),
            (("core/journal/", "core/partitions/", "core/shard/", "core/server/", "core/consensus/"),
             "Trace durability, ownership and recovery boundaries; inspect applicable storage and simulator tests."),
            (("core/connectors/",),
             "Trace plugin ABI, checkpoint ordering, replay and cancellation; inspect production runtime tests."),
        )
        for prefixes, question in rules:
            if any(path.startswith(prefixes) for path in paths):
                focus.append(question)
        if any(path.startswith("core/connectors/") for path in paths):
            selected.extend((".claude/skills/connectors-overview/SKILL.md",
                             ".claude/skills/connector-testing/SKILL.md"))
        test_locations = ["core/integration/tests/", "bdd/", "core/simulator/", "<crate>/tests/",
                          "inline #[cfg(test)] modules"]
    elif profile == "finbot":
        test_locations = ["tests/", "scripts/run_eval.py"]
        focus = ["Check engineering-principle invariants against current callers, adapters and boundary tests."]
    else:
        test_locations = ["tests/", "test/", "<component>/tests/"]
    conventions = {}
    remaining = 40_000
    for path in selected:
        if path not in files:
            continue
        text = repo.read(base, path)
        budget = min(20_000, remaining)
        conventions[path] = {"text": text[:budget], "truncated": len(text) > budget}
        remaining -= min(len(text), budget)
    manifests = []
    # Nearest component manifests expose local dependencies without indexing the entire monorepo.
    for path in paths:
        parts = path.split("/")[:-1]
        while parts:
            candidate = "/".join(parts + ["Cargo.toml"])
            if candidate in repo.files(head):
                if candidate not in manifests:
                    manifests.append(candidate)
                break
            parts.pop()
    return {"profile": profile, "base_conventions": conventions, "review_questions": focus,
            "test_search_locations": test_locations, "component_manifests": manifests[:30],
            "component_manifests_truncated": len(manifests) > 30}
