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

from dataclasses import dataclass, field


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
