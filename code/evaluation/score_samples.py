"""Score the agent against the 25 solved rows of sample_requests.csv.

Run after every change:

    python3 code/evaluation/score_samples.py
    python3 code/evaluation/score_samples.py --predictor dummy
    python3 code/evaluation/score_samples.py --verbose

Two deliberate choices about how this measures:

1. The pass/fail flag for amount_safe_to_pay normalises by the TRUTH value, not by
   requested_amount. Normalising by requested_amount hides a large miss behind a
   large request - request_25 is a 41% error that reads as 0.0097. Both figures
   are displayed; only the truth-normalised one decides pass/fail.
2. The evidence-free subset is reported first. It is the only honest number while
   the Phase 4 evidence layer does not exist.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from evidence import EvidenceCache, resolve_evidence  # noqa: E402
from financial_state import Dataset  # noqa: E402
from forecast import build_forecast  # noqa: E402
from loaders import SolvedSample, load_solved_samples  # noqa: E402
from planner import Prediction, plan_request  # noqa: E402

CLOSE_TOLERANCE = 0.01
FIELDS = ("amount", "status", "method", "plan", "earliest", "explanation")


def dummy_predictions(dataset: Dataset, samples: list[SolvedSample]) -> dict[str, Prediction]:
    """Floor baseline: never pay anything. Proves the harness works end to end."""
    return {
        s.request_id: Prediction(
            request_id=s.request_id,
            amount_safe_to_pay=0.0,
            affordability_status="not_affordable",
            recommended_payment_method="not_recommended",
            payment_plan="none",
            earliest_date_for_full_payment=None,
            spending_changes_needed="none",
            decision_explanation="",
        )
        for s in samples
    }


def _predict(dataset: Dataset, samples: list[SolvedSample], use_evidence: bool) -> dict[str, Prediction]:
    """forecast -> planner, optionally with the evidence layer applied."""
    cache = EvidenceCache() if use_evidence else None
    out = {}
    for sample in samples:
        evidence = None
        if use_evidence:
            # Cache-only: scoring never makes a live call, so the number is stable.
            evidence = resolve_evidence(dataset, sample, client=None, cache=cache)
        forecast = build_forecast(dataset, sample.user_id, sample.request_date, evidence=evidence)
        out[sample.request_id] = plan_request(
            request=sample,
            profile=dataset.profiles[sample.user_id],
            forecast=forecast,
            options=dataset.payment_options.get(sample.request_id, []),
            events_by_id=dataset.events_by_id,
        )
    return out


def agent_predictions(dataset: Dataset, samples: list[SolvedSample]) -> dict[str, Prediction]:
    """Deterministic core only - the Phase 3 baseline."""
    return _predict(dataset, samples, use_evidence=False)


def agent_with_evidence_predictions(
    dataset: Dataset, samples: list[SolvedSample]
) -> dict[str, Prediction]:
    """Deterministic core plus the Phase 4 evidence layer."""
    return _predict(dataset, samples, use_evidence=True)


PREDICTORS = {
    "dummy": dummy_predictions,
    "agent": agent_predictions,
    "agent-evidence": agent_with_evidence_predictions,
}


def evidence_free_request_ids(dataset: Dataset, samples: list[SolvedSample]) -> set[str]:
    """Samples answerable from dataset rows alone, derived rather than hardcoded."""
    image_user_ids = {img.user_id for imgs in dataset.images_by_event.values() for img in imgs}
    out = set()
    for sample in samples:
        has_messages = bool(dataset.messages_by_user.get(sample.user_id))
        has_images = sample.user_id in image_user_ids
        has_blank = any(e.amount is None for e in dataset.events_by_user[sample.user_id])
        if not (has_messages or has_images or has_blank):
            out.add(sample.request_id)
    return out


def evaluate(sample: SolvedSample, prediction: Prediction) -> dict:
    gap = abs(prediction.amount_safe_to_pay - sample.amount_safe_to_pay)
    error_vs_requested = gap / max(abs(sample.requested_amount), 1.0)
    if abs(sample.amount_safe_to_pay) > 1e-9:
        error_vs_truth = gap / abs(sample.amount_safe_to_pay)
    else:
        error_vs_truth = 0.0 if gap < 1e-9 else 1.0
    return {
        "error_vs_requested": error_vs_requested,
        "error_vs_truth": error_vs_truth,
        # Truth-normalised decides pass/fail.
        "amount": error_vs_truth <= CLOSE_TOLERANCE,
        "amount_by_requested": error_vs_requested <= CLOSE_TOLERANCE,
        "status": prediction.affordability_status == sample.affordability_status,
        "method": prediction.recommended_payment_method == sample.recommended_payment_method,
        "plan": prediction.payment_plan == sample.payment_plan,
        "earliest": prediction.earliest_date_for_full_payment
        == sample.earliest_date_for_full_payment,
        "explanation": prediction.decision_explanation == sample.decision_explanation,
    }


def score(predictor_name: str = "agent", verbose: bool = False) -> None:
    dataset = Dataset.load()
    samples = load_solved_samples()
    predictions = PREDICTORS[predictor_name](dataset, samples)
    evidence_free = evidence_free_request_ids(dataset, samples)

    print(f"\npredictor: {predictor_name}   samples: {len(samples)}")
    print("=" * 118)
    print(
        f"{'request':<12}{'amt':>5}{'stat':>6}{'meth':>6}{'plan':>6}{'earl':>6}{'expl':>6}"
        f"{'err/truth':>12}{'err/req':>10}   evidence"
    )
    print("-" * 118)

    rows = []
    flipped = []
    for sample in samples:
        prediction = predictions[sample.request_id]
        result = evaluate(sample, prediction)
        rows.append((sample, prediction, result))
        if result["amount_by_requested"] and not result["amount"]:
            flipped.append((sample.request_id, result))
        cells = "".join(f"{'OK' if result[f] else '--':>6}" for f in FIELDS)
        print(
            f"{sample.request_id:<12}{cells[1:]}"
            f"{result['error_vs_truth']:>12.4f}{result['error_vs_requested']:>10.4f}   "
            f"{'' if sample.request_id in evidence_free else 'needs-evidence'}"
        )
        if verbose:
            if not result["plan"]:
                print(f"{'':<14}plan  got: {prediction.payment_plan}")
                print(f"{'':<14}plan want: {sample.payment_plan}")
            if not result["explanation"]:
                print(f"{'':<14}expl  got: {prediction.decision_explanation}")
                print(f"{'':<14}expl want: {sample.decision_explanation}")

    print("-" * 118)
    pure = [r for r in rows if r[0].request_id in evidence_free]
    _summarise("EVIDENCE-FREE SUBSET  (the honest number)", pure)
    _summarise("ALL SAMPLES", rows)
    _check_formatting(predictions)

    if flipped:
        print("\nFLIPPED to failing under truth-normalised scoring:")
        for request_id, result in flipped:
            print(
                f"  {request_id:<12}err/truth={result['error_vs_truth']:.4f}  "
                f"err/requested={result['error_vs_requested']:.4f}"
            )
    print()


def _check_formatting(predictions: dict[str, Prediction]) -> None:
    """Compare rendered strings against the raw sample CSV strings.

    Validating the formatter against itself proves nothing. This compares
    prediction.as_row() to the literal text in sample_requests.csv, so a
    convention drift (603.30 where truth writes 603.3) is caught for real. Only
    rows whose numeric value already matches are compared, otherwise a wrong
    number would be reported as a formatting fault.
    """
    import csv as _csv

    from loaders import DATASET_DIR

    with open(DATASET_DIR / "sample_requests.csv", newline="", encoding="utf-8") as handle:
        raw = {r["request_id"]: r for r in _csv.DictReader(handle)}

    mismatches = []
    for request_id, prediction in predictions.items():
        truth = raw[request_id]
        row = prediction.as_row()
        for column in ("amount_safe_to_pay", "payment_plan", "spending_changes_needed"):
            got, want = row[column], truth[column]
            if got == want:
                continue
            if column == "amount_safe_to_pay":
                try:
                    if abs(float(got) - float(want)) > 1e-9:
                        continue      # wrong value, not a formatting issue
                except ValueError:
                    pass
            elif got.replace(".00", "") == want.replace(".00", ""):
                pass
            else:
                continue
            mismatches.append((request_id, column, got, want))

    print(f"\nFORMAT CHECK vs sample_requests.csv strings: {len(mismatches)} mismatch(es)")
    for request_id, column, got, want in mismatches[:8]:
        print(f"  {request_id:<12}{column:<26}got={got!r} want={want!r}")


def _summarise(title: str, rows: list) -> None:
    if not rows:
        return
    total = len(rows)
    counts = {field: sum(1 for _, _, r in rows if r[field]) for field in FIELDS}
    by_requested = sum(1 for _, _, r in rows if r["amount_by_requested"])
    mean_truth = sum(r["error_vs_truth"] for _, _, r in rows) / total
    mean_requested = sum(r["error_vs_requested"] for _, _, r in rows) / total

    print(f"\n{title}  (n={total})")
    print(f"  mean rel err vs TRUTH value  : {mean_truth:.4f}   <-- primary")
    print(f"  mean rel err vs requested    : {mean_requested:.4f}")
    print(f"  amount within 1% of truth    : {counts['amount']}/{total}   <-- primary")
    print(f"  amount within 1% of requested: {by_requested}/{total}   (old, looser metric)")
    print(f"  affordability_status         : {counts['status']}/{total}")
    print(f"  recommended_payment_method   : {counts['method']}/{total}")
    print(f"  payment_plan                 : {counts['plan']}/{total}")
    print(f"  earliest_date_for_full_pay   : {counts['earliest']}/{total}")
    print(f"  decision_explanation         : {counts['explanation']}/{total}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--predictor", default="agent", choices=sorted(PREDICTORS))
    parser.add_argument("--verbose", action="store_true", help="show plan/explanation mismatches")
    args = parser.parse_args()
    score(args.predictor, verbose=args.verbose)


if __name__ == "__main__":
    main()
