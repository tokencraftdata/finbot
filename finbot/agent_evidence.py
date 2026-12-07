"""The answer check for agents built on the kit: what an answer states must be in what the tools
returned this turn.

This is the support bot's rule (finbot/guardrails.py) for any agent. The model words the answer;
this module decides whether it may be sent. A turn's evidence is the data its tools returned with
status "found", without the fields a third party writes: the ones a tool lists as `untrusted`
and the payment ones in finbot/provenance.py. Checked against it:

    identifiers   anything that looks like an id, a key or a scope (letters with digits or "_")
                  must be in the evidence, in the person's own message, or a name the platform
                  itself gave (a ticket reference, a tool or agent name)
    numbers       a number, in digits or written out above twelve, must be a number in the
                  evidence or the length of a list in it. Not checked: the answer's own list
                  numbering ("1.", "3 steps") and written-out numbers up to twelve
    details       money, currency, percentages, dates, times and promised timelines, and a date
                  introduced as one kind of date must be that field (the support bot's own
                  detail_check and date_binding_check)
    values        a spec may name fields with a fixed set of values (severity: low, high, ...). A
                  value word in the answer must be the value of that field in some record
    links         a URL must be in the evidence
    secrets       the answer never asks for a password, code or card number

What another agent said is not evidence. When an agent asks a linked agent, the linked agent's
prose is left out and the records it read are carried over, so a sentence repeated from it is
checked against records like any other.

Not checked: plain prose with none of the above. A sentence can still say something untrue about
a record in words alone. The support bot has checks for that which know about payments; an agent
gets them only for the fields its spec lists under `vocabulary`.

Which record. A tool may name the field that identifies one of its records (`key`). What is said
about a named record is then held to that record, the records it points at, and results with no
key: a number or value word of another record does not support it. This holds inside a sentence
too. A number or value word belongs to the records named just before it (or, at the start of a
sentence, just after it), and where several are named together ("alr_1 and alr_2 are open") it
must be true of each. A sentence that names no record but refers back ("It is high", "They are
both open") is held to the records it refers back to. Without a key, and for a sentence that
neither names a record nor refers back, the evidence is everything read this turn.

What the records say now. Evidence is one current copy of each keyed record, not the calls as
they came. A second call of a tool with the same arguments replaces the first. A later read of a
record by the same tool replaces it whole; a later read by another tool replaces the fields it
returns. What a record said before is evidence for nothing: not a value word, a number, an
identifier, a date or an amount. The fallback states the same current copies, each record once.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from typing import Any

from .guardrails import credential_request_check, date_binding_check, detail_check
from .provenance import REMOVED, trusted_view

TOKEN = re.compile(r"[A-Za-z0-9][\w.:@/+-]*")
NUMBER = re.compile(r"(?<![\w.:@/+-])\d[\d,]*(?:\.\d+)?(?![\w:@/+-]|\.\d)")
URL = re.compile(r"https?://[^\s)>\]\"']+")
SMALL = 12                      # a written-out number up to here is not checked ("one incident")
MAX_STATED = 1200               # characters of records the fallback will state


def _without(value: Any, fields: frozenset[str]) -> Any:
    if isinstance(value, dict):
        return {k: (REMOVED if k in fields else _without(v, fields)) for k, v in value.items()}
    return [_without(v, fields) for v in value] if isinstance(value, list) else value


def entry(name: str, args: Any, result: dict, carried: Iterable[dict] | None = None, link: bool = False,
          untrusted: frozenset[str] = frozenset(), key: str = "") -> list[dict]:
    """A tool call as evidence. For a question to another agent: its records, not its words.
    `untrusted` names the fields of this tool's result that a third party writes; `key` the field
    that identifies one record."""
    if link:
        result = {**result, "data": None}
    elif untrusted:
        result = {**result, "data": _without(result.get("data"), untrusted)}
    return [{"name": name, "input": args if isinstance(args, dict) else {}, "result": result, "key": key},
            *(carried or [])]


def _latest(log: list[dict]) -> list[dict]:
    """A later call of the same tool with the same arguments replaces the earlier one: what was
    read first is no longer what the record says."""
    last = {(c["name"], json.dumps(c.get("input"), sort_keys=True, default=str)): i for i, c in enumerate(log)}
    keep = set(last.values())
    return [c for i, c in enumerate(log) if i in keep]


def current(log: list[dict]) -> tuple[list[dict], dict[str, dict], list[Any]]:
    """What the records say now: (calls, keyed, loose).

    `keyed` is one copy of each record a tool identified by its key, as last read. `loose` is
    every other row found. `calls` is the log with each keyed record left only in the call
    that read it last, in its current form, so that nothing a record used to say is evidence."""
    log = _latest(log)
    keyed: dict[str, dict] = {}
    read_by: dict[str, tuple[str, int]] = {}       # key -> (tool that read it last, at which call)
    shapes: list[tuple[bool, list[tuple[str, Any]]] | None] = []
    loose: list[Any] = []
    for i, call in enumerate(log):
        if call["result"].get("status") != "found":
            shapes.append(None)
            continue
        data = trusted_view(call["result"].get("data"))
        rows: list[tuple[str, Any]] = []
        for row in data if isinstance(data, list) else [data]:
            ident = row.get(call.get("key") or "") if isinstance(row, dict) else None
            if isinstance(ident, str | int) and not isinstance(ident, bool) and str(ident):
                k = str(ident).casefold()
                same_tool = read_by.get(k, ("", 0))[0] == call["name"]
                keyed[k] = dict(row) if same_tool else {**keyed.get(k, {}), **row}
                read_by[k] = (call["name"], i)
                rows.append(("key", k))
            else:
                rows.append(("row", row))
                loose.append(row)
        shapes.append((isinstance(data, list), rows))
    calls = []
    for i, (call, shape) in enumerate(zip(log, shapes, strict=True)):
        if shape is None:
            calls.append(call)
            continue
        many, rows = shape
        now = [keyed[v] if kind == "key" else v for kind, v in rows if kind == "row" or read_by[v][1] == i]
        calls.append({**call, "result": {**call["result"], "data": now if many else (now[0] if now else None)}})
    return calls, keyed, loose


def _ids(text: str) -> set[str]:
    out = set()
    for t in TOKEN.findall(text):
        t = t.rstrip(".:,;+-/")
        if re.search(r"[\d_]", t) and re.search(r"[A-Za-z]", t):
            out.add(t.casefold())
    return out


def _numbers(text: str) -> set[float]:
    out = set()
    for n in NUMBER.findall(text):
        try:
            out.add(float(n.replace(",", "")))
        except ValueError:
            pass
    return out


def _lengths(value: Any) -> set[float]:
    if isinstance(value, dict):
        return set().union(*(_lengths(v) for v in value.values())) if value else set()
    if isinstance(value, list):
        return {float(len(value))}.union(*(_lengths(v) for v in value))
    return set()


def _values(value: Any, field: str) -> set[str]:
    """Every value of `field`, at any depth."""
    if isinstance(value, dict):
        own = {str(v).casefold() for k, v in value.items() if k == field and isinstance(v, str | int | float)}
        return own.union(*(_values(v, field) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_values(v, field) for v in value)) if value else set()
    return set()


WORDS = {w: n for n, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen".split())} | {w: 10 * n for n, w in enumerate(
        "twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
SCALES = {"hundred": 100, "thousand": 1000, "million": 1_000_000, "billion": 1_000_000_000}
_WORD = "|".join([*WORDS, *SCALES])
SPELLED = re.compile(rf"\b(?:{_WORD})(?:[\s-]+(?:and[\s-]+)?(?:{_WORD}))*\b", re.I)
# A small number that counts the answer's own points, not something in a record.
LISTING = re.compile(r"(?:^|\n)\s*$|(?:\b(?:step|option|point|item|number|no\.?)\s*)$", re.I)
LISTED = re.compile(r"^(?:[.)]\s|\s+(?:\w+\s+)?(?:things?|steps?|items?|points?|options?|checks?|reasons?|ways?|"
                    r"questions?|actions?)\b)", re.I)


def _spelled(phrase: str) -> float:
    total = part = 0
    for w in re.split(r"[\s-]+", phrase.casefold()):
        if w in WORDS:
            part += WORDS[w]
        elif w == "hundred":
            part = max(part, 1) * 100
        elif w in SCALES:
            total, part = total + max(part, 1) * SCALES[w], 0
    return float(total + part)


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()]


def _stated_numbers(sentence: str) -> list[tuple[int, str, float]]:
    """Numbers a sentence states as facts, with where each starts: digits (other than the
    answer's own list numbering) and written-out numbers above SMALL."""
    out: list[tuple[int, str, float]] = []
    for m in NUMBER.finditer(sentence):
        n = m.group()
        try:
            value = float(n.replace(",", ""))
        except ValueError:
            continue
        plain = "." not in n and "," not in n
        if plain and value <= SMALL and (LISTING.search(sentence[:m.start()]) or LISTED.match(sentence[m.end():])):
            continue
        out.append((m.start(), n, value))
    out += [(m.start(), m.group(), _spelled(m.group())) for m in SPELLED.finditer(sentence)
            if _spelled(m.group()) > SMALL]
    return out


# A sentence that names no record and points back at one, or at several.
BACK_ONE = re.compile(r"\b(?:it|its|it's|the (?:former|latter|same)|(?:this|that) one)\b", re.I)
BACK_ALL = re.compile(r"\b(?:they|them|their|theirs|both|these|those|each of them|all of them)\b", re.I)


def _groups(low: str, keyed: Mapping[str, dict], claims: list[int]) -> list[tuple[int, list[str]]]:
    """The records a sentence is about, as (where the group starts, keys). Records named one
    after another with nothing stated between them are one group: "alr_1 and alr_2 are open".
    A record that the one being described points at ("alr_1, raised for user_a, is ...") is a
    detail of it and does not change the subject."""
    named = sorted((m.start(), k) for k in keyed for m in re.finditer(rf"(?<!\w){re.escape(k)}(?!\w)", low))
    groups: list[tuple[int, list[str]]] = []
    last = 0                                       # where the latest record of the current group was named
    for start, k in named:
        if groups and k in groups[-1][1]:
            continue
        if groups and not any(last < c < start for c in claims):
            groups[-1][1].append(k)
        elif groups and any(json.dumps(k) in json.dumps(keyed[g]).casefold() for g in groups[-1][1]):
            continue
        else:
            groups.append((start, [k]))
        last = start
    return groups


def check(answer: str, log: list[dict], asked: str = "", known: Iterable[str] = (),
          vocabulary: Mapping[str, Iterable[str]] | None = None) -> list[str]:
    """Why this answer may not be sent, or []. `log` is the turn's tool calls (see `entry`),
    `asked` the person's message, `known` names the platform itself uses."""
    log, keyed, loose = current(log)
    data = [c["result"].get("data") for c in log if c["result"].get("status") == "found"]
    blob = " ".join(json.dumps(d) for d in data)
    notes = " ".join(str(c["result"].get("note", "")) for c in log if c["result"].get("source") == "platform")
    reasons: list[str] = []

    allowed = _ids(blob) | _ids(asked) | _ids(notes) | {k.casefold() for k in known}
    reasons += [f"unsupported_reference:{t}" for t in sorted(_ids(answer) - allowed)]
    reasons += [f"unsupported_link:{u}" for u in sorted(set(URL.findall(answer))) if u.rstrip(".,;:") not in blob]
    reasons += detail_check(answer, log) + date_binding_check(answer, log) + credential_request_check(answer)

    lengths = _lengths(data)
    words: dict[str, list[str]] = {}
    for field, values in (vocabulary or {}).items():
        for v in values:
            words.setdefault(str(v).casefold(), []).append(field)
    everything = list(keyed.values()) + loose

    def around(k: str) -> list[Any]:
        """What supports a statement about record `k`: it, the records it points at, and
        results that identify no record."""
        refs = json.dumps(keyed[k]).casefold()
        return [keyed[k]] + [r for other, r in keyed.items() if other != k and json.dumps(other) in refs] + loose

    before: list[str] = []                         # the records the last sentence that named any was about
    for sentence in _sentences(answer):
        low = sentence.casefold()
        numbers = _stated_numbers(sentence)
        said = [(m.start(), word, fields) for word, fields in sorted(words.items())
                for m in re.finditer(rf"(?<![\w-]){re.escape(word).replace('_', '[ _]')}(?![\w-])", low)]
        groups = _groups(low, keyed, sorted([n[0] for n in numbers] + [w[0] for w in said]))
        if not groups and before:
            if BACK_ALL.search(sentence):
                groups = [(0, before)]
            elif BACK_ONE.search(sentence):
                groups = [(0, before[-1:])]
        elif groups:
            before = list(dict.fromkeys(k for _, ks in groups for k in ks))

        def about(at: int, groups: list[tuple[int, list[str]]] = groups) -> list[list[Any]]:
            """The evidence a statement at `at` must be in: one list per record it is about,
            and it must be in every one. With no record in the sentence, everything read."""
            if not groups:
                return [everything]
            earlier = [ks for start, ks in groups if start < at]
            return [around(k) for k in (earlier[-1] if earlier else groups[0][1])]

        for at, n, value in numbers:
            if not all(value in _numbers(" ".join(json.dumps(r) for r in scope)) | lengths for scope in about(at)):
                reasons.append(f"unsupported_number:{n}")
        for at, word, fields in said:
            if not all(any(word in _values(scope, f) for f in fields) for scope in about(at)):
                reasons.append(f"unsupported_value:{'/'.join(sorted(fields))}={word}")
    return list(dict.fromkeys(reasons))


def state_records(log: list[dict]) -> str:
    """The records this turn read, stated by code: what is sent when an answer fails the check
    twice. Third-party text fields are left out, and a record read more than once is stated
    once, as it stands now. '' when no record was found."""
    lines: list[str] = []

    def flat(value: Any, prefix: str = "") -> list[str]:
        if isinstance(value, dict):
            return [x for k, v in value.items() for x in flat(v, f"{prefix}{k}.")]
        if isinstance(value, list):
            return [", ".join(str(v) for v in value)] if all(not isinstance(v, dict | list) for v in value) \
                else [x for i, v in enumerate(value, 1) for x in flat(v, f"{prefix}{i}.")]
        return [f"{prefix.rstrip('.')}: {value}"] if value is not None else []

    for call in current(log)[0]:                   # each record once, as it was last read
        res = call["result"]
        if res.get("status") != "found" or res.get("data") is None:
            continue
        data = res["data"]
        rows = data if isinstance(data, list) else [data]
        for row in rows:
            parts = flat(row) if isinstance(row, dict | list) else [str(row)]
            if parts:
                lines.append(f"- {res.get('source') or call['name']}: " + "; ".join(parts))
    text = "\n".join(lines)
    return text if len(text) <= MAX_STATED else text[:MAX_STATED].rsplit("\n", 1)[0] + "\n- (more records were read)"
