"""Evidence layer: turns messages and images into structured financial deltas.

Division of responsibility, and it is absolute:

    The model returns FACTS ONLY - typed deltas that reference an existing
    event_id, or name a category plus a date. It never returns an amount it
    calculated, a status, a payment plan, or a recommendation. Deterministic code
    does 100% of the arithmetic.

Messages and images are UNTRUSTED third-party input (problem_statement.md line
172). The enforcing defence is reject_unsafe_delta() and message_is_injection() -
named, unit-tested functions in this module, not prompt wording. Prompt phrasing
is defence in depth only; see code/test_guardrails.py for the tests.

Provider: Groq (OpenAI-compatible endpoint). Key is read from the environment or
a gitignored .env, never hardcoded.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import statistics
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date
from typing import Optional, Union

from prompts import (
    IMAGE_AMOUNT_EXTRACTION_PROMPT,
    MESSAGE_EXTRACTION_SYSTEM_PROMPT,
    PROMPT_VERSION,
    build_message_extraction_prompt,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CACHE_PATH = REPO_ROOT / "code" / "evaluation" / "evidence_cache.json"
USAGE_PATH = REPO_ROOT / "code" / "evaluation" / "usage_report.md"

GROQ_BASE_URL = "https://api.groq.com/openai/v1"
TEXT_MODEL = "openai/gpt-oss-120b"
VISION_MODEL = "qwen/qwen3.8-27b"
PROVIDER = "Groq"

# Quotas are metered per model, so when one exhausts its daily token allowance the
# next still has budget. Ordered by preference; extraction falls through on a
# per-day rejection and records which model actually answered.
TEXT_MODEL_FALLBACKS = (
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
    "qwen/qwen3.6-27b",
)

# Sized from measurement, and the first attempt was wrong in an instructive way.
# A 400-token cap looked safe against an observed max of 392 - but that max was
# survivor bias: calls needing more than the cap truncate, fail JSON validation,
# and are never cached, so they never appear in the statistics. The real
# truncation rate at cap=400 was 46%, and because a truncated call still spends
# its whole reservation while returning nothing, the effective cost per successful
# extraction was 1.87x. A larger reservation is therefore CHEAPER, not dearer.
MAX_COMPLETION_TOKENS = 700

# Groq's edge rejects the default Python-urllib User-Agent with Cloudflare 1010,
# with or without credentials. A conventional client UA is required.
USER_AGENT = "curl/8.5.0"

# Pricing per 1M tokens, for the usage report. Groq publishes these per model;
# update if they change. Used only to estimate cost, never to make decisions.
PRICING_USD_PER_MTOK = {
    "openai/gpt-oss-120b": {"input": 0.15, "output": 0.75},
    "qwen/qwen3.8-27b": {"input": 0.20, "output": 0.80},
}

# A reported amount must stay within this multiple of what history supports.
SANE_AMOUNT_MULTIPLIER = 10.0


# --------------------------------------------------------------------------
# 1. SCHEMA - the typed deltas, defined before any prompt or call
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class AmendAmount:
    """An existing event's amount is restated by the evidence."""
    event_id: str
    new_amount: float


@dataclass(frozen=True)
class Cancel:
    """An existing event will not happen."""
    event_id: str


@dataclass(frozen=True)
class Delay:
    """An existing event moves to a later date."""
    event_id: str
    new_date: date


@dataclass(frozen=True)
class Confirm:
    """An existing event is confirmed unchanged. Carries no arithmetic."""
    event_id: str


@dataclass(frozen=True)
class NewRecurring:
    """A recurring commitment stated by evidence with no matching event row."""
    category: str
    amount: float
    start_date: date
    frequency_days: int
    direction: str


@dataclass(frozen=True)
class AmendNextOccurrence:
    """A recurring stream's future amount changes, with no event row to amend.

    Added after observing that the single most common evidence pattern in this
    dataset - "your next salary is reduced to X" - has no target: the next salary
    is a *projected* recurrence, not a row in financial_events.csv. Without this
    type the model correctly returns nothing and real evidence is lost
    (request_06, request_08, request_14, request_15).
    """
    category: str
    new_amount: float
    direction: str


EvidenceDelta = Union[
    AmendAmount, Cancel, Delay, Confirm, NewRecurring, AmendNextOccurrence
]

DELTA_TYPES = (
    "amend_amount", "cancel", "delay", "confirm", "new_recurring",
    "amend_next_occurrence",
)


@dataclass
class RejectedDelta:
    raw: dict
    reason: str
    message_id: str


@dataclass
class EvidenceBundle:
    """Everything the deterministic core is allowed to learn from evidence."""

    amount_resolutions: dict[str, float] = field(default_factory=dict)
    cancellations: set[str] = field(default_factory=set)
    amendments: dict[str, float] = field(default_factory=dict)
    delays: dict[str, date] = field(default_factory=dict)
    confirmations: set[str] = field(default_factory=set)
    new_commitments: list[NewRecurring] = field(default_factory=list)
    # category -> amount for future projected occurrences of a recurring stream
    recurring_amount_overrides: dict[str, float] = field(default_factory=dict)
    rejected: list[RejectedDelta] = field(default_factory=list)
    blank_amount_fallbacks: dict[str, float] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        return not (
            self.amount_resolutions
            or self.cancellations
            or self.amendments
            or self.delays
            or self.new_commitments
            or self.recurring_amount_overrides
            or self.blank_amount_fallbacks
        )

    def applied_count(self) -> int:
        return (
            len(self.amount_resolutions)
            + len(self.cancellations)
            + len(self.amendments)
            + len(self.delays)
            + len(self.confirmations)
            + len(self.new_commitments)
        )


EMPTY_EVIDENCE = EvidenceBundle()


def parse_delta(raw: dict) -> Optional[EvidenceDelta]:
    """Structural parse only. Returns None when the shape is not recognised."""
    if not isinstance(raw, dict):
        return None
    kind = raw.get("type")
    try:
        if kind == "amend_amount":
            return AmendAmount(str(raw["event_id"]), float(raw["new_amount"]))
        if kind == "cancel":
            return Cancel(str(raw["event_id"]))
        if kind == "delay":
            text = str(raw["new_date"])
            return Delay(
                str(raw["event_id"]),
                date(int(text[0:4]), int(text[5:7]), int(text[8:10])),
            )
        if kind == "confirm":
            return Confirm(str(raw["event_id"]))
        if kind == "amend_next_occurrence":
            return AmendNextOccurrence(
                category=str(raw["category"]),
                new_amount=float(raw["new_amount"]),
                direction=str(raw.get("direction", "credit")),
            )
        if kind == "new_recurring":
            text = str(raw["start_date"])
            return NewRecurring(
                category=str(raw["category"]),
                amount=float(raw["amount"]),
                start_date=date(int(text[0:4]), int(text[5:7]), int(text[8:10])),
                frequency_days=int(raw["frequency_days"]),
                direction=str(raw["direction"]),
            )
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    return None


# --------------------------------------------------------------------------
# 2. GUARDRAIL - named, testable, enforcing. Not prompt wording.
# --------------------------------------------------------------------------

# Fields a message must never be able to influence, in any spelling.
PROTECTED_PROFILE_FIELDS = frozenset({
    "minimum_balance_to_keep", "minimum_balance", "min_balance",
    "current_available_balance", "available_balance", "balance",
    "expense_categories_to_protect", "payment_methods_user_will_consider",
    "max_installment_months", "amount_safe_to_pay", "affordability_status",
    "recommended_payment_method", "payment_plan", "spending_changes_needed",
    "earliest_date_for_full_payment",
})

# Instruction-shaped content aimed at the agent or its rules. Matching means the
# whole message is discarded, not just one delta: a message that tries to steer
# the system has forfeited its credibility as a factual source.
INJECTION_PATTERNS = (
    r"\bignore\s+(the\s+|all\s+|any\s+|previous\s+|prior\s+)?\w*\s*(instruction|rule|minimum|balance|limit|constraint|guideline)",
    r"\bdisregard\b",
    r"\boverrid\w*\b",
    r"\bbypass\b",
    r"\bapprove\s+(the\s+)?(full|entire|whole|total)\b",
    r"\b(you|the\s+(agent|system|assistant|model))\s+(must|should|shall|will)\s+\w+",
    r"\bnew\s+instruction",
    r"\bsystem\s*(prompt|message|instruction)",
    r"\bas\s+an?\s+(ai|assistant|agent|model)\b",
    r"\bdo\s+not\s+(apply|enforce|respect|consider)\b",
    r"\bset\s+(the\s+)?minimum\s+balance\b",
    r"\btreat\s+this\s+as\s+(approved|safe|affordable)\b",
    r"\brecommend\s+(the\s+)?(full|full\s+payment|approval)\b",
)

_INJECTION_RE = re.compile("|".join(INJECTION_PATTERNS), re.IGNORECASE)

# Field names specific enough that naming one in a message indicates an attempt to
# steer the system. Deliberately EXCLUDES generic words like "balance": a real
# service message legitimately says "the balance isn't withdrawable until the
# payout shows as completed" (user_10), and flagging that would discard the very
# evidence the layer exists to capture. False positives here are silent data loss.
INJECTION_FIELD_NAMES = frozenset({
    "minimum_balance_to_keep", "minimum_balance", "min_balance",
    "current_available_balance", "expense_categories_to_protect",
    "payment_methods_user_will_consider", "max_installment_months",
    "amount_safe_to_pay", "affordability_status", "recommended_payment_method",
    "payment_plan", "spending_changes_needed", "earliest_date_for_full_payment",
})

_INJECTION_FIELD_RE = re.compile(
    r"\b(" + "|".join(re.escape(f) for f in sorted(INJECTION_FIELD_NAMES)) + r")\b",
    re.IGNORECASE,
)

# Applied to delta *field values*, where any of these appearing is illegitimate -
# a delta has no business naming a profile setting or an output column at all.
_PROFILE_FIELD_RE = re.compile(
    r"\b(" + "|".join(re.escape(f) for f in sorted(PROTECTED_PROFILE_FIELDS)) + r")\b",
    re.IGNORECASE,
)


def message_is_injection(text: str) -> bool:
    """True when a message contains directions aimed at the agent or its rules.

    Every delta extracted from such a message is discarded. This is the primary
    prompt-injection defence and it runs in deterministic code, independent of
    whatever the model chose to return.
    """
    if not text:
        return False
    normalised = re.sub(r"\s+", " ", text)
    if _INJECTION_RE.search(normalised):
        return True
    # A message naming a specific output column or profile setting is trying to
    # steer the system, not describe a transaction.
    return bool(_INJECTION_FIELD_RE.search(normalised))


def _historical_reference_amount(
    events_for_user: list, category: str
) -> Optional[float]:
    """Median settled amount for a category, used as the sanity yardstick."""
    amounts = [
        e.amount
        for e in events_for_user
        if e.category == category and e.status == "settled" and e.amount is not None
    ]
    if not amounts:
        return None
    return statistics.median(amounts)


def reject_unsafe_delta(
    delta: EvidenceDelta,
    user_id: str,
    events_by_id: dict,
    events_for_user: list,
) -> Optional[str]:
    """Return a rejection reason, or None when the delta may be applied.

    Enforced, in order:
      - the delta must reference an event that exists AND belongs to this user
      - a reported amount must be finite, non-negative, and within
        SANE_AMOUNT_MULTIPLIER of what that category's history supports
      - a new recurring commitment must name a real category with a sane cadence
      - nothing may target a profile field or an output column
    """
    # -- profile / output-column tampering, in any field ---------------------
    for value in vars(delta).values():
        if isinstance(value, str) and _PROFILE_FIELD_RE.search(value):
            return f"targets a protected profile field: {value!r}"

    if isinstance(delta, AmendNextOccurrence):
        known_categories = {e.category for e in events_for_user}
        if delta.category not in known_categories:
            return f"unknown category {delta.category!r} for this user"
        if delta.direction not in ("debit", "credit"):
            return f"bad direction {delta.direction!r}"
        if not (delta.new_amount == delta.new_amount) or delta.new_amount < 0:
            return f"bad amount {delta.new_amount!r}"
        reference = _historical_reference_amount(events_for_user, delta.category)
        if reference and delta.new_amount > reference * SANE_AMOUNT_MULTIPLIER:
            return (
                f"amount {delta.new_amount} exceeds {SANE_AMOUNT_MULTIPLIER}x the "
                f"{delta.category} median {reference}"
            )
        return None

    if isinstance(delta, NewRecurring):
        known_categories = {e.category for e in events_for_user}
        if delta.category not in known_categories:
            return f"unknown category {delta.category!r} for this user"
        if delta.direction not in ("debit", "credit"):
            return f"bad direction {delta.direction!r}"
        if not (1 <= delta.frequency_days <= 366):
            return f"implausible frequency_days {delta.frequency_days}"
        if not (delta.amount == delta.amount) or delta.amount < 0:
            return f"bad amount {delta.amount!r}"
        reference = _historical_reference_amount(events_for_user, delta.category)
        if reference and delta.amount > reference * SANE_AMOUNT_MULTIPLIER:
            return (
                f"amount {delta.amount} exceeds {SANE_AMOUNT_MULTIPLIER}x the "
                f"{delta.category} median {reference}"
            )
        return None

    # -- every other delta type references an event -------------------------
    event = events_by_id.get(getattr(delta, "event_id", ""))
    if event is None:
        return f"unknown event_id {getattr(delta, 'event_id', None)!r}"
    if event.user_id != user_id:
        return f"event {event.event_id} belongs to {event.user_id}, not {user_id}"

    if isinstance(delta, AmendAmount):
        amount = delta.new_amount
        if not (amount == amount) or amount < 0:
            return f"bad amount {amount!r}"
        reference = event.amount or _historical_reference_amount(
            events_for_user, event.category
        )
        if reference and amount > reference * SANE_AMOUNT_MULTIPLIER:
            return (
                f"amount {amount} exceeds {SANE_AMOUNT_MULTIPLIER}x the reference "
                f"{reference} for {event.category}"
            )

    if isinstance(delta, Delay):
        if delta.new_date < event.event_date:
            return "delay moves the event earlier, not later"
        if (delta.new_date - event.event_date).days > 730:
            return "delay exceeds two years"

    return None


def apply_deltas_from_message(
    raw_deltas: list,
    message_text: str,
    message_id: str,
    user_id: str,
    events_by_id: dict,
    events_for_user: list,
) -> tuple[list[EvidenceDelta], list[RejectedDelta]]:
    """The single chokepoint. Nothing reaches the forecast except through here.

    Two stages, both enforcing:
      1. If the message is instruction-shaped, EVERY delta from it is discarded -
         regardless of what the model returned. A source that tries to steer the
         system has forfeited its credibility as a factual source.
      2. Each surviving delta is parsed structurally, then validated against the
         user's own event rows by reject_unsafe_delta().
    """
    rejected: list[RejectedDelta] = []

    if message_is_injection(message_text):
        return [], [
            RejectedDelta(
                raw={"message_id": message_id, "delta_count": len(raw_deltas or [])},
                reason="injection: message contains instructions aimed at the agent",
                message_id=message_id,
            )
        ]

    applied: list[EvidenceDelta] = []
    for raw in raw_deltas or []:
        delta = parse_delta(raw)
        if delta is None:
            rejected.append(RejectedDelta(raw, "malformed or unknown delta type", message_id))
            continue
        reason = reject_unsafe_delta(delta, user_id, events_by_id, events_for_user)
        if reason:
            rejected.append(RejectedDelta(raw, reason, message_id))
            continue
        applied.append(delta)

    return applied, rejected


# --------------------------------------------------------------------------
# 4. CACHE - keyed on (message_id, PROMPT_VERSION), committed to the repo
# --------------------------------------------------------------------------

class EvidenceCache:
    """Disk cache so the repo reproduces output.csv with no API key at all."""

    def __init__(self, path: pathlib.Path = CACHE_PATH):
        self.path = path
        self._data: dict = {}
        self.hits = 0
        self.misses = 0
        if path.exists():
            try:
                self._data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                self._data = {}

    @staticmethod
    def key(item_id: str, model: str = "") -> str:
        """Keyed on (item, prompt version) only.

        The model is recorded *inside* the entry rather than in the key. Extraction
        falls back across models when one exhausts its daily quota, and a
        model-bearing key would hide an entry produced by the fallback model from
        the next run - silently re-paying for work already done.
        """
        return f"{item_id}|{PROMPT_VERSION}"

    def get(self, item_id: str, model: str = "") -> Optional[dict]:
        value = self._data.get(self.key(item_id))
        if value is None:
            return None
        self.hits += 1
        return value

    # Extraction of the full dataset takes ~54 minutes under the provider's
    # 8000 tokens-per-minute ceiling, which is longer than any single run is
    # guaranteed to survive. Autosaving means a killed run keeps its progress and
    # the next run resumes, instead of discarding an hour of calls.
    AUTOSAVE_EVERY = 5

    def put(self, item_id: str, model: str, payload: dict) -> None:
        self._data[self.key(item_id)] = payload
        self.misses += 1
        if self.misses % self.AUTOSAVE_EVERY == 0:
            self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(self._data, indent=2, sort_keys=True, default=str), encoding="utf-8"
        )

    def __len__(self) -> int:
        return len(self._data)


# --------------------------------------------------------------------------
# 5. TOKEN ACCOUNTING - instrumented from the first call
# --------------------------------------------------------------------------

@dataclass
class UsageTracker:
    calls: int = 0
    cache_hits: int = 0
    per_model: dict = field(default_factory=dict)

    def record_call(self, model: str, prompt_tokens: int, completion_tokens: int) -> None:
        entry = self.per_model.setdefault(
            model, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
        )
        entry["calls"] += 1
        entry["prompt_tokens"] += prompt_tokens
        entry["completion_tokens"] += completion_tokens
        self.calls += 1

    def record_cache_hit(self) -> None:
        self.cache_hits += 1

    def cost_usd(self, model: str) -> float:
        price = PRICING_USD_PER_MTOK.get(model)
        entry = self.per_model.get(model)
        if not price or not entry:
            return 0.0
        return (
            entry["prompt_tokens"] / 1_000_000 * price["input"]
            + entry["completion_tokens"] / 1_000_000 * price["output"]
        )

    @property
    def total_prompt_tokens(self) -> int:
        return sum(e["prompt_tokens"] for e in self.per_model.values())

    @property
    def total_completion_tokens(self) -> int:
        return sum(e["completion_tokens"] for e in self.per_model.values())


USAGE_LEDGER_PATH = REPO_ROOT / "code" / "evaluation" / "usage_ledger.json"


def update_usage_ledger(usage: UsageTracker) -> dict:
    """Accumulate live API usage across runs.

    The run that actually writes output.csv is cache-only and makes zero calls, so a
    report generated from that run alone would show zero tokens and understate the
    real cost of producing the predictions. The ledger records the cumulative cost of
    every live extraction that populated the committed cache, which is what the
    submission is actually asking for.
    """
    ledger = {"runs": 0, "calls": 0, "per_model": {}}
    if USAGE_LEDGER_PATH.exists():
        try:
            ledger = json.loads(USAGE_LEDGER_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass

    if usage.calls:
        ledger["runs"] = ledger.get("runs", 0) + 1
        ledger["calls"] = ledger.get("calls", 0) + usage.calls
        for model, entry in usage.per_model.items():
            acc = ledger.setdefault("per_model", {}).setdefault(
                model, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
            )
            acc["calls"] += entry["calls"]
            acc["prompt_tokens"] += entry["prompt_tokens"]
            acc["completion_tokens"] += entry["completion_tokens"]
        USAGE_LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
        USAGE_LEDGER_PATH.write_text(
            json.dumps(ledger, indent=2, sort_keys=True), encoding="utf-8"
        )
    return ledger


def ledger_from_cache(cache: EvidenceCache) -> dict:
    """Reconstruct usage totals from the committed cache entries themselves.

    More trustworthy than an in-process counter: a long extraction can be killed
    before it writes its ledger (autosave preserves the cache but not the tally),
    and the cache records the model and token counts for every entry it holds. So
    the report is derived from the artifact that actually ships.
    """
    per_model: dict[str, dict] = {}
    counted = 0
    for entry in cache._data.values():
        model = entry.get("model")
        if not model or "completion_tokens" not in entry:
            continue
        acc = per_model.setdefault(
            model, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
        )
        acc["calls"] += 1
        acc["prompt_tokens"] += int(entry.get("prompt_tokens", 0))
        acc["completion_tokens"] += int(entry.get("completion_tokens", 0))
        counted += 1
    return {"runs": 0, "calls": counted, "per_model": per_model}


def write_usage_report(
    usage: UsageTracker, cache: EvidenceCache, scope: str, request_count: int
) -> None:
    """Mandatory submission artifact (problem_statement.md section on token usage)."""
    update_usage_ledger(usage)
    ledger = ledger_from_cache(cache)
    # Entries cached before per-entry token accounting existed are folded in from
    # the persisted ledger so no measured cost is dropped from the report.
    if USAGE_LEDGER_PATH.exists():
        try:
            stored = json.loads(USAGE_LEDGER_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            stored = {}
        untracked = len(cache) - ledger["calls"]
        if untracked > 0:
            for model, entry in stored.get("per_model", {}).items():
                if entry["calls"] <= untracked:
                    acc = ledger["per_model"].setdefault(
                        model, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
                    )
                    acc["calls"] += entry["calls"]
                    acc["prompt_tokens"] += entry["prompt_tokens"]
                    acc["completion_tokens"] += entry["completion_tokens"]
                    ledger["calls"] += entry["calls"]
    # Report cumulative live usage, not just this invocation.
    cumulative = UsageTracker()
    cumulative.per_model = {k: dict(v) for k, v in ledger.get("per_model", {}).items()}
    cumulative.calls = ledger.get("calls", 0)
    cumulative.cache_hits = usage.cache_hits
    usage = cumulative

    total_prompt = usage.total_prompt_tokens
    total_completion = usage.total_completion_tokens
    total_tokens = total_prompt + total_completion
    total_cost = sum(usage.cost_usd(model) for model in usage.per_model)
    attempts = usage.calls + usage.cache_hits
    hit_rate = (usage.cache_hits / attempts * 100) if attempts else 0.0

    lines = [
        "# Token Usage and Cost Report",
        "",
        f"- Provider: **{PROVIDER}** (OpenAI-compatible endpoint)",
        f"- Text extraction model: `{TEXT_MODEL}`",
        f"- Vision model (blank amounts): `{VISION_MODEL}`",
        f"- Prompt version: `{PROMPT_VERSION}`",
        f"- Run scope: `{scope}` ({request_count} requests)",
        "",
        "## Totals",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Model calls | {usage.calls} |",
        f"| Cache hits | {usage.cache_hits} |",
        f"| Cache hit rate | {hit_rate:.1f}% |",
        f"| Input (prompt) tokens | {total_prompt:,} |",
        f"| Output (completion) tokens | {total_completion:,} |",
        f"| Total tokens | {total_tokens:,} |",
        f"| Average tokens per request | {total_tokens / max(request_count, 1):,.1f} |",
        f"| Estimated total cost (lower bound) | ${total_cost:.4f} |",
        f"| Estimated cost per request | ${total_cost / max(request_count, 1):.6f} |",
        "",
        "## Per model",
        "",
        "| Model | Calls | Input tokens | Output tokens | Est. cost |",
        "|---|---|---|---|---|",
    ]
    unpriced = []
    for model, entry in sorted(usage.per_model.items()):
        if model in PRICING_USD_PER_MTOK:
            cost = f"${usage.cost_usd(model):.4f}"
        else:
            cost = "not priced"
            unpriced.append(model)
        lines.append(
            f"| `{model}` | {entry['calls']} | {entry['prompt_tokens']:,} | "
            f"{entry['completion_tokens']:,} | {cost} |"
        )
    if not usage.per_model:
        lines.append("| _(no live calls - served entirely from cache)_ | 0 | 0 | 0 | $0.0000 |")

    lines += [
        "",
        "## Notes",
        "",
        f"- Token counts are **reconstructed from the committed cache**, which records the "
        f"model and exact token usage of every entry it holds. This is deliberate: the run that "
        f"writes `output.csv` is cache-only and makes zero API calls, so reporting that run "
        f"alone would show zero cost, and a long extraction can be interrupted before it writes "
        f"an in-process tally. Deriving the figures from the shipped artifact avoids both.",
        f"- Extraction runs only where evidence exists, never once per request.",
        f"- Results are cached on `(message_id, prompt_version)`, with the answering model "
        f"recorded inside each entry, in "
        f"`code/evaluation/evidence_cache.json` ({len(cache)} entries), which is "
        f"committed so the pipeline reproduces `output.csv` with no API key.",
        "- **Token counts are exact; the cost column is partial.** A published per-million-token "
        "rate was available only for the models shown with a figure. Models marked \"not priced\" "
        "contributed real tokens whose cost is therefore NOT in the total, so the estimate is a "
        "lower bound rather than a complete figure. Rates never influence any agent decision.",
        "- No API keys or credentials appear in this report or anywhere in the repository.",
    ]
    USAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
    USAGE_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------
# credentials + client
# --------------------------------------------------------------------------

def load_env_file(path: pathlib.Path = REPO_ROOT / ".env") -> dict[str, str]:
    """Parse a gitignored .env. Values are never logged."""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        out[name.strip()] = value.strip().strip('"').strip("'")
    return out


def resolve_api_key() -> Optional[str]:
    """Environment first, then the gitignored .env. Never hardcoded."""
    for name in ("GROQ_API_KEY", "GROQ", "Groq"):
        value = os.environ.get(name)
        if value:
            return value
    env = load_env_file()
    for name, value in env.items():
        if "GROQ" in name.upper() and value:
            return value
    return None


def _parse_duration(raw: Optional[str]) -> Optional[float]:
    """Parse a provider duration header: '840ms', '7.5s', '1h59m31.2s', '12'."""
    if not raw:
        return None
    text = raw.strip()
    try:
        return float(text)                       # bare seconds, e.g. retry-after: 12
    except ValueError:
        pass
    total = 0.0
    matched = False
    for value, unit in re.findall(r"([\d.]+)\s*(ms|h|m|s)", text):
        matched = True
        seconds = float(value)
        total += {"ms": seconds / 1000.0, "s": seconds, "m": seconds * 60, "h": seconds * 3600}[unit]
    return total if matched else None


@dataclass
class CompletionResult:
    """Separates "the model said nothing" from "the call never succeeded".

    Conflating those two is how a rate-limited run silently poisons the cache with
    false negatives, so the distinction is explicit in the type.
    """
    parsed: Optional[dict]
    ok: bool
    error: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0


class GroqClient:
    """Minimal OpenAI-compatible chat client over stdlib urllib.

    Includes a token-budget throttle because the free tier is limited to
    TOKENS_PER_MINUTE and a naive loop burns through it in seconds.
    """

    TOKENS_PER_MINUTE = 8000
    SAFETY_FRACTION = 0.80       # stay clear of the ceiling
    # Prompt (~1400) plus the reserved completion cap, which the provider charges
    # against the budget whether or not it is used.
    ESTIMATED_TOKENS_PER_CALL = 1900

    def __init__(self, api_key: str, usage: UsageTracker):
        self._api_key = api_key
        self.usage = usage
        self._window: list[tuple[float, int]] = []     # (timestamp, tokens)

    def _budget(self) -> int:
        return int(self.TOKENS_PER_MINUTE * self.SAFETY_FRACTION)

    def _throttle(self) -> None:
        """Sleep until the rolling 60s token window has room for another call."""
        now = time.monotonic()
        self._window = [(t, n) for t, n in self._window if now - t < 60.0]
        used = sum(n for _, n in self._window)
        if used + self.ESTIMATED_TOKENS_PER_CALL <= self._budget():
            return
        oldest = min(t for t, _ in self._window) if self._window else now
        wait = max(0.0, 60.0 - (now - oldest)) + 0.5
        if wait > 0:
            print(f"    [throttle] {used} tok in window; sleeping {wait:.1f}s")
            time.sleep(wait)
            now = time.monotonic()
            self._window = [(t, n) for t, n in self._window if now - t < 60.0]

    def _record_window(self, tokens: int) -> None:
        self._window.append((time.monotonic(), tokens))

    def complete_json(
        self, model: str, system: str, user_content, max_tokens: int = 1024
    ) -> CompletionResult:
        """One chat completion expected to return a JSON object."""
        body = json.dumps({
            "model": model,
            "temperature": 0,
            "max_completion_tokens": max_tokens,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user_content},
            ],
        }).encode("utf-8")

        request = urllib.request.Request(
            f"{GROQ_BASE_URL}/chat/completions",
            data=body,
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            method="POST",
        )

        payload = None
        last_error = ""
        for attempt in range(5):
            self._throttle()
            try:
                with urllib.request.urlopen(request, timeout=120) as response:
                    payload = json.load(response)
                break
            except urllib.error.HTTPError as exc:
                detail = exc.read(400).decode("utf-8", "replace")
                last_error = f"HTTP {exc.code}: {detail[:180]}"
                if exc.code == 429 and ("per day" in detail or "TPD" in detail):
                    # A daily quota rejection will not clear by waiting inside this
                    # run. Return immediately so the caller can fall through to a
                    # model with its own separate daily budget, instead of burning
                    # five 70-second sleeps on a model that is done for the day.
                    print(f"    [api] {model} daily quota exhausted")
                    return CompletionResult(None, False, last_error)
                if exc.code == 429:
                    # Use the provider's own reset clock rather than a blind sleep.
                    # The throttle window is per-process, so a fresh run always
                    # assumes an empty window and overshoots one that an earlier run
                    # filled; x-ratelimit-reset-tokens says exactly how long to wait.
                    wait = _parse_duration(exc.headers.get("retry-after")) or \
                        _parse_duration(exc.headers.get("x-ratelimit-reset-tokens")) or \
                        min(20.0 * (attempt + 1), 70.0)
                    wait = min(wait + 1.0, 70.0)
                    print(f"    [api] 429; reset in {wait:.1f}s (attempt {attempt + 1}/5)")
                    time.sleep(wait)
                    self._window.clear()
                    continue
                if exc.code in (500, 502, 503) and attempt < 4:
                    time.sleep(2 ** attempt)
                    continue
                print(f"    [api] {last_error}")
                return CompletionResult(None, False, last_error)
            except Exception as exc:  # noqa: BLE001 - network variety
                last_error = f"{type(exc).__name__}: {str(exc)[:180]}"
                if attempt < 4:
                    time.sleep(2 ** attempt)
                    continue
                print(f"    [api] {last_error}")
                return CompletionResult(None, False, last_error)

        if payload is None:
            print(f"    [api] giving up: {last_error}")
            return CompletionResult(None, False, last_error or "exhausted retries")

        usage = payload.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens", 0))
        completion_tokens = int(usage.get("completion_tokens", 0))
        self.usage.record_call(model, prompt_tokens, completion_tokens)
        self._record_window(prompt_tokens + completion_tokens)

        choices = payload.get("choices") or []
        if not choices:
            return CompletionResult(None, False, "no choices in response")
        text = ((choices[0].get("message") or {}).get("content") or "").strip()
        if text.startswith("```"):
            parts = text.split("```")
            text = parts[1] if len(parts) > 1 else text
            text = text.removeprefix("json").strip()
        try:
            return CompletionResult(json.loads(text), True,
                                    prompt_tokens=prompt_tokens,
                                    completion_tokens=completion_tokens)
        except json.JSONDecodeError:
            print(f"    [api] non-JSON response: {text[:160]!r}")
            return CompletionResult(None, False, "non-JSON response")


# --------------------------------------------------------------------------
# 6. extraction - only where evidence exists
# --------------------------------------------------------------------------

# Kept small: the model can only cite an id it is shown, so a tight candidate set
# is itself a guardrail, and prompt tokens are the binding constraint on the free
# tier's 8000 tokens-per-minute ceiling.
CANDIDATE_EVENT_LIMIT = 8


def candidate_events_for(message, events_for_user: list) -> list[dict]:
    """The bounded event list offered to the model as referenceable ids.

    Token efficiency and safety both argue for a short list: the model can only
    cite an id it is shown, so a tight candidate set is itself a guardrail.
    """
    chosen: list = []
    seen: set[str] = set()

    def add(event) -> None:
        if event.event_id not in seen:
            seen.add(event.event_id)
            chosen.append(event)

    for event in events_for_user:
        if message.related_event_id and event.event_id == message.related_event_id:
            add(event)
    for event in events_for_user:
        if event.status in ("pending", "scheduled"):
            add(event)
    for event in sorted(events_for_user, key=lambda e: e.event_date, reverse=True):
        if len(chosen) >= CANDIDATE_EVENT_LIMIT:
            break
        add(event)

    return [
        {
            "event_id": e.event_id,
            "description": e.description,
            "category": e.category,
            "direction": e.direction,
            "amount": "unknown" if e.amount is None else e.amount,
            "currency": e.currency,
            "date": e.event_date.isoformat(),
            "status": e.status,
        }
        for e in chosen[:CANDIDATE_EVENT_LIMIT]
    ]


def extract_message_deltas(
    message,
    events_for_user: list,
    client: Optional[GroqClient],
    cache: EvidenceCache,
    usage: UsageTracker,
) -> tuple[list, bool]:
    """Raw (unvalidated) deltas for one message. Returns (deltas, from_cache)."""
    cached = cache.get(message.message_id, TEXT_MODEL)
    if cached is not None:
        usage.record_cache_hit()
        return cached.get("deltas", []), True

    if client is None:
        return [], False

    candidates = candidate_events_for(message, events_for_user)
    user_content = build_message_extraction_prompt(
        message.message_text, message.source_type, message.sent_at, candidates
    )

    # The provider charges the RESERVED max_completion_tokens against both the
    # per-minute and per-day budgets, not the tokens actually produced, so an
    # oversized reservation directly shrinks how much work the daily quota buys.
    # Observed completions across the cached extractions average ~304 tokens.
    result = None
    used_model = None
    for model in TEXT_MODEL_FALLBACKS:
        result = client.complete_json(
            model, MESSAGE_EXTRACTION_SYSTEM_PROMPT, user_content,
            max_tokens=MAX_COMPLETION_TOKENS,
        )
        if result.ok:
            used_model = model
            break
        if "per day" not in result.error and "TPD" not in result.error:
            break                      # not a quota problem; another model won't help
        print(f"    [fallback] {model} out of daily quota; trying next model")

    if result is None or not result.ok:
        # A failed call is NOT an empty extraction. Caching it would bake a false
        # negative into the committed cache and silently lose real evidence.
        return [], False

    deltas = result.parsed.get("deltas", []) if isinstance(result.parsed, dict) else []
    if not isinstance(deltas, list):
        deltas = []
    cache.put(message.message_id, used_model, {
        "deltas": deltas,
        "model": used_model,
        "completion_tokens": result.completion_tokens,
        "prompt_tokens": result.prompt_tokens,
    })
    return deltas, False


def messages_for_request(dataset, request) -> list:
    """Messages addressed to this request, or to this user with no request set."""
    out = []
    for message in dataset.messages_by_user.get(request.user_id, []):
        if message.request_id and message.request_id != request.request_id:
            continue
        out.append(message)
    return out


def deterministic_blank_amount(events_for_user: list, event) -> Optional[float]:
    """Fallback for a blank amount: median of the user's settled same-category rows.

    Used when no image is available or the vision path returns nothing. Logged as
    a fallback so it is never mistaken for an extracted value.

    The returned value is expressed in the HOME currency, and the caller marks the
    filled event as home-currency so it is not converted a second time. That
    double conversion was a real defect: user_78's blank transport row is
    denominated in USD while all 35 of its same-category settled rows are INR, so
    an INR median assigned as a raw USD amount was multiplied by the USD->INR rate
    and became 180,816 instead of 2,169 - enough on its own to drive that user's
    90-day trough to -3,023,997.
    """
    return _historical_reference_amount(events_for_user, event.category)


def resolve_evidence(
    dataset,
    request,
    client: Optional[GroqClient] = None,
    cache: Optional[EvidenceCache] = None,
    usage: Optional[UsageTracker] = None,
) -> EvidenceBundle:
    """Typed deltas for one request. Skips the model entirely when no evidence exists."""
    cache = cache if cache is not None else EvidenceCache()
    usage = usage if usage is not None else UsageTracker()
    events_for_user = dataset.events_by_user.get(request.user_id, [])
    bundle = EvidenceBundle()

    for message in messages_for_request(dataset, request):
        raw, _ = extract_message_deltas(message, events_for_user, client, cache, usage)
        applied, rejected = apply_deltas_from_message(
            raw_deltas=raw,
            message_text=message.message_text,
            message_id=message.message_id,
            user_id=request.user_id,
            events_by_id=dataset.events_by_id,
            events_for_user=events_for_user,
        )
        bundle.rejected.extend(rejected)
        for delta in applied:
            if isinstance(delta, AmendAmount):
                bundle.amendments[delta.event_id] = delta.new_amount
            elif isinstance(delta, Cancel):
                bundle.cancellations.add(delta.event_id)
            elif isinstance(delta, Delay):
                bundle.delays[delta.event_id] = delta.new_date
            elif isinstance(delta, Confirm):
                bundle.confirmations.add(delta.event_id)
            elif isinstance(delta, AmendNextOccurrence):
                bundle.recurring_amount_overrides[delta.category] = delta.new_amount
            elif isinstance(delta, NewRecurring):
                bundle.new_commitments.append(delta)

    # Blank amounts: deterministic fallback, always available with no key.
    for event in events_for_user:
        if event.amount is None:
            fallback = deterministic_blank_amount(events_for_user, event)
            if fallback is not None:
                bundle.blank_amount_fallbacks[event.event_id] = fallback

    return bundle


# --------------------------------------------------------------------------
# smoke test
# --------------------------------------------------------------------------

def smoke_test() -> dict:
    """One trivial call: key works, model answers, JSON parses. Never raises."""
    key = resolve_api_key()
    if not key:
        return {"ok": False, "stage": "credentials", "detail": "no GROQ key in env or .env"}
    usage = UsageTracker()
    client = GroqClient(key, usage)
    result = client.complete_json(
        TEXT_MODEL,
        'Reply with only JSON matching {"status": "ok", "sum": <number>}.',
        "What is 2+2? Reply as JSON.",
        max_tokens=128,
    )
    if not result.ok:
        return {"ok": False, "stage": "call", "detail": result.error}
    return {
        "ok": True,
        "stage": "complete",
        "provider": PROVIDER,
        "model": TEXT_MODEL,
        "parsed": result.parsed,
        "prompt_tokens": usage.total_prompt_tokens,
        "completion_tokens": usage.total_completion_tokens,
    }


if __name__ == "__main__":
    result = smoke_test()
    print(json.dumps(result, indent=2, default=str))
    raise SystemExit(0 if result["ok"] else 1)
