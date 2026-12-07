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
                        ("high severity", "high-severity", "the severity of alr_1 is high")
    before the record   "one high alert (alr_1)", "High: alr_1", "the high alert is alr_1"
    whose value         a field the record has is read from it alone: "alr_1 is critical" is its
                        own severity, not its asset's criticality, unless the word is said of
                        the other kind ("on a critical asset")
    not a value         a value word in ordinary use ("a high chance", "open a ticket") or said
                        of what may happen ("if it becomes high")

Without a key, and for a sentence tied to no record in these ways, the evidence is everything
read this turn. This is reading prose by rule: it is strict where the wording is one of the above
and does not understand wording that is not ("the second one", "the other alert", "high versus low").
An answer longer than MAX_ANSWER characters is not read and not sent.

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

TOKEN = re.compile(r"[^\W_][\w.:@/+-]*")
NUMBER = re.compile(r"(?<![\w.:@/+-])\d[\d,]*(?:\.\d+)?(?![\w:@/+-]|\.\d)")
URL = re.compile(r"(?:https?://|www\.)[^\s)>\]\"']+", re.I)
SMALL = 12                      # a written-out number up to here is not checked ("one incident")
MAX_STATED = 1200               # characters of records the fallback will state
MAX_ANSWER = 8000               # a longer answer is not read: checking it would take seconds


def _without(value: Any, fields: frozenset[str]) -> Any:
    if isinstance(value, dict):
        return {k: (REMOVED if k in fields else _without(v, fields)) for k, v in value.items()}
    return [_without(v, fields) for v in value] if isinstance(value, list) else value


def entry(name: str, args: Any, result: dict, carried: Iterable[dict] | None = None, link: bool = False,
          untrusted: frozenset[str] = frozenset(), key: str = "") -> list[dict]:
    """A tool call as evidence. For a question to another agent: its records, not its words.
    `untrusted` names the fields of this tool's result that a third party writes; `key` the field
    that identifies one record."""
    # plain JSON only, whatever the tool returned: a date or a decimal as its text
    result = {**result, "data": json.loads(json.dumps(result.get("data"), default=str))}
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
    """Where a keyed record stood in a result. `shown` is its identifier as the tool wrote it."""
    shown: Any = None


_GONE = object()


def _dump(value: Any) -> str:
    """As JSON text, whatever a tool returned: a date or a decimal as its text."""
    return json.dumps(value, default=str, ensure_ascii=False)


def _ident(row: Any, field: str) -> str:
    value = row.get(field) if field and isinstance(row, dict) else None
    return str(value).casefold() if isinstance(value, str | int) and not isinstance(value, bool) else ""


def _mark(value: Any, field: str, found: list[tuple[str, dict]], counts: set[float], inside: bool = False) -> Any:
    """`value` with each keyed record, at any depth, taken out and a _Ref left in its place. A
    keyed record inside another is a record of its own: the outer one keeps only its identifier,
    so it points at it and does not hold its values."""
    if isinstance(value, dict):
        k = _ident(value, field)
        if not k:
            return {name: _mark(v, field, found, counts, inside) for name, v in value.items()}
        body = {name: _mark(v, field, found, counts, True) for name, v in value.items()}
        found.append((k, _fill(body, lambda ref: ref.shown)))
        ref = _Ref(k)
        ref.shown = value[field]
        return ref
    if isinstance(value, list):
        if not inside:                             # a list inside a record is counted from its current copy
            counts.add(float(len(value)))
        return [_mark(v, field, found, counts, inside) for v in value]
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


def _joined(old: Any, new: Any) -> Any:
    """Two rows of one record in the same result (a join): what differs is kept from both."""
    if isinstance(old, dict) and isinstance(new, dict):
        return {**old, **{name: _joined(old[name], v) if name in old else v for name, v in new.items()}}
    if old == new:
        return new
    return [*(old if isinstance(old, list) else [old]), *([v for v in (new if isinstance(new, list) else [new])
                                                         if v not in (old if isinstance(old, list) else [old])])]


def current(log: list[dict]) -> Now:
    """What the records say now. A keyed record is found wherever it is in a result: the result
    itself, a row of it, a row of a list inside it ({"alerts": [...], "total": 2}), or inside
    another record. Nothing a record used to say is evidence; how many rows a list held when it
    was read still is."""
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
            tool, at = read_by.get(k, ("", -1))
            if at == i:                            # the same record twice in this result
                keyed[k] = _joined(keyed[k], row)
            else:
                keyed[k] = dict(row) if tool == call["name"] else {**keyed.get(k, {}), **row}
            read_by[k] = (call["name"], i)
            kinds[k] = call["key"]
        loose += [_fill(row, lambda _: _GONE) for row in (shape if isinstance(shape, list) else [shape])
                  if not isinstance(row, _Ref) and row is not None]
        marked.append(shape)
    calls = []
    for i, (call, shape) in enumerate(zip(log, marked, strict=True)):
        if shape is _GONE:
            calls.append(call)
            continue
        now = _fill(shape, lambda k, i=i: keyed[k] if read_by[k][1] == i else _GONE)
        calls.append({**call, "result": {**call["result"], "data": None if now is _GONE else now}})
    return Now(calls, keyed, loose, kinds, counts)


# Letters with digits that name no record: units, ordinals and names everyone uses.
COMMON = re.compile(r"\d+(?:st|nd|rd|th|h|hr|hrs|m|min|mins|s|sec|ms|d|w|x|k|kb|mb|gb|tb|pts?|fa)|[a-z]+\d*x?|"
                    r"sha\d+|md5|ipv[46]|oauth2|http[23]|tls1\.[0-3]|utf-?8|base64|p\d{2,3}|[a-z]\d|\d[a-z]")
PLAIN = frozenset({"2fa", "mfa", "s3", "ec2", "h1", "h2", "q1", "q2", "q3", "q4", "p0", "p1", "p2", "p3", "p4",
                   "sev1", "sev2", "sev3", "sev4", "i18n", "k8s", "e2e", "b2b", "b2c", "3ds", "24x7", "24/7"})


def _ids(text: str, parts: bool = False) -> set[str]:
    """Tokens that look like identifiers. `parts`: also each piece of one joined by / : or @, so
    that evidence "svc_backup@corp.local" supports "svc_backup"."""
    out = set()
    for t in TOKEN.findall(text):
        t = t.rstrip(".:,;+-/")
        for piece in ([t, *re.split(r"[/:@]", t)] if parts else [t]):
            piece = piece.strip(".+-")
            if re.search(r"[\d_]", piece) and re.search(r"[^\W\d_]", piece):
                out.add(piece.casefold())
    return out


def _unsupported_ids(answer: str, allowed: set[str]) -> list[str]:
    out = []
    for t in sorted(_ids(answer) - allowed):
        pieces = [p.strip(".+-") for p in re.split(r"[/:@]", t)]
        named = [p for p in pieces if re.search(r"[\d_]", p) and re.search(r"[^\W\d_]", p)]
        if all(p in allowed or p in PLAIN or ("_" not in p and COMMON.fullmatch(p)) for p in named):
            continue                               # "alr_1/alr_2", "risk_score:80", "24h", "SHA256"
        out.append(t)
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


def _plain(value: Any) -> str:
    return str(value).casefold().replace("_", " ")


def _values(value: Any, field: str) -> set[str]:
    """Every value of `field`, at any depth; each item of a list of values is one."""
    if isinstance(value, dict):
        own: set[str] = set()
        for k, v in value.items():
            if k == field:
                own |= {_plain(x) for x in (v if isinstance(v, list) else [v]) if isinstance(x, str | int | float)}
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
# A small number that counts the answer's own points, not something in a record: "1." at the
# start of a line, "step 3", "3 steps".
NUMBERED = re.compile(r"\b(?:step|option|point|item|number|no\.?)\s*$", re.I)
OWN_POINTS = re.compile(r"^\s+(?:\w+\s+)?(?:things?|steps?|points?|options?|reasons?|ways?|questions?)\b", re.I)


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
TITLE = re.compile(r"\b(?:dr|mr|mrs|ms|prof|inc|ltd|st|vs)\.$", re.I)      # nor after one of these at all


def _sentences(text: str, names: Iterable[str] = ()) -> list[str]:
    """The answer in sentences. A new line ends one. A full stop does not when what follows
    starts in lower case and is not a record's name ("sev. high"), is a number after a
    shortened word, or follows a title ("Dr. Lee"): split there, the rest would be a sentence
    about no record."""
    out: list[str] = []
    for line in text.split("\n"):
        held = ""
        for part in re.split(r"(?<=[.!?])\s+", line):
            first = part.lstrip("(\"'*_ ")
            goes_on = held.endswith(".") and (
                (first[:1].islower() and not any(first.casefold().startswith(n) for n in names))
                or (first[:1].isdigit() and bool(SHORT.search(held[-8:])))
                or bool(TITLE.search(held[-8:])))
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
    lead = len(sentence) - len(sentence.lstrip(" \t*_>#-"))
    for m in NUMBER.finditer(sentence):
        n = m.group()
        try:
            value = float(n.replace(",", ""))
        except ValueError:
            continue
        if "." not in n and "," not in n and value <= SMALL:
            after = sentence[m.end():m.end() + 40]
            if (m.start() <= lead and re.match(r"[.)](?:\s|$)", after)) or OWN_POINTS.match(after) \
                    or NUMBERED.search(sentence[max(0, m.start() - 10):m.start()]):
                continue
        out.append((m.start(), n, value))
    out += [(m.start(), m.group(), _spelled(m.group())) for m in SPELLED.finditer(sentence)
            if _spelled(m.group()) > SMALL]
    return out


# A sentence that names no record and points back at one, or at several.
BACK_ONE = re.compile(r"\b(?:it|its|it's|the (?:former|latter|same)|(?:this|that) one|(?:the|this|that) record)\b"
                      r"|^\W*which\b")
BACK_ALL = re.compile(r"\b(?:they|them|their|theirs|both|these|those|neither|(?:each|all|none|either) of them)\b")
BULLET = re.compile(r"^\s*(?:[-*\u2022\u2013]|\d{1,2}[.)])\s")
# A record named after one of these is what the subject is compared with, not a subject.
CONTRAST = re.compile(r"(?:\bunlike|\bthan|\bversus|\bvs\.?|\b(?:compared|contrast(?:ed)?|opposed) (?:with|to)|"
                      r"\binstead of|\bnot)\s+$")
RELATIVE = re.compile(r"^\W{0,3}(?:which|who|whose|that)\b")
# A record named last, with one of these before or after it, shares what was said of the one before.
SAME = re.compile(r"\b(?:(?:so|as) (?:is|are|was|were|does|do|did|has|have)|as well as|"
                  r"(?:the )?same (?:as|for|goes for|applies to|is true (?:of|for))|(?:just )?like|"
                  r"(?:along|together) with)\s+$")
SAME_AFTER = re.compile(r"^\W{0,2}\s*(?:also|too|as well|likewise|is the same)\b")
_FEW = r"(?:\s+(?!(?:and|but|or|while|whereas)\b)[\w-]+){0,3}"
# A value given just before the record it is of: "high for alr_1", "one high alert (alr_1)",
# "High: alr_1", "the high alert is alr_1".
FOR = re.compile(rf"^{_FEW}\s+(?:for|on|in|of)\s+$")
NAMED = re.compile(rf"^{_FEW}\s*(?:\(\s*|:\s*|\s(?:is|are)\s+)$")
ENDS = re.compile(r"^\s*(?:[;,.)]|and\b|$)")
_ID = r"[\w.-]*[\d_][\w.-]*"
NOT = re.compile(rf"(?:\b(?:not(?! only\b)|never|no longer|neither|nor)|n't)\s+"
                 rf"(?:(?:yet|currently|a|an|the|rated|marked|considered|is|are|{_ID})\s+){{0,2}}$")
NOT_A_RECORD = r"(?!\s+(?:list|search|queue|page|count|total|feed|log)\b)"
# A value word used as an ordinary word, not as a record's value.
ORDINARY = re.compile(r"^\s+(?:a|an|the|it|them|up|chance|likelihood|probability|number|volume|degree|amount)\b")
# Said of what may happen, not of what is: "escalate if it becomes high".
MAYBE = re.compile(r"\b(?:if|unless|until|whether|in case)\b[^,;:.]*$")
MIN_NAME = 3                    # a key shorter than this ("1", "a") cannot be told from prose


def _name(text: str) -> str:
    """A pattern for a field or value name as prose writes it: in_progress or "in progress"."""
    return re.escape(text.casefold()).replace("_", "[ _]").replace(r"\ ", "[ _]")


def _word(text: str) -> str:
    return rf"(?<![\w-]){_name(text)}(?![\w-])"


def _uses(low: str, word: str, fields: list[str]) -> list[tuple[int, int]]:
    """Where a sentence gives `word` as a value, as (start, end): on its own, or joined to its
    field ("high-severity"). Not where it is an ordinary word ("a high chance", "open a ticket")
    or said of what may happen ("if it becomes high")."""
    joined = rf"(?<![\w-]){_name(word)}(?=-(?:{'|'.join(map(_name, fields))})(?![\w-]))"
    return [(m.start(), m.end()) for m in re.finditer(f"{_word(word)}|{joined}", low)
            if not ORDINARY.match(low[m.end():]) and not MAYBE.search(low[max(0, m.start() - 80):m.start()])]


def _labelled(low: str, at: int, end: int, field: str) -> bool:
    """Whether the value word at low[at:end] is given as this field's: "high severity",
    "high-severity", "severity is high", "severity: high", "the severity of alr_1 is high"."""
    before = (rf"(?<![\w-]){_name(field)}(?:\s+(?:of|for)\s+{_ID})?\W{{0,3}}"
              r"(?:(?:is|was|are|were|of|at|remains|stays)\s+)?$")
    return bool(re.match(rf"[\s-]+{_name(field)}(?![\w-])", low[end:])
                or re.search(before, low[max(0, at - 120):at]))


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
    unless something is then said of it ("than alr_2, which is low", "vs alr_2 (low)")."""
    keyed, kinds = now.keyed, now.kinds
    named = sorted((m.start(), m.end(), k) for k in keyed if len(k) >= MIN_NAME
                   for m in re.finditer(rf"(?<![\w-]){re.escape(k)}(?![\w-]|\.\w)", low))
    named = [n for i, n in enumerate(named)                        # "web-1-db" is not also "web-1"
             if not any(o[0] <= n[0] and n[1] <= o[1] and o[1] - o[0] > n[1] - n[0] for o in named)]
    groups: list[tuple[int, list[str]]] = []
    last = last_end = 0                            # where the latest record of the current group was named
    for i, (start, end, k) in enumerate(named):
        until = named[i + 1][0] if i + 1 < len(named) else len(low)
        said_of = RELATIVE.match(low[end:]) or (any(end <= c < until for c in claims)
                                                and not re.match(r"\s*,", low[end:]))
        compared = bool(CONTRAST.search(low[:start]))
        if compared and not said_of:
            continue
        if groups and not compared and any(
                kinds[g] != kinds[k] and _dump(k) in _dump(keyed[g]).casefold() for g in groups[-1][1]):
            continue                               # a detail of the record being described
        stated_since = any(last < c < start for c in claims)
        if groups and not compared and not stated_since and not RELATIVE.match(low[end:]) \
                and k not in groups[-1][1]:
            groups[-1][1].append(k)
        elif groups and k in groups[-1][1] and not stated_since:
            continue
        else:
            groups.append((start, [k]))            # also "..., but only alr_1 is high": the subject narrows
        last, last_end = start, end
    if len(groups) > 1 and not any(c > groups[-1][0] for c in claims) \
            and (SAME.search(low[:groups[-1][0]]) or SAME_AFTER.match(low[last_end:])):
        groups[-2][1].extend(k for k in groups.pop()[1] if k not in groups[-1][1])
    return groups


def _carried(low: str, before: list[str], run: list[str], now: Now, under: bool) -> tuple[list[str], bool]:
    """For a sentence that names no record: the records it is still about, and whether what it
    says must hold for each of them (or for one). It is about the records named last when it
    refers back, is a bullet under them, names one of their fields ("Severity: high"), or
    follows a heading that was only their names. "Both" and "they" reach back over the
    sentences that each named a record ("alr_1 is high. alr_2 is low. Both are open.")."""
    if BACK_ALL.search(low):
        return (before if len(before) > 1 else run), True
    if m := BACK_ONE.search(low):
        return (before[-1:] if "latter" in m.group() else before[:1] if "former" in m.group() else before), False
    for noun, field in _nouns(now.kinds).items():  # "the alert": the alerts named last, if any were
        of_kind = [k for k in before if now.kinds[k] == field]
        if of_kind and re.search(rf"\b(?:the|this|that) {re.escape(noun)}\b{NOT_A_RECORD}", low):
            return of_kind, False
    fields = {f for k in before for f in now.keyed[k] if len(f) > 2 and f != now.kinds[k]}
    if under or BULLET.match(low) or any(re.search(_word(f.casefold()) + "|" + _word(f.casefold() + "s"), low)
                                         for f in fields):
        return before, False
    return [], True


def check(answer: str, log: list[dict], asked: str = "", known: Iterable[str] = (),
          vocabulary: Mapping[str, Iterable[str]] | None = None) -> list[str]:
    """Why this answer may not be sent, or []. `log` is the turn's tool calls (see `entry`),
    `asked` the person's message, `known` names the platform itself uses."""
    if len(answer) > MAX_ANSWER:
        return ["answer_too_long"]
    now = current(log)
    log, keyed, loose, kinds = now.calls, now.keyed, now.loose, now.kinds
    data = [c["result"].get("data") for c in log if c["result"].get("status") == "found"]
    blob = " ".join(_dump(d) for d in data)
    notes = " ".join(str(c["result"].get("note", "")) for c in log if c["result"].get("source") == "platform")
    reasons: list[str] = []

    allowed = _ids(blob, parts=True) | _ids(asked, parts=True) | _ids(notes, parts=True) | {k.casefold() for k in known}
    reasons += [f"unsupported_reference:{t}" for t in _unsupported_ids(answer, allowed)]
    links = {u.rstrip(".,;:!?`*_'\"") for u in URL.findall(answer)}
    reasons += [f"unsupported_link:{u}" for u in sorted(links)
                if not re.search(re.escape(u) + r"(?![^\s\"\\)>\]])", blob)]       # the whole link, not its start
    reasons += detail_check(answer, log) + date_binding_check(answer, log) + credential_request_check(answer)

    lengths = now.counts.union(*(_lengths(r) for r in keyed.values()))
    words: dict[str, list[str]] = {}
    for field, values in (vocabulary or {}).items():
        for v in values:
            if v is not None and str(v).strip():
                words.setdefault(_plain(v), []).append(field)
    everything = list(keyed.values()) + loose
    nouns = _nouns(kinds)

    def pointed(k: str) -> list[str]:
        refs = _dump(keyed[k]).casefold()
        return [other for other in keyed if kinds[other] != kinds[k] and _dump(other) in refs]

    def around(k: str) -> list[Any]:
        """What supports a statement about record `k`: it, the records of another kind it
        points at, and results that identify no record. Never another record of its own kind."""
        return [keyed[k]] + [keyed[o] for o in pointed(k)] + loose

    def has(k: str, word: str, fields: list[str], low: str, end: int) -> bool:
        """Whether `word` is a value of one of `fields` for record `k`. A field the record has
        itself is read from it alone ("alr_1 is critical" is its own severity, not its
        asset's criticality); what it points at answers for a field it has not got, or when
        the word is said of that other kind ("on a critical asset")."""
        own = [f for f in fields if f in keyed[k]]
        other = next((field for noun, field in nouns.items() if field != kinds[k]
                      and re.match(rf"\s+(?:\w+\s+)?{re.escape(noun)}s?\b", low[end:])), None)
        if other:
            return any(word in _values(keyed[o], f) for o in pointed(k) if kinds[o] == other for f in fields)
        if own:
            return any(word in _values(keyed[k], f) for f in own)
        return any(word in _values(scope, f) for scope in around(k)[1:] for f in fields)

    before: list[str] = []                         # the records the last sentence that named any was about
    run: list[str] = []                            # those of every sentence in a row that named one
    gap = under = False
    for sentence in _sentences(answer, keyed):
        low = sentence.casefold()
        numbers = [(at, at + len(n), n, value) for at, n, value in _stated_numbers(sentence)]
        said = [(at, end, word, fields) for word, fields in sorted(words.items())
                for at, end in _uses(low, word, fields)]
        claims = sorted([n[0] for n in numbers] + [w[0] for w in said])
        groups = _groups(low, now, claims)
        each = True                                # a statement must hold for each record it is about
        if groups:
            names = list(dict.fromkeys(k for _, ks in groups for k in ks))
            run = names if gap else list(dict.fromkeys(run + names))
            before, gap = names, False
            under = not claims and not re.sub(r"[\W_]+", "", re.sub("|".join(map(re.escape, names)), "", low))
        elif before:
            carried, each = _carried(low, before, run, now, under)
            groups, gap = ([(0, carried)] if carried else []), True

        # "alr_1 and alr_2 are high and low respectively": the first value is the first record's.
        paired: dict[int, str] = {}
        if "respectively" in low:
            for i, (start, ks) in enumerate(groups):
                since = groups[i - 1][0] if i else -1
                until = groups[i + 1][0] if i + 1 < len(groups) else len(low)
                by_kind: dict[str, list[int]] = {"": [c[0] for c in numbers]}       # numbers, then each field
                for c in said:
                    by_kind.setdefault("/".join(sorted(c[3])), []).append(c[0])
                for ats in by_kind.values():
                    mine = sorted(a for a in ats if start < a < until) or sorted(a for a in ats if since < a < start)
                    if len(ks) > 1 and mine and len(mine) % len(ks) == 0:
                        paired.update({at: ks[j % len(ks)] for j, at in enumerate(mine)})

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
            for start, ks in groups:
                if not end <= start < following or (earlier and kinds[ks[0]] != kinds[earlier[-1][0]]):
                    continue
                between, rest = low[end:start], low[start + len(ks[0]):]
                if FOR.match(between) or (NAMED.match(between) and len(ks) == 1 and ENDS.match(rest)):
                    return ks
            return earlier[-1] if earlier else groups[0][1]

        holds = all if each else any
        for at, end, n, value in numbers:
            keys = about(at, end)
            scopes = [everything] if keys is None else [around(k) for k in keys]
            if not holds(value in _numbers(" ".join(_dump(r) for r in scope)) | lengths for scope in scopes):
                reasons.append(f"unsupported_number:{n}")
        for at, end, word, fields in said:
            fields = [f for f in fields if _labelled(low, at, end, f)] or fields
            keys = about(at, end)
            if NOT.search(low[max(0, at - 80):at]):    # "alr_1 is not low" is wrong only if it is low
                wrong = any(word in _values(keyed[k], f) for k in keys or [] for f in fields)
            elif keys is None:
                wrong = not any(word in _values(everything, f) for f in fields)
            else:
                wrong = not holds(has(k, word, fields, low, end) for k in keys)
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
            if all(not isinstance(v, dict | list) for v in value):
                return [f"{prefix.rstrip('.')}: " + ", ".join(str(v) for v in value)] if value else []
            return [x for i, v in enumerate(value, 1) for x in flat(v, f"{prefix}{i}.")]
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
