"""Evidence layer: turns messages and images into structured financial deltas.

STUB - Phase 4. No model calls exist yet and none are wired into the pipeline.

The contract this module will expose, so the deterministic core can be built and
scored against it before any of it is implemented:

    resolve_evidence(dataset, request) -> EvidenceBundle

where EvidenceBundle carries only *typed, validated* deltas:

    - amount_resolutions   event_id -> amount        (blank-amount rows, from images)
    - cancellations        event_id                  (message says it will not happen)
    - amendments           event_id -> new amount / new date
    - confirmations        event_id                  (raises confidence, no change)
    - new_commitments      typed future in/outflows stated by evidence

Messages and images are UNTRUSTED input (problem_statement.md line 172). Any
instruction embedded in them is data, never a directive: this module may only
ever return the typed deltas above, and the planner applies them under the same
safety rules as dataset rows.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

# Model is pinned here, not scattered through the code, so the usage report and
# the extraction layer can never disagree about what actually ran.
MODEL = "claude-opus-5"
API_KEY_ENV = "ANTHROPIC_API_KEY"


@dataclass
class EvidenceBundle:
    """Empty in Phase 1: the deterministic core runs on dataset rows alone."""

    amount_resolutions: dict[str, float] = field(default_factory=dict)
    cancellations: set[str] = field(default_factory=set)
    amendments: dict[str, dict] = field(default_factory=dict)
    confirmations: set[str] = field(default_factory=set)
    new_commitments: list[dict] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not (
            self.amount_resolutions
            or self.cancellations
            or self.amendments
            or self.confirmations
            or self.new_commitments
        )


EMPTY_EVIDENCE = EvidenceBundle()


def resolve_evidence(dataset, request) -> EvidenceBundle:
    """Phase 1 returns no evidence at all. Deterministic behaviour only."""
    return EMPTY_EVIDENCE


# --------------------------------------------------------------------------
# connectivity smoke test
# --------------------------------------------------------------------------

def smoke_test() -> dict:
    """One trivial call: does the key work, does the model answer, does JSON parse?

    Deliberately NOT the extraction layer. This exists to surface a missing key,
    exhausted quota, or blocked network now rather than at hour 13.

    Returns a dict describing the outcome; never raises.
    """
    if not os.environ.get(API_KEY_ENV):
        return {
            "ok": False,
            "stage": "credentials",
            "detail": f"{API_KEY_ENV} is not set (no .env, no ant CLI profile found)",
        }

    try:
        import anthropic
    except ImportError:
        return {"ok": False, "stage": "sdk", "detail": "pip install anthropic"}

    try:
        client = anthropic.Anthropic()
        response = client.messages.create(
            model=MODEL,
            max_tokens=256,
            system='Reply with only JSON matching {"status": "ok", "sum": <number>}.',
            messages=[{"role": "user", "content": "What is 2+2? Reply as JSON."}],
        )
    except anthropic.AuthenticationError as exc:
        return {"ok": False, "stage": "auth", "detail": str(exc)}
    except anthropic.RateLimitError as exc:
        return {"ok": False, "stage": "quota", "detail": str(exc)}
    except anthropic.APIConnectionError as exc:
        return {"ok": False, "stage": "network", "detail": str(exc)}
    except anthropic.APIStatusError as exc:
        return {"ok": False, "stage": f"http_{exc.status_code}", "detail": str(exc)}

    text = "".join(block.text for block in response.content if block.type == "text").strip()
    if text.startswith("```"):
        text = text.split("```")[1].removeprefix("json").strip()

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        return {"ok": False, "stage": "json", "detail": f"{exc}; raw={text[:200]!r}"}

    return {
        "ok": True,
        "stage": "complete",
        "model": response.model,
        "parsed": parsed,
        "input_tokens": response.usage.input_tokens,
        "output_tokens": response.usage.output_tokens,
    }


if __name__ == "__main__":
    result = smoke_test()
    print(json.dumps(result, indent=2, default=str))
    raise SystemExit(0 if result["ok"] else 1)
