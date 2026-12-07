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

Which record. A tool may name the field that identifies one of its records (`key`). A keyed
record is found wherever it is in a result, also in a list inside it. What is said about a named
record is then held to that record, the records of another kind it points at (an alert's asset),
and results with no key: a number or value word of another record does not support it, and
another record of the same kind never does. How a statement is tied to a record:

    in a sentence       a number or value word belongs to the records named just before it (or,
                        at the start, just after it); named together ("alr_1 and alr_2 are
                        open") it must be true of each
    in order            "high and low respectively" and "high for alr_1 and low for alr_2" give
                        each value to the record in that place
    named last          "alr_1 is high, and so is alr_2" (as is, like, same as) says it of both
    compared            a record after "unlike", "than", "compared with", "not" is not the
                        subject, unless something is then said of it ("than alr_2, which is low")
    not                 "alr_1 is not low" is wrong only if alr_1 is low
    the next lines      a sentence that names no record is still about the records named last
                        when it refers back (it, they, both, the alert, which), is a bullet under
                        them, or names one of their fields ("Severity: high")
    which field         a word that is a value of two fields is held to the one named beside it
                        ("high severity", "the severity of alr_1 is high")

Without a key, and for a sentence tied to no record in these ways, the evidence is everything
read this turn. This is reading prose by rule: it is strict where the wording is one of the above
and does not understand wording that is not ("the second one", "the other alert").

What the records say now. Evidence is one current copy of each keyed record, not the calls as
they came. A second call of a tool with the same arguments replaces the first. A later read of a
record by the same tool replaces it whole, so a field that call leaves out is no longer evidence;
a later read by another tool replaces the fields it returns. What a record said before is
evidence for nothing: not a value word, a number, an identifier, a date or an amount. How many
rows a list held when it was read stays evidence. The fallback states the same current copies,
each record once.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple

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


class Now(NamedTuple):
    """What the records say now."""
    calls: list[dict]           # the log, each keyed record left only in the call that read it last
    keyed: dict[str, dict]      # one copy of each record a tool identified by its key, as last read
    loose: list[Any]            # every other row found, without the keyed records inside it
    kinds: dict[str, str]       # key -> the field that identified it ("alert_id")
    counts: set[float]          # how long each list was as its tool returned it


class _Ref(str):
    """Where a keyed record stood in a result."""


_GONE = object()


def _ident(row: Any, field: str) -> str:
    value = row.get(field) if field and isinstance(row, dict) else None
    return str(value).casefold() if isinstance(value, str | int) and not isinstance(value, bool) else ""


def _mark(value: Any, field: str, found: list[tuple[str, dict]], counts: set[float]) -> Any:
    """`value` with each keyed record, at any depth, taken out and a _Ref left in its place."""
    if isinstance(value, dict):
        k = _ident(value, field)
        if k:
            found.append((k, value))
            return _Ref(k)
        return {name: _mark(v, field, found, counts) for name, v in value.items()}
    if isinstance(value, list):
        counts.add(float(len(value)))
        return [_mark(v, field, found, counts) for v in value]
    return value


def _fill(value: Any, pick: Any) -> Any:
    """A marked result with each _Ref replaced by what `pick` gives for it, or dropped."""
    if isinstance(value, _Ref):
        return pick(value)
    if isinstance(value, dict):
        return {name: v for name, v in ((n, _fill(x, pick)) for n, x in value.items()) if v is not _GONE}
    if isinstance(value, list):
        return [v for v in (_fill(x, pick) for x in value) if v is not _GONE]
    return value


def current(log: list[dict]) -> Now:
    """What the records say now. A keyed record is found wherever it is in a result: the result
    itself, a row of it, or a row of a list inside it ({"alerts": [...], "total": 2}). Nothing a
    record used to say is evidence; how many rows a list held when it was read still is."""
    log = _latest(log)
    keyed: dict[str, dict] = {}
    kinds: dict[str, str] = {}
    read_by: dict[str, tuple[str, int]] = {}       # key -> (tool that read it last, at which call)
    marked: list[Any] = []
    loose: list[Any] = []
    counts: set[float] = set()
    for i, call in enumerate(log):
        if call["result"].get("status") != "found":
            marked.append(_GONE)
            continue
        found: list[tuple[str, dict]] = []
        shape = _mark(trusted_view(call["result"].get("data")), call.get("key") or "", found, counts)
        for k, row in found:
            same_tool = read_by.get(k, ("", 0))[0] == call["name"]
            keyed[k] = dict(row) if same_tool else {**keyed.get(k, {}), **row}
            read_by[k] = (call["name"], i)
            kinds[k] = call["key"]
        loose += [_fill(row, lambda _: _GONE) for row in (shape if isinstance(shape, list) else [shape])
                  if not isinstance(row, _Ref)]
        marked.append(shape)
    calls = []
    for i, (call, shape) in enumerate(zip(log, marked, strict=True)):
        if shape is _GONE:
            calls.append(call)
            continue
        now = _fill(shape, lambda k, i=i: keyed[k] if read_by[k][1] == i else _GONE)
        calls.append({**call, "result": {**call["result"], "data": None if now is _GONE else now}})
    return Now(calls, keyed, loose, kinds, counts)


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


# A full stop after one of these, before a digit, does not end a sentence ("approx. 3 hosts").
SHORT = re.compile(r"\b(?:approx|ca|est|no|nos|vs|max|min|avg|sev|incl|excl|ref|e\.g|i\.e)\.$", re.I)


def _sentences(text: str, names: Iterable[str] = ()) -> list[str]:
    """The answer in sentences. A new line ends one. A full stop does not when what follows
    starts in lower case and is not a record's name ("sev. high"), or is a number after a
    shortened word: split there, the rest would be a sentence about no record."""
    out: list[str] = []
    for line in text.split("\n"):
        held = ""
        for part in re.split(r"(?<=[.!?])\s+", line):
            first = part.lstrip("(\"'*_ ")
            goes_on = held.endswith(".") and (
                (first[:1].islower() and not any(first.casefold().startswith(n) for n in names))
                or (first[:1].isdigit() and bool(SHORT.search(held))))
            if goes_on:
                held += " " + part
                continue
            out.append(held)
            held = part
        out.append(held)
    return [s for s in out if s.strip()]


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
BACK_ONE = re.compile(r"\b(?:it|its|it's|the (?:former|latter|same)|(?:this|that) one|(?:the|this|that) record)\b"
                      r"|^\W*which\b")
BACK_ALL = re.compile(r"\b(?:they|them|their|theirs|both|these|those|neither|(?:each|all|none|either) of them)\b")
BULLET = re.compile(r"^\s*(?:[-*•–]|\d{1,2}[.)])\s")
# A record named after one of these is what the subject is compared with, not a subject.
CONTRAST = re.compile(r"(?:\bunlike|\bthan|\bversus|\bvs\.?|\b(?:compared|contrast(?:ed)?|opposed) (?:with|to)|"
                      r"\binstead of|\bnot)\s+$")
RELATIVE = re.compile(r"^\W{0,3}(?:which|who|whose|that)\b")
# A record named last, after one of these, shares what was said of the one before it.
SAME = re.compile(r"\b(?:(?:so|as) (?:is|are|was|were|does|do|did|has|have)|as well as|"
                  r"(?:the )?same (?:as|for|goes for|applies to|is true (?:of|for))|(?:just )?like|"
                  r"(?:along|together) with)\s+$")
FOR = re.compile(r"^[\w ]{0,24}?\b(?:for|on|in|of)\s+$")        # "high for alr_1 and low for alr_2"
NOT = re.compile(r"(?:\b(?:not(?! only\b)|never|no longer|neither|nor|none|without)|n't)\s+(?:[\w-]+\s+){0,2}$")
NOT_A_RECORD = r"(?!\s+(?:list|search|queue|page|count|total|feed|log)\b)"


def _word(text: str) -> str:
    return rf"(?<![\w-]){re.escape(text).replace('_', '[ _]')}(?![\w-])"


def _labelled(low: str, at: int, end: int, field: str) -> bool:
    """Whether the value word at low[at:end] is given as this field's: "high severity",
    "severity is high", "severity: high",
    "the severity of alr_1 is high"."""
    name = re.escape(field.casefold()).replace("_", "[ _]")
    before = rf"(?<![\w-]){name}(?:\s+(?:of|for|on)\s+\S+)?\W{{0,3}}(?:(?:is|was|are|were|of|at|remains|stays)\s+)?$"
    return bool(re.match(rf"\s+{name}(?![\w-])", low[end:]) or re.search(before, low[:at]))


def _nouns(kinds: Mapping[str, str]) -> dict[str, str]:
    """What a record is called in prose, from the field that identifies it: alert_id -> alert.
    As {noun: field}."""
    out: dict[str, str] = {}
    for field in sorted(set(kinds.values())):
        noun = re.sub(r"_?(?:id|key|ref|number|no|code)$", "", field.casefold()).replace("_", " ").strip()
        out.update({n: field for n in (noun, noun.split(" ")[-1]) if n})
    return out


def _groups(low: str, now: Now, claims: list[int]) -> list[tuple[int, list[str]]]:
    """The records a sentence is about, as (where the group starts, keys). Records named one
    after another with nothing stated between them are one group: "alr_1 and alr_2 are open".
    Not a subject: a record of another kind that the one being described points at ("alr_1,
    raised for user_a, is ..."), and a record the subject is compared with ("unlike alr_2"),
    unless something is then said of it ("than alr_2, which is low")."""
    keyed, kinds = now.keyed, now.kinds
    named = sorted((m.start(), m.end(), k) for k in keyed for m in re.finditer(rf"(?<!\w){re.escape(k)}(?!\w)", low))
    groups: list[tuple[int, list[str]]] = []
    last = 0                                       # where the latest record of the current group was named
    for start, end, k in named:
        compared = bool(CONTRAST.search(low[:start]))
        if compared and not RELATIVE.match(low[end:]):
            continue
        if groups and k in groups[-1][1]:
            continue
        if groups and not compared and not any(last < c < start for c in claims):
            groups[-1][1].append(k)
        elif groups and not compared and any(
                kinds[g] != kinds[k] and json.dumps(k) in json.dumps(keyed[g]).casefold() for g in groups[-1][1]):
            continue
        else:
            groups.append((start, [k]))
        last = start
    if len(groups) > 1 and not any(c > groups[-1][0] for c in claims) and SAME.search(low[:groups[-1][0]]):
        groups[-2][1].extend(k for k in groups.pop()[1] if k not in groups[-1][1])
    return groups


def _carried(low: str, before: list[str], now: Now) -> tuple[list[str], bool]:
    """For a sentence that names no record: the records it is still about, and whether what it
    says must hold for each of them (or for one). It is about the records named last when it
    refers back, is a bullet under them, or names one of their fields ("Severity: high")."""
    if BACK_ALL.search(low):
        return before, True
    if m := re.search(BACK_ONE, low):
        return (before[-1:] if "latter" in m.group() else before[:1] if "former" in m.group() else before), False
    for noun, field in _nouns(now.kinds).items():  # "the alert": the alerts named last, if any were
        of_kind = [k for k in before if now.kinds[k] == field]
        if of_kind and re.search(rf"\b(?:the|this|that) {re.escape(noun)}\b{NOT_A_RECORD}", low):
            return of_kind, False
    fields = {f for k in before for f in now.keyed[k] if len(f) > 2 and f != now.kinds[k]}
    if BULLET.match(low) or any(re.search(_word(f.casefold()) + "|" + _word(f.casefold() + "s"), low) for f in fields):
        return before, False
    return [], True


def check(answer: str, log: list[dict], asked: str = "", known: Iterable[str] = (),
          vocabulary: Mapping[str, Iterable[str]] | None = None) -> list[str]:
    """Why this answer may not be sent, or []. `log` is the turn's tool calls (see `entry`),
    `asked` the person's message, `known` names the platform itself uses."""
    now = current(log)
    log, keyed, loose, kinds = now.calls, now.keyed, now.loose, now.kinds
    data = [c["result"].get("data") for c in log if c["result"].get("status") == "found"]
    blob = " ".join(json.dumps(d) for d in data)
    notes = " ".join(str(c["result"].get("note", "")) for c in log if c["result"].get("source") == "platform")
    reasons: list[str] = []

    allowed = _ids(blob) | _ids(asked) | _ids(notes) | {k.casefold() for k in known}
    reasons += [f"unsupported_reference:{t}" for t in sorted(_ids(answer) - allowed)]
    reasons += [f"unsupported_link:{u}" for u in sorted(set(URL.findall(answer))) if u.rstrip(".,;:") not in blob]
    reasons += detail_check(answer, log) + date_binding_check(answer, log) + credential_request_check(answer)

    lengths = now.counts.union(*(_lengths(r) for r in keyed.values()))
    words: dict[str, list[str]] = {}
    for field, values in (vocabulary or {}).items():
        for v in values:
            words.setdefault(str(v).casefold(), []).append(field)
    everything = list(keyed.values()) + loose

    def around(k: str) -> list[Any]:
        """What supports a statement about record `k`: it, the records of another kind it
        points at, and results that identify no record. Never another record of its own kind."""
        refs = json.dumps(keyed[k]).casefold()
        return [keyed[k]] + [r for other, r in keyed.items()
                             if kinds[other] != kinds[k] and json.dumps(other) in refs] + loose

    before: list[str] = []                         # the records the last sentence that named any was about
    for sentence in _sentences(answer, keyed):
        low = sentence.casefold()
        numbers = [(at, at + len(n), n, value) for at, n, value in _stated_numbers(sentence)]
        said = [(m.start(), m.end(), word, fields) for word, fields in sorted(words.items())
                for m in re.finditer(_word(word), low)]
        claims = sorted([n[0] for n in numbers] + [w[0] for w in said])
        groups = _groups(low, now, claims)
        each = True                                # a statement must hold for each record it is about
        if groups:
            before = list(dict.fromkeys(k for _, ks in groups for k in ks))
        elif before:
            carried, each = _carried(low, before, now)
            groups = [(0, carried)] if carried else []

        # "alr_1 and alr_2 are high and low respectively": the first value is the first record's.
        paired: dict[int, str] = {}
        if "respectively" in low:
            for i, (start, ks) in enumerate(groups):
                until = groups[i + 1][0] if i + 1 < len(groups) else len(low)
                for kind in (numbers, said):
                    mine = sorted(c[0] for c in kind if start < c[0] < until)
                    if len(ks) > 1 and mine and len(mine) % len(ks) == 0:
                        paired.update({at: ks[j % len(ks)] for j, at in enumerate(mine)})
                    elif len(ks) > 1 and mine:
                        each = False

        def about(at: int, end: int, groups: list[tuple[int, list[str]]] = groups,
                  paired: dict[int, str] = paired, claims: list[int] = claims, low: str = low) -> list[str] | None:
            """The records a statement at `at` is about, or None for a sentence about no record:
            the evidence is then everything read."""
            if not groups:
                return None
            if at in paired:
                return [paired[at]]
            earlier = [ks for start, ks in groups if start < at]
            following = min((c for c in claims if c > at), default=len(low))
            ahead = [ks for start, ks in groups if end <= start < following and FOR.match(low[end:start])
                     and (not earlier or kinds[ks[0]] == kinds[earlier[-1][0]])]
            return ahead[0] if ahead else earlier[-1] if earlier else groups[0][1]

        holds = all if each else any
        for at, end, n, value in numbers:
            if NOT.search(low[:at]):
                continue                           # "not 3": nothing is stated
            keys = about(at, end)
            scopes = [everything] if keys is None else [around(k) for k in keys]
            if not holds(value in _numbers(" ".join(json.dumps(r) for r in scope)) | lengths for scope in scopes):
                reasons.append(f"unsupported_number:{n}")
        for at, end, word, fields in said:
            fields = [f for f in fields if _labelled(low, at, end, f)] or fields
            keys = about(at, end)
            if NOT.search(low[:at]):               # "alr_1 is not low" is wrong only if it is low
                wrong = any(word in _values(keyed[k], f) for k in keys or [] for f in fields)
            else:
                scopes = [everything] if keys is None else [around(k) for k in keys]
                wrong = not holds(any(word in _values(scope, f) for f in fields) for scope in scopes)
            if wrong:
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

    for call in current(log).calls:                   # each record once, as it was last read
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
