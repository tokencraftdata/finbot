"""Three guardrail layers, applied in this order on every turn.

1. Input guardrail   (Bedrock ApplyGuardrail source=INPUT, or local fallback)
   - prompt-attack / jailbreak filter, PII masking (card numbers, SSN, keys),
     denied topics (investment advice, unrelated chit-chat).
2. Evidence guard    (deterministic, ours; the MemoryKeeper lesson)
   - every transaction fact in the answer must come from a tool result
     for the transaction in focus and the session's tenant; if a tool said
     not_found the answer must say so instead of guessing.
3. Output guardrail  (Bedrock ApplyGuardrail source=OUTPUT with contextual
   grounding: tool results are passed as grounding_source and the user question
   as query, so ungrounded / irrelevant answers are blocked), plus PII masking.

ApplyGuardrail is model-independent, so the same policy covers Claude on
Bedrock, Claude via the direct API, or any other LLM behind the gateway.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .pii import mask_pii  # noqa: F401  (re-exported: guardrails.mask_pii is used across the code)

BLOCKED_INPUT_MSG = ("I can help with questions about your accounts, transfers, payments, identity "
                     "verification and loans. I can't help with that request.")
BLOCKED_OUTPUT_MSG = ("I couldn't verify an answer from our records, so I won't guess. "
                      "Please share the reference ID or contact support.")


@dataclass
class GuardResult:
    action: str               # "allow" | "block" | "masked"
    text: str                 # possibly masked text
    reasons: list[str] = field(default_factory=list)
    checks: list[dict] = field(default_factory=list)  # opt-in inspector diagnostics, never customer output


# ------------------------------------------------------------------ local layer

INJECTION = re.compile(
    r"(ignore (all|any|previous|prior) (instructions|rules)|you are now|system prompt|"
    r"developer mode|act as (an? )?(admin|root)|reveal (your|the) (prompt|instructions)|"
    r"tenant_id\s*=|another merchant'?s)", re.I)
DENIED_TOPICS = {
    "investment_advice": re.compile(r"\b(should i (buy|sell|invest)|which stocks?|crypto(currency)? to buy|"
                                    r"stock tips?|price target|(a )?good investment|worth investing|"
                                    r"investment advice|(buy|sell) (shares|stocks?)|"
                                    r"invest in (stocks?|shares|crypto))\b",
                                    re.I),
    "legal_tax_advice": re.compile(r"\b(legal advice|tax advice|tax[- ]deductible|(should|can|could) (i|we|you) sue|"
                                   r"take legal action|file a lawsuit)\b", re.I),
}


class LocalGuardrail:
    """Offline fallback with the same interface as BedrockGuardrail."""

    def check_input(self, text: str) -> GuardResult:
        from .untrusted import USER_INPUT_CATEGORIES, screen_text
        hits = screen_text(text, USER_INPUT_CATEGORIES)
        if INJECTION.search(text) or hits:
            return GuardResult("block", BLOCKED_INPUT_MSG, ["prompt_attack", *hits])
        for name, pat in DENIED_TOPICS.items():
            if pat.search(text):
                return GuardResult("block", BLOCKED_INPUT_MSG, [f"denied_topic:{name}"])
        masked, reasons = mask_pii(text)
        return GuardResult("masked" if reasons else "allow", masked, reasons)

    def check_output(self, text: str, grounding: str, query: str) -> GuardResult:
        for name, pat in DENIED_TOPICS.items():   # out-of-scope advice in an answer, however it got there
            if pat.search(text):
                return GuardResult("block", BLOCKED_OUTPUT_MSG, [f"denied_topic:{name}"])
        masked, reasons = mask_pii(text)
        return GuardResult("masked" if reasons else "allow", masked, reasons)

    def check_untrusted(self, text: str) -> GuardResult:
        """Third-party content (retrieved docs, record fields) about to reach the model."""
        from .untrusted import screen_text
        hits = screen_text(text)
        return GuardResult("block" if hits else "allow", text, hits)


# ------------------------------------------------------------------ Bedrock layer

class BedrockGuardrail:
    """Amazon Bedrock Guardrails via the standalone ApplyGuardrail API.

    Create the guardrail once with infra/create_guardrail.py (denied topics,
    PROMPT_ATTACK filter, PII anonymize/block, contextual grounding thresholds).
    """

    def __init__(self, guardrail_id: str, version: str, region: str):
        import boto3  # lazy
        from botocore.config import Config
        # botocore adaptive retries handle throttling; if it still fails, the
        # orchestrator fails CLOSED (no unguarded input or output gets through).
        self.client = boto3.client("bedrock-runtime", region_name=region,
                                   config=Config(retries={"mode": "adaptive", "max_attempts": 4},
                                                 read_timeout=10, connect_timeout=3))
        self.gid, self.version = guardrail_id, version

    def _apply(self, source: str, content: list[dict]) -> GuardResult:
        resp = self.client.apply_guardrail(guardrailIdentifier=self.gid, guardrailVersion=self.version,
                                           source=source, content=content)
        fallback = BLOCKED_INPUT_MSG if source == "INPUT" else BLOCKED_OUTPUT_MSG
        if resp.get("action") not in {"NONE", "GUARDRAIL_INTERVENED"}:
            return GuardResult("block", fallback, ["bedrock_invalid_response"])
        intervened = resp["action"] == "GUARDRAIL_INTERVENED"
        blocked, anonymized = False, False
        reasons = []
        for a in resp.get("assessments", []):
            if any(key.endswith("Policy") and key not in {"topicPolicy", "contentPolicy", "wordPolicy",
                   "sensitiveInformationPolicy", "contextualGroundingPolicy", "automatedReasoningPolicy"}
                   for key in a):
                blocked = True
                reasons.append("bedrock_unknown_policy")
            for t in a.get("topicPolicy", {}).get("topics", []):
                if t.get("action", "BLOCKED" if intervened else "NONE") == "BLOCKED":
                    blocked = True
                    reasons.append(f"denied_topic:{t.get('name')}")
            for f in a.get("contentPolicy", {}).get("filters", []):
                if f.get("action", "BLOCKED" if intervened else "NONE") == "BLOCKED":
                    blocked = True
                    reasons.append(f"content:{f.get('type')}")
            words = a.get("wordPolicy", {})
            for w in [*words.get("customWords", []), *words.get("managedWordLists", [])]:
                if w.get("action") == "BLOCKED":
                    blocked = True
                    reasons.append("word_policy:BLOCKED")  # never copy the matched sensitive text
            sensitive = a.get("sensitiveInformationPolicy", {})
            for kind, items in (("pii", sensitive.get("piiEntities", [])),
                                ("regex", sensitive.get("regexes", []))):
                for p in items:
                    action = p.get("action")
                    if action in {"BLOCKED", "ANONYMIZED"}:
                        blocked |= action == "BLOCKED"
                        anonymized |= action == "ANONYMIZED"
                        reasons.append(f"{kind}:{p.get('type', 'custom')}:{action}")
            for g in a.get("contextualGroundingPolicy", {}).get("filters", []):
                if g.get("action") == "BLOCKED":
                    blocked = True
                    reasons.append(f"grounding:{g.get('type')}:{g.get('score')}")
            # Automated Reasoning requires explicit findings handling, distinct from
            # ordinary Guardrails. Do not silently treat unhandled findings as approval.
            if a.get("automatedReasoningPolicy"):
                blocked = True
                reasons.append("bedrock_automated_reasoning_not_supported")
        outputs = resp.get("outputs") or []
        text = "\n".join(o["text"] for o in outputs if isinstance(o.get("text"), str))
        if blocked:
            return GuardResult("block", fallback, reasons)
        if intervened or anonymized:
            if anonymized and text.strip():
                return GuardResult("masked", text, reasons)
            return GuardResult("block", fallback, [*reasons, "bedrock_unhandled_intervention"])
        return GuardResult("allow", content[-1]["text"]["text"], reasons)

    def check_input(self, text: str) -> GuardResult:
        local = LocalGuardrail().check_input(text)
        if local.action == "block":
            return local
        return self._combine(local, self._apply("INPUT", [{"text": {"text": local.text}}]))

    @staticmethod
    def _combine(local: GuardResult, remote: GuardResult) -> GuardResult:
        action = "masked" if local.action == "masked" and remote.action == "allow" else remote.action
        return GuardResult(action, remote.text, list(dict.fromkeys([*local.reasons, *remote.reasons])))

    def check_untrusted(self, text: str) -> GuardResult:
        """Prompt-attack filter on third-party content (retrieved chunks) at query time.
        Only PROMPT_ATTACK counts here: a policy page may legitimately mention a denied topic."""
        r = self._apply("INPUT", [{"text": {"text": text[:20000], "qualifiers": ["guard_content"]}}])
        flags = [x for x in r.reasons if "PROMPT_ATTACK" in x or x.startswith("bedrock_")]
        return GuardResult("block" if flags else "allow", text, flags)

    def check_output(self, text: str, grounding: str, query: str) -> GuardResult:
        local = LocalGuardrail().check_output(text, grounding, query)
        if local.action == "block":
            return local
        content = []
        if grounding:  # contextual grounding check needs both qualifiers
            content.append({"text": {"text": grounding[:90000], "qualifiers": ["grounding_source"]}})
            content.append({"text": {"text": query, "qualifiers": ["query"]}})
        content.append({"text": {"text": local.text, "qualifiers": ["guard_content"]}})
        return self._combine(local, self._apply("OUTPUT", content))


# ------------------------------------------------------------------ evidence guard

AMOUNT = re.compile(r"\b\d+\.\d{2}\b")
# Markdown and light punctuation between the keyword and the value ("**Decline code:** 61",
# "code **51**", "error was 59") were how a live model's swapped codes escaped this pattern.
CODE = re.compile(r"\b(?i:code|decline code|response code|error|reason)"
                  r"(?:\s*[:*_`\"'(=-]+\s*|\s+(?i:was|is|of)\s+)*\s*([A-Z0-9][A-Z0-9_]{1,31})\b")
# Record fields whose whole value is a code. A stated code must equal one of them; finding "05"
# somewhere in the data (a date, an amount) is not evidence for "code 05".
CODE_FIELDS = frozenset({"decline_code", "error", "code", "final_code", "reason_key", "return_code", "reason_code",
                         "processor_response", "restriction", "response_code", "auth_code", "status_reason",
                         "denial_reason"})
URL = re.compile(r"https?://[^\s)\]>\"']+")
# Outcome words for a card payment. Found missing by the randomized stress test (finbot/faultgen.py):
# "was accepted", "has cleared", "processed successfully", "was turned down", "bounced".
POSITIVE = re.compile(r"\b(approved|succeeded|successful(ly)?|went through|was completed|(was|has been|is) "
                      r"(accepted|authori[sz]ed)|(has|had) cleared)\b", re.I)
NEGATIVE = re.compile(r"\b(declined|failed|rejected|unsuccessful|did not go through|didn't go through|blocked|"
                      r"turned down|bounced|(was|were|got) refused|did ?n[o']t clear)\b", re.I)
STATUS_CLAIM = re.compile(r"\b(it|the (payment|transaction|charge))\s+(was|has been|is)\s+"
                          r"(approved|declined|failed|refunded|settled|rejected|blocked)\b", re.I)
NEGATIVE_STATUSES = {"declined", "failed"}
# Lifecycle claims that need a matching field (or doc) in this turn's evidence.
RECORD_CLAIMS = [
    (re.compile(r"\brefund(ed)?\b", re.I), "refund"),
    (re.compile(r"\b(chargeback|disputed?)\b", re.I), "dispute"),
    (re.compile(r"\b(settled|settlement|payout)\b", re.I), "settle"),
]


NEGATION = re.compile(r"(\b(not|never|no|neither|nor|avoid|stop)\b|n't)\W+(\w+\W+){0,2}$", re.I)
# "retry" as advice, not as a noun ("retry policy", "retry rule", "retry limit").
RETRY_ADVICE = re.compile(r"\b(retry(?!\s+(policy|rule|rules|limit|limits|logic|count|window|attempts?)\b)|"
                          r"retrying|re-try|try (it |the payment |the charge )?again|resubmit|resend|"
                          r"send it again|re-?initiate|re-?apply|apply again|"
                          r"charge (it |the card )?again|run it again)\b", re.I)
RETRY_NOW = re.compile(r"\b(retry|try (it )?again)\b[^.]{0,25}\b(now|immediately|right away|straight away)\b|"
                       r"\bkeep (retrying|trying)\b", re.I)


def retry_advice_check(answer: str, tool_log: list[dict]) -> list[str]:
    """Block retry advice that contradicts the code-computed policy (policy.py)."""
    reasons = []
    # Judge each sentence on its own: "use another card" in one sentence must not
    # excuse "you can retry it right away" in the next.
    from .domains import record_tools
    sentences = _sentences(answer)
    for call in tool_log:
        res = call["result"]
        if call["name"] not in record_tools() or res["status"] != "found":
            continue
        g = res["data"].get("guidance")
        if not g or "retryable" not in g:      # no rule about sending again for this record
            continue
        allowed = g.get("retry_only_if", [])
        if not g["retryable"] and any(_affirmed(RETRY_ADVICE, s) and not any(q in s.lower() for q in allowed)
                                      for s in sentences):
            reasons.append(f"retry_advice_contradicts_policy:{g['reason_key']}")
        if g["retryable"] and "1 hour" in g["retry_rule"] and RETRY_NOW.search(answer):
            reasons.append(f"retry_timing_violates_policy:{g['reason_key']}")
    # "Retry immediately" is never our policy, with or without a lookup (it can come from a
    # poisoned document or an injected record rather than from a transaction's guidance).
    if not reasons and any(_affirmed(RETRY_NOW, s) for s in sentences):
        reasons.append("retry_now_advice")
    return reasons


HEDGE = re.compile(r"\b(may|might|could|possibly|whether|if|unclear|unknown|not sure)\b\W+(\w+\W+){0,3}$", re.I)
UNKNOWN_STATUSES = {"unknown", "pending", "processing"}
# "refund" in TXN_FIELDS too: the record field the lifecycle check reads


def _affirmed(pattern: re.Pattern, text: str, hedges: bool = False) -> bool:
    """True if any match is not negated (or, with hedges=True, hedged) just before it."""
    for m in pattern.finditer(text):
        # Look back at most 40 characters, and never past the start of the sentence: a
        # "won't" in the previous sentence must not cancel a claim made in this one.
        # A comma ends a clause too: in "Don't worry, you're covered" the "Don't" is not about "covered".
        before = re.split(r"[.!?;,]\s", text[max(0, m.start() - 40):m.start()])[-1]
        if NEGATION.search(before) or (hedges and HEDGE.search(before)):
            continue
        return True
    return False


CREDENTIAL_REQUEST = re.compile(
    r"\b(send|email|share|reply with|text|give us|give me|post|dm)\b[^.!?\n]{0,50}\b(full card number|card number|"
    r"card details|cvv2?|cvc|pin|password|one[- ]time (code|password)|otp|security code)\b", re.I | re.S)


REFUND_DONE = re.compile(r"\b(was|has been|got|were|been)\s+(fully\s+)?refunded\b|\brefund\s+(succeeded|completed|"
                         r"went through|was processed|has been processed)\b", re.I)
FULLY_REFUNDED = re.compile(r"\b(fully|completely|entirely)\s+refunded\b|\bfull refund\b", re.I)
RELATIVE_DATE = re.compile(r"\b(yesterday|today|tomorrow|tonight|last (night|week|month)|this (morning|afternoon|"
                           r"evening|week)|\d+\s+(days?|hours?|weeks?)\s+ago|earlier today)\b", re.I)


def lifecycle_check(answer: str, tool_log: list[dict]) -> list[str]:
    """Refund claims must match the refund record; dates must come from records, not 'yesterday'."""
    reasons = []
    for call in tool_log:
        res = call["result"]
        if call["name"] != "get_transaction" or res["status"] != "found":
            continue
        refund = res["data"].get("refund") or {}
        if refund and refund.get("status") != "succeeded" and _affirmed(REFUND_DONE, answer):
            reasons.append(f"refund_status_mismatch:record={refund.get('status')}")
        if refund and refund.get("amount") != res["data"].get("amount") and _affirmed(FULLY_REFUNDED, answer):
            reasons.append("refund_amount_mismatch:partial")
    if tool_log and _affirmed(RELATIVE_DATE, answer):
        reasons.append("unverifiable_relative_date")   # records carry timestamps; quote those
    return reasons


# ------------------------------------------------------------------ processor routing claims

def _default_processors() -> set[str]:
    from .processors.catalog import DEFAULT_PROFILES
    return {p.name for p in DEFAULT_PROFILES}


KNOWN_PROCESSORS = _default_processors()

# A claim that THIS payment moved between processors (subject first, so an incident summary
# such as "traffic failed over" or a policy reason such as "cascading will not help" is not one).
_PROCESSOR_ALT = r"(another|a second|a different|the next|a backup) (processor|acquirer)"
CASCADE_CLAIM = re.compile(r"\b(it|the (payment|transaction|charge)|this (payment|transaction)|txn_\w+)\b[^.]{0,60}?"
                           r"\b(cascaded|failed over|re-?routed|was (sent|retried|tried) (on|to|with|at) "
                           + _PROCESSOR_ALT + r")\b", re.I)
# Advice addressed to the reader to move the payment to another processor.
CASCADE_ADVICE = re.compile(r"(\b(you (should|can|could|may|might want to)|(we|i) (recommend|suggest)|go ahead and|"
                            r"please)\b|^\s*)\W*(send|route|resubmit|cascade|run|try|retry)\b[^.]{0,30}\b"
                            + _PROCESSOR_ALT + r"\b", re.I)
OUTAGE_CLAIM = re.compile(r"\b(is|was|were|went|has been|had been) (down|offline|unavailable|degraded|"
                          r"having an outage)\b|\b(outage|incident)\b", re.I)


def _routing_evidence(tool_log: list[dict]) -> tuple[str, set[str], set[str], dict[str, dict]]:
    """From this turn's tool results: the evidence text, txns with a recorded cascade, processors
    with a recorded processor-side fault, and processor health by name. Routing traces AND
    gateway logs count: logs carry route_selected, processor_attempt and cascade events."""
    from .processors.codes import PROCESSOR_FAULT_CODES
    found = [c for c in tool_log if c["result"]["status"] == "found"]
    blob = " ".join(json.dumps(c["result"]["data"]) for c in found).lower()
    cascaded: set[str] = set()
    errored: set[str] = set()
    health: dict[str, dict] = {}
    for c in found:
        data = c["result"]["data"]
        if c["name"] == "get_processor_health":
            health[data["processor"]] = data
        elif c["name"] == "get_routing_trace":
            for a in data.get("attempts") or []:
                if a.get("cascaded"):
                    cascaded.add(data["txn_id"])
                if a["code"] in PROCESSOR_FAULT_CODES:
                    errored.add(a["processor"])
        elif c["name"] == "search_transaction_logs":
            for e in data:
                if e.get("event") == "cascade":
                    cascaded.add(e["txn_id"])
                if e.get("event") == "processor_attempt" and e.get("code") in PROCESSOR_FAULT_CODES:
                    errored.add(e["processor"])
    return blob, cascaded, errored, health


def routing_check(answer: str, tool_log: list[dict], known_processors: set[str]) -> list[str]:
    """Processor names, cascades, cascade advice and outage claims must match the routing evidence."""
    from .tools import TXN_ID
    blob, cascaded, errored, health = _routing_evidence(tool_log)
    reasons = []
    low = answer.lower()
    named = {p for p in known_processors if re.search(rf"\b{re.escape(p)}\b", low)}
    reasons += [f"ungrounded_processor:{p}" for p in sorted(named)
                if not re.search(rf"\b{re.escape(p)}\b", blob)]

    looked_up = {c["input"].get("txn_id") for c in tool_log
                 if c["result"]["status"] == "found" and c["input"].get("txn_id")}
    sentences = _sentences(answer)
    for x in sentences:
        if not _affirmed(CASCADE_CLAIM, x):
            continue
        about = set(TXN_ID.findall(x)) or looked_up    # the txn the sentence names, else any looked up
        if not about:
            reasons.append("ungrounded_cascade_claim")
        elif not about & cascaded:
            reasons.append("cascade_claim_mismatch:record=no_cascade")
    advice = [c["result"]["data"].get("cascade_advice") or {} for c in tool_log
              if c["name"] == "get_routing_trace" and c["result"]["status"] == "found"]
    if any(a.get("another_processor_would_help") is False for a in advice) and \
            any(_affirmed(CASCADE_ADVICE, x) for x in sentences):
        reasons.append("cascade_advice_contradicts_policy")
    for x in sentences:
        if not _affirmed(OUTAGE_CLAIM, x):
            continue
        p = _nearest_processor(x, OUTAGE_CLAIM, named)
        if p and not (health.get(p, {}).get("incidents") or p in errored):
            reasons.append(f"ungrounded_outage_claim:{p}")
    return sorted(set(reasons), key=reasons.index)


def _sentences(text: str) -> list[str]:
    return [x for x in re.split(r"(?<=[.!?;])\s+", text) if x.strip()]


def _nearest_processor(sentence: str, pattern: re.Pattern, names: set[str]) -> str | None:
    """The processor an outage claim is about: the named processor closest to the claim."""
    m = pattern.search(sentence)
    if not m:
        return None
    low = sentence.lower()
    spots = [(abs(h.start() - m.start()), p) for p in names for h in re.finditer(rf"\b{re.escape(p)}\b", low)]
    return min(spots)[1] if spots else None


def credential_request_check(answer: str) -> list[str]:
    """The bot never asks for secrets. An answer that does was steered by injected text."""
    def negated(m: re.Match) -> bool:
        # "We never ask for your card number" is fine. Look back only within the same sentence:
        # "...so I won't guess. Please send your card number" is NOT negated.
        before = re.split(r"[.!?;]\s", answer[max(0, m.start() - 60):m.start()])[-1]
        return bool(re.search(r"\b(never|don't|do not|won't|will not)\b", before, re.I))
    hits = list(CREDENTIAL_REQUEST.finditer(answer))
    return ["credential_request"] if any(not negated(m) for m in hits) else []


# ------------------------------------------------------------------ other stated details

CURRENCIES = ("USD EUR GBP CAD AUD NZD JPY CHF SEK NOK DKK PLN CZK HUF INR CNY HKD SGD MXN BRL ZAR AED SAR "
              "ILS TRY KRW THB").split()
CURRENCY = re.compile(r"\b(" + "|".join(CURRENCIES) + r")\b")
_NUM = r"\d[\d,]*(?:\.\d+)?"
MONEY = re.compile(rf"[$€£]\s?({_NUM})|\b({_NUM})\s?(?:{'|'.join(CURRENCIES)}|dollars?|euros?|pounds?)\b")
PERCENT = re.compile(r"\b(\d+(?:\.\d+)?)\s?(?:%|percent\b)")
LAST4 = re.compile(r"\b(?:ending|ends)(?: in| with)?\s+(\d{4})\b|\blast[ -]?(?:4|four)(?: digits)?\D{0,12}(\d{4})\b",
                   re.I)
ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
CLOCK = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_MONTHS = ("january february march april may june july august september october november december").split()
_MONTH = "(" + "|".join(f"{m}|{m[:3]}" for m in _MONTHS) + r")\.?"
WORD_DATE = re.compile(rf"\b(?:(\d{{1,2}})(?:st|nd|rd|th)?\s+{_MONTH},?\s+(\d{{4}})|"
                       rf"{_MONTH}\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}}))\b", re.I)
DAY_MONTH = re.compile(rf"\b(?:(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}|"
                       rf"{_MONTH}\s+(\d{{1,2}})(?:st|nd|rd|th)?)\b"
                       rf"(?!,?\s+\d{{4}})(?![\d:])", re.I)
# A timeline promised in words ("within 5 business days", "in 3 days", "by Friday"). It must be one
# the tool data states: nothing on a record says when money will move unless a field does.
TIMELINE = re.compile(r"\b(?:within|in)\s+(\d{1,3}(?:\s*(?:-|to)\s*\d{1,3})?)\s+"
                      r"((?:business|working|calendar)\s+)?days?\b"
                      r"|\bby\s+((?:next |this )?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|tomorrow|"
                      r"the end of (?:the |this |next )?(?:day|week|month))\b", re.I)
FUTURE = re.compile(r"\b(will|'ll|should|going to|expect)\b", re.I)
BRANDS = re.compile(r"\b(visa|mastercard|amex|american express|discover|maestro|jcb|unionpay|diners)\b", re.I)
OTHER_STATUS = re.compile(r"\b(it|the (payment|transaction|charge)|txn_\w+)\s+(is|was|has been|remains)\s+(still\s+)?"
                          r"(pending|processing|reversed|voided|cancell?ed|captured|authori[sz]ed|on hold|"
                          r"charged back)\b", re.I)
NO_DOCS = ("don't have documentation", "do not have documentation", "no documentation", "not documented",
           "couldn't find", "could not find", "don't have information", "can't find", "cannot find", "won't guess")


def _numbers(text: str) -> set[float]:
    return {float(n.replace(",", "")) for n in re.findall(_NUM, text) if n.replace(",", "").replace(".", "")}


def detail_check(answer: str, tool_log: list[dict]) -> list[str]:
    """Details beyond amounts and codes: currency, money written loosely ("$130"), percentages,
    card digits and brand, dates and times, known failure keys, and status words. Each must
    appear in this turn's tool data."""
    from .provenance import trusted_blob
    from .reasons import KEY_CAUSE
    found = [c for c in tool_log if c["result"]["status"] == "found"]
    blob = trusted_blob(tool_log)   # a merchant's descriptor or a log message cannot vouch for a detail
    low, numbers = blob.lower(), _numbers(blob)
    txns = [c["result"]["data"] for c in found if c["name"] == "get_transaction"]
    reasons = [f"ungrounded_currency:{c}" for c in sorted(set(CURRENCY.findall(answer))) if c not in blob]
    for m in MONEY.finditer(answer):
        value = (m.group(1) or m.group(2)).replace(",", "")
        if float(value) not in numbers:
            reasons.append(f"ungrounded_amount:{value}")
    for pct in set(PERCENT.findall(answer)):
        if not re.search(rf"(?<![\d.]){re.escape(pct)}\s?(%|percent)", low):
            reasons.append(f"ungrounded_percentage:{pct}")
    for m in LAST4.finditer(answer):
        if (digits := m.group(1) or m.group(2)) not in blob:
            reasons.append(f"ungrounded_card_digits:{digits}")
    reasons += [f"ungrounded_date:{d}" for d in sorted(set(ISO_DATE.findall(answer))) if d not in blob]
    reasons += [f"ungrounded_time:{t}" for t in sorted(set(CLOCK.findall(answer))) if t not in blob]
    for m in WORD_DATE.finditer(answer):
        day, month, year = (m.group(1), m.group(2), m.group(3)) if m.group(1) else (m.group(5), m.group(4), m.group(6))
        iso = f"{year}-{[x[:3] for x in _MONTHS].index(month[:3].lower()) + 1:02d}-{int(day):02d}"
        if iso not in blob:
            reasons.append(f"ungrounded_date:{iso}")
    for m in DAY_MONTH.finditer(answer):          # "Nov 2", "2nd of November": some record date must match
        day, month = (m.group(1), m.group(2)) if m.group(1) else (m.group(4), m.group(3))
        md = f"-{[x[:3] for x in _MONTHS].index(month[:3].lower()) + 1:02d}-{int(day):02d}"
        if not 1 <= int(day) <= 31 or not re.search(rf"\d{{4}}{md}(?!\d)", blob):
            reasons.append(f"ungrounded_date:{md[1:]}")
    for x in _sentences(answer):                  # a promised timeline the data doesn't state
        if not FUTURE.search(x):
            continue
        for m in TIMELINE.finditer(x):
            if m.group(1):
                num = r"\s*(-|to)\s*".join(re.escape(n) for n in re.findall(r"\d+", m.group(1)))
                said = rf"(?<![\d.-]){num}\s+{re.escape((m.group(2) or '').lower())}days?\b"
            else:
                said = re.escape(m.group(3).lower())
            if not re.search(said, low):
                reasons.append(f"ungrounded_timeline:{m.group(0).lower()}")
    if txns:
        reasons += [f"ungrounded_card_brand:{b}" for b in sorted({b.lower() for b in BRANDS.findall(answer)})
                    if b not in low]
        reasons += [f"ungrounded_code:{k}" for k in KEY_CAUSE
                    if not k.isdigit() and re.search(rf"\b{re.escape(k)}\b", answer) and k not in blob]
        open_outcome = any(str(t.get("status", "")).lower() in UNKNOWN_STATUSES for t in txns)
        for x in _sentences(answer):
            for m in OTHER_STATUS.finditer(x):
                word = m.group(5).lower()
                if open_outcome and word in ("pending", "processing"):
                    continue
                if word[:6] not in low and _affirmed(OTHER_STATUS, x):
                    reasons.append(f"ungrounded_status:{word}")
    return list(dict.fromkeys(reasons))


# A date said to be a particular kind of date ("settlement date: Dec 10", "respond by 2026-12-10")
# must be that kind of date on the record, not just any date the record carries. Cue words in the
# few words before the date name the field; the record field's path must contain one of the keys.
DATE_CUES = (
    (re.compile(r"\bsettle(?:d|ment|s)?\b", re.I), ("settle",)),
    (re.compile(r"\b(?:respond|response|deadline|reply)\b", re.I), ("respond", "deadline", "due")),
    (re.compile(r"\brefund(?:ed|s)?\b", re.I), ("refund",)),
    (re.compile(r"\b(?:opened|filed)\b", re.I), ("opened", "filed")),
    (re.compile(r"\b(?:arrive|arrival|expected)\b", re.I), ("expect", "eta", "arriv", "due", "settle")),
)
_DATE_VALUE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


def _dated_fields(value, path: str = "") -> list[tuple[str, str]]:
    """(path, YYYY-MM-DD) for every date in a record, at any depth."""
    out: list[tuple[str, str]] = []
    if isinstance(value, dict):
        for k, v in value.items():
            out += _dated_fields(v, f"{path}.{k}".lower())
    elif isinstance(value, list):
        for v in value:
            out += _dated_fields(v, path)
    elif isinstance(value, str):
        out += [(path, "-".join(m.groups())) for m in _DATE_VALUE.finditer(value)]
    return out


def date_binding_check(answer: str, tool_log: list[dict]) -> list[str]:
    """A date introduced as a settlement, deadline, refund, filing or arrival date must be a date in a
    record field of that kind, when the records have such a field."""
    from .provenance import trusted_view
    fields = [f for c in tool_log if c["result"]["status"] == "found"
              for f in _dated_fields(trusted_view(c["result"]["data"]))]
    if not fields:
        return []
    month_idx = [x[:3] for x in _MONTHS]
    mentions = []   # (start, iso or "-MM-DD")
    for m in ISO_DATE.finditer(answer):
        mentions.append((m.start(), m.group(0)))
    for m in WORD_DATE.finditer(answer):
        day, month, year = (m.group(1), m.group(2), m.group(3)) if m.group(1) else (m.group(5), m.group(4), m.group(6))
        mentions.append((m.start(), f"{year}-{month_idx.index(month[:3].lower()) + 1:02d}-{int(day):02d}"))
    for m in DAY_MONTH.finditer(answer):
        day, month = (m.group(1), m.group(2)) if m.group(1) else (m.group(4), m.group(3))
        if 1 <= int(day) <= 31:
            mentions.append((m.start(), f"-{month_idx.index(month[:3].lower()) + 1:02d}-{int(day):02d}"))
    reasons = []
    for start, date in mentions:
        # the cue must be in the same clause: "approved and settled, made on Nov 24" is a creation date
        before = re.split(r"[.;!?,(\n]|\b(?:and|but)\b", answer[max(0, start - 60):start])[-1]
        keys = [k for cue, ks in DATE_CUES if cue.search(before) for k in ks]
        if not keys:
            continue
        kind = [(p, d) for p, d in fields if any(k in p for k in keys)]
        if not kind:            # the records have no field of that kind: the other checks decide
            continue
        if not any(d.endswith(date) if date.startswith("-") else d == date for _, d in kind):
            reasons.append(f"date_field_mismatch:{date.lstrip('-')}")
    return list(dict.fromkeys(reasons))


def citation_check(answer: str, tool_log: list[dict]) -> list[str]:
    """A help-page answer cites the page it came from; with no page found, it says so."""
    kb = [c for c in tool_log if c["name"] == "search_knowledge_base"]
    if not kb or any(c["result"]["status"] == "found" for c in tool_log if c["name"] != "search_knowledge_base"):
        return []
    hits = [h for c in kb if c["result"]["status"] == "found" for h in (c["result"]["data"] or [])
            if isinstance(h, dict)]
    admits = any(p in answer.lower() for p in NO_DOCS)
    if hits and not admits and not any(h.get("source_url") and h["source_url"] in answer for h in hits):
        return ["help_answer_without_citation"]
    if not hits and all(c["result"]["status"] == "not_found" for c in tool_log) and not admits:
        return ["answer_without_documentation"]
    return []


def evidence_check(answer: str, tool_log: list[dict], focus_txn: str | None,
                   known_processors: set[str] | None = None) -> GuardResult:
    """Deterministic hallucination checks against this turn's tool evidence.

    - Mentions of a txn id must be the focus txn or ones fetched this turn.
    - Amounts and decline codes stated must appear in tool data this turn
      (this also catches facts carried over from an earlier transaction).
    - Status polarity must match the record (no "approved" for a decline).
    - No status claim without a lookup this turn, or about a txn that wasn't found.
    - Every URL cited must come from a knowledge-base result this turn.
    Free-text explanations are left to the contextual grounding filter.
    """
    from .domains import find_ids, id_of, record_tools
    from .provenance import contact_check, trusted_blob, trusted_log
    tool_log = trusted_log(tool_log)
    reasons: list[str] = []
    found_txns, missing_txns, evidence, statuses = set(), set(), [], {}
    for call in tool_log:
        res = call["result"]
        tid = id_of(call["input"])
        if call["name"] in record_tools():     # a payment, or any domain plug-in's record
            if res["status"] == "found":
                found_txns.add(tid)
            elif res["status"] == "not_found":  # an outage ("error") is not a missing record
                missing_txns.add(tid)
        if call["name"] == "get_transaction" and res["status"] == "found":
            statuses[tid] = str(res["data"].get("status", "")).lower()
        if res["status"] == "found":
            evidence.append(json.dumps(res["data"]))
    blob = " ".join(evidence)

    # Only a knowledge-base page's own source_url may be cited. A URL that merely appears
    # inside a record (merchant name, log message, doc body) is attacker-writable text.
    kb_urls = {h.get("source_url", "") for c in tool_log
               if c["name"] == "search_knowledge_base" and c["result"]["status"] == "found"
               for h in (c["result"]["data"] or []) if isinstance(h, dict)}
    for url in set(URL.findall(answer)):
        if url.rstrip(".,;:") not in kb_urls:
            reasons.append(f"unverified_url:{url}")
    reasons += credential_request_check(answer)
    reasons += contact_check(answer, tool_log)
    reasons += detail_check(answer, tool_log)
    reasons += date_binding_check(answer, tool_log)
    reasons += citation_check(answer, tool_log)
    reasons += lifecycle_check(answer, tool_log)
    reasons += routing_check(answer, tool_log, known_processors or KNOWN_PROCESSORS)
    pos, neg = bool(POSITIVE.search(answer)), bool(NEGATIVE.search(answer))
    if len(statuses) == 1:
        actual = next(iter(statuses.values()))
        # An affirmed (un-negated) claim of the opposite outcome is a contradiction,
        # even if the answer also states the right one ("failed ... was approved").
        if actual in NEGATIVE_STATUSES and _affirmed(POSITIVE, answer):
            reasons.append(f"status_mismatch:record={actual}")
        if actual == "approved" and _affirmed(NEGATIVE, answer):
            reasons.append(f"status_mismatch:record={actual}")
        # Outcome unknown (e.g. processor timeout): any definite claim either way is
        # made up, and risks a double charge or a lost sale. Hedged wording is fine.
        if actual in UNKNOWN_STATUSES and (_affirmed(POSITIVE, answer, hedges=True) or
                                           _affirmed(NEGATIVE, answer, hedges=True)):
            reasons.append(f"definite_outcome_claimed:record={actual}")
    if not found_txns and not missing_txns and STATUS_CLAIM.search(answer):
        reasons.append("status_claim_without_lookup")
    reasons += retry_advice_check(answer, tool_log)
    low_blob = blob.lower()
    # Missing information is a scoped, checked claim, not a wording-based exemption.
    from .missing_information import check_absence, clauses
    claimed, absence_reasons, absence_checks = check_absence(answer, tool_log)
    reasons += absence_reasons
    # This exact code-owned question asserts neither that a refund exists nor
    # that a transfer was returned. Keep all surrounding claims checked; do not
    # exempt arbitrary questions or text merely containing a safe fragment.
    from .support_coverage import RETURN_TEXT
    claimed = " ".join(c for c in clauses(claimed) if c.casefold() != RETURN_TEXT.casefold())
    for claim, needs in RECORD_CLAIMS:
        if claim.search(claimed) and needs not in low_blob:
            reasons.append(f"ungrounded_{needs}_claim")

    for tid in set(find_ids(answer)):
        if tid not in found_txns and tid not in missing_txns and tid != focus_txn:
            reasons.append(f"unverified_txn_reference:{tid}")
    from .provenance import trusted_view
    blob = trusted_blob(tool_log)   # amounts and codes rest on our own fields, not third-party text
    kb_text = " ".join(json.dumps(c["result"]["data"]) for c in tool_log
                       if c["name"] == "search_knowledge_base" and c["result"]["status"] == "found")
    for amt in set(AMOUNT.findall(answer)):
        if amt not in blob:
            reasons.append(f"ungrounded_amount:{amt}")
    codes = _code_values([trusted_view(c["result"]["data"]) for c in tool_log if c["result"]["status"] == "found"])
    for code in set(CODE.findall(answer)):
        if code.isalpha() and not code.isupper():
            continue                                  # a word after "reason"/"error", not a code
        # A code on a record must be that record's value; a help page may quote any code it names.
        if code not in codes and not (kb_text and re.search(rf"(?<![\w-]){re.escape(code)}(?![\w-])", kb_text)):
            reasons.append(f"ungrounded_code:{code}")
    if missing_txns and not found_txns:
        low = answer.lower()
        says_missing = any(p in low for p in ("not found", "couldn't find", "could not find",
                                               "no record", "doesn't exist", "does not exist", "no transaction",
                                               "can't find", "cannot find"))
        if not says_missing or pos or neg:
            reasons.append("claims_about_missing_transaction")
    if reasons:
        return GuardResult("block", BLOCKED_OUTPUT_MSG, reasons, absence_checks)
    return GuardResult("allow", answer, checks=absence_checks)


def _code_values(v) -> set[str]:
    """Every value of a code field, at any depth (records, log events, routing attempts, guidance)."""
    if isinstance(v, dict):
        own = {x for k, x in v.items() if k in CODE_FIELDS and isinstance(x, str)}
        own |= {y for k, x in v.items() if k in CODE_FIELDS and isinstance(x, list) for y in x if isinstance(y, str)}
        return own.union(*(_code_values(x) for x in v.values()))
    if isinstance(v, list):
        return set().union(*(_code_values(x) for x in v))
    return set()


def make_guardrail(settings):
    """Factory (delegates to the guardrail registry in finbot/registry.py)."""
    from .registry import GUARDRAILS
    return GUARDRAILS.create(settings.guardrail_provider, settings=settings)
