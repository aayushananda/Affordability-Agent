"""Entry point for the Buy or Wait? agent.

    python3 code/main.py                          # write output.csv for all requests
    python3 code/main.py --explain user_13 2024-03-07
    python3 code/main.py --distribution           # status/method counts, no write

Pipeline, in the order every request flows through it:

    loaders          read dataset/ into typed records
    financial_state  normalise currency, classify cash relevance
    recurrence       detect recurring income/expense series
    forecast         project 90 days, find the trough
    evidence         messages + images -> typed deltas      (Phase 4, stubbed)
    planner          choose status / method / plan
    validators       report ERROR and WARN
    -> output.csv

output.csv is ALWAYS written. Validation reports; it never gates the submission,
because one bad row out of 250 must never leave nothing to submit. ERROR findings
are printed in full and the process exits non-zero so CI still fails loudly.
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from evidence import EvidenceCache, resolve_evidence  # noqa: E402
from financial_state import Dataset  # noqa: E402
from forecast import build_forecast, explain as explain_forecast  # noqa: E402
from loaders import OUTPUT_COLUMNS, REPO_ROOT, load_requests, parse_date  # noqa: E402
from planner import Prediction, plan_request  # noqa: E402
from validators import summarise, validate_output_rows, validate_prediction  # noqa: E402

OUTPUT_PATH = REPO_ROOT / "output.csv"


def run_all(dataset: Dataset, requests, use_evidence: bool = True) -> tuple[list[Prediction], list]:
    predictions: list[Prediction] = []
    findings = []
    cache = EvidenceCache() if use_evidence else None
    for request in requests:
        evidence = None
        if use_evidence:
            # Cache-only by design: writing output.csv never makes a live API call,
            # so the file is reproducible from the committed cache with no key.
            evidence = resolve_evidence(dataset, request, client=None, cache=cache)
        forecast = build_forecast(
            dataset, request.user_id, request.request_date, evidence=evidence
        )
        options = dataset.payment_options.get(request.request_id, [])
        prediction = plan_request(
            request=request,
            profile=dataset.profiles[request.user_id],
            forecast=forecast,
            options=options,
            events_by_id=dataset.events_by_id,
        )
        predictions.append(prediction)
        findings.extend(validate_prediction(prediction, request, options))
    return predictions, findings


def print_distribution(predictions: list[Prediction]) -> None:
    counts = Counter((p.affordability_status, p.recommended_payment_method) for p in predictions)
    total = len(predictions)
    print(f"\n(affordability_status, recommended_payment_method) across {total} requests")
    print("-" * 70)
    for (status, method), count in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"  {status:<24}{method:<20}{count:>5}  {count / total:>6.1%}")
    print("-" * 70)


def report_findings(findings: list) -> tuple[int, int]:
    errors, warnings = summarise(findings)
    for finding in findings:
        if finding.severity == "ERROR":
            print(finding)
    if warnings:
        top = Counter(f.message.split("(")[0].strip() for f in findings if f.severity == "WARN")
        print(f"\ntop WARN messages ({warnings} total):")
        for message, count in top.most_common(3):
            print(f"  {count:>4}x  {message}")
    return errors, warnings


def main() -> None:
    parser = argparse.ArgumentParser(description="Buy or Wait? agent")
    parser.add_argument("--explain", nargs=2, metavar=("USER_ID", "DATE"))
    parser.add_argument("--all-days", action="store_true")
    parser.add_argument("--distribution", action="store_true", help="print counts, do not write")
    parser.add_argument(
        "--no-evidence",
        action="store_true",
        help="deterministic core only, skipping the Phase 4 evidence layer",
    )
    args = parser.parse_args()

    dataset = Dataset.load()

    if args.explain:
        user_id, as_of = args.explain
        forecast = build_forecast(dataset, user_id, parse_date(as_of))
        print(explain_forecast(forecast, only_flow_days=not args.all_days))
        return

    requests = load_requests()
    use_evidence = not args.no_evidence
    print(f"evidence layer: {'ON (from committed cache)' if use_evidence else 'OFF'}")
    predictions, findings = run_all(dataset, requests, use_evidence=use_evidence)
    rows = [p.as_row() for p in predictions]
    findings.extend(validate_output_rows(rows, requests))

    if args.distribution:
        errors, warnings = report_findings(findings)
        print_distribution(predictions)
        print(f"\nvalidation: {errors} ERROR, {warnings} WARN (nothing written)")
        return

    with open(OUTPUT_PATH, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=OUTPUT_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    errors, warnings = report_findings(findings)
    print_distribution(predictions)
    print(f"\nwrote {len(rows)} rows to {OUTPUT_PATH}")
    print(f"validation: {errors} ERROR, {warnings} WARN")
    if errors:
        print("output.csv was written anyway; fix the ERROR rows before submitting.")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
