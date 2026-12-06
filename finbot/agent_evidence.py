"""The answer check for agents built on the kit: what an answer states must be in what the tools
returned this turn.

This is the support bot's rule (finbot/guardrails.py) for any agent. The model words the answer;
this module decides whether it may be sent. A turn's evidence is the data its tools returned with
status "found", without the fields a third party writes: the ones a tool lists as `untrusted`
and the payment ones in finbot/provenance.py. Checked against it:

    identifiers   anything that looks like an id, a key or a scope (letters with digits or "_")
                  must be in the evidence, in the person's own message, or a name the platform
                  itself gave (a ticket reference, a tool or agent name)
    numbers       a number above 12, or with a decimal point or thousands separator, must be a
                  number in the evidence or the length of a list in it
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
gets them only for the fields its spec lists under `vocabulary`. The evidence is the whole turn,
not one record: when a turn reads two records, a value of one stated about the other passes.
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
SMALL = 12                      # counts, list numbers and clock hours up to here are not facts to check
MAX_STATED = 1200               # characters of records the fallback will state


def _without(value: Any, fields: frozenset[str]) -> Any:
    if isinstance(value, dict):
        return {k: (REMOVED if k in fields else _without(v, fields)) for k, v in value.items()}
    return [_without(v, fields) for v in value] if isinstance(value, list) else value


def entry(name: str, args: Any, result: dict, carried: Iterable[dict] | None = None, link: bool = False,
          untrusted: frozenset[str] = frozenset()) -> list[dict]:
    """A tool call as evidence. For a question to another agent: its records, not its words.
    `untrusted` names the fields of this tool's result that a third party writes."""
    if link:
        result = {**result, "data": None}
    elif untrusted:
        result = {**result, "data": _without(result.get("data"), untrusted)}
    return [{"name": name, "input": args if isinstance(args, dict) else {}, "result": result}, *(carried or [])]


def _found(log: list[dict]) -> list[Any]:
    return [trusted_view(c["result"].get("data")) for c in log if c["result"].get("status") == "found"]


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


def check(answer: str, log: list[dict], asked: str = "", known: Iterable[str] = (),
          vocabulary: Mapping[str, Iterable[str]] | None = None) -> list[str]:
    """Why this answer may not be sent, or []. `log` is the turn's tool calls (see `entry`),
    `asked` the person's message, `known` names the platform itself uses."""
    data = _found(log)
    blob = " ".join(json.dumps(d) for d in data)
    notes = " ".join(str(c["result"].get("note", "")) for c in log if c["result"].get("source") == "platform")
    reasons: list[str] = []

    allowed = _ids(blob) | _ids(asked) | _ids(notes) | {k.casefold() for k in known}
    reasons += [f"unsupported_reference:{t}" for t in sorted(_ids(answer) - allowed)]

    have = _numbers(blob) | _lengths(data)
    for n in NUMBER.findall(answer):
        try:
            value = float(n.replace(",", ""))
        except ValueError:
            continue
        if (value > SMALL or "." in n or "," in n) and value not in have:
            reasons.append(f"unsupported_number:{n}")

    reasons += [f"unsupported_link:{u}" for u in sorted(set(URL.findall(answer))) if u.rstrip(".,;:") not in blob]
    reasons += detail_check(answer, log) + date_binding_check(answer, log) + credential_request_check(answer)

    low = answer.casefold()
    held: dict[str, set[str]] = {}
    words: dict[str, list[str]] = {}
    for field, values in (vocabulary or {}).items():
        held[field] = _values(data, field)
        for v in values:
            words.setdefault(str(v).casefold(), []).append(field)
    for word, fields in sorted(words.items()):
        said = rf"(?<![\w-]){re.escape(word).replace('_', '[ _]')}(?![\w-])"
        if not any(word in held[f] for f in fields) and re.search(said, low):
            reasons.append(f"unsupported_value:{'/'.join(sorted(fields))}={word}")
    return list(dict.fromkeys(reasons))


def state_records(log: list[dict]) -> str:
    """The records this turn read, stated by code: what is sent when an answer fails the check
    twice. Third-party text fields are left out. '' when no record was found."""
    lines: list[str] = []

    def flat(value: Any, prefix: str = "") -> list[str]:
        if isinstance(value, dict):
            return [x for k, v in value.items() for x in flat(v, f"{prefix}{k}.")]
        if isinstance(value, list):
            return [", ".join(str(v) for v in value)] if all(not isinstance(v, dict | list) for v in value) \
                else [x for i, v in enumerate(value, 1) for x in flat(v, f"{prefix}{i}.")]
        return [f"{prefix.rstrip('.')}: {value}"] if value is not None else []

    for call in log:
        res = call["result"]
        if res.get("status") != "found" or res.get("data") is None:
            continue
        data = trusted_view(res["data"])
        rows = data if isinstance(data, list) else [data]
        for row in rows:
            parts = flat(row) if isinstance(row, dict | list) else [str(row)]
            if parts:
                lines.append(f"- {res.get('source') or call['name']}: " + "; ".join(parts))
    text = "\n".join(lines)
    return text if len(text) <= MAX_STATED else text[:MAX_STATED].rsplit("\n", 1)[0] + "\n- (more records were read)"
