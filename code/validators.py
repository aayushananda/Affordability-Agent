"""Hard output guarantees checked before anything is written to output.csv.

Findings are split by authority, and the distinction is deliberate:

  ERROR - the rule is stated in problem_statement.md. Blocks the write.
  WARN  - the rule is inferred from the 25 published samples. Printed loudly,
          never blocks. An inferred rule must not be able to stop a submission.

Anything moved from WARN to ERROR should come with the spec line that justifies it.
"""

from __future__ import annotations

import re
from datetime import date
from typing import NamedTuple

from loaders import OUTPUT_COLUMNS, PaymentOption, Request
from planner import (
    AFFORDABILITY_STATUSES,
    PAYMENT_METHODS,
    Prediction,
    format_amount,
    installment_schedule,
)

PLAN_ENTRY = re.compile(r"^(\d{4}-\d{2}-\d{2}):(\d+(?:\.\d{1,2})?)$")
CHANGE_ENTRY = re.compile(r"^(?:stop:[A-Za-z0-9_]+|reduce_to:[A-Za-z0-9_]+:\d+(?:\.\d{1,2})?)$")
MONEY_TOLERANCE = 0.05


class Finding(NamedTuple):
    severity: str      # "ERROR" | "WARN"
    request_id: str
    message: str

    def __str__(self) -> str:
        return f"[{self.severity}] {self.request_id}: {self.message}"


def parse_plan(plan: str) -> list[tuple[date, float]]:
    if plan == "none":
        return []
    out = []
    for entry in plan.split("|"):
        match = PLAN_ENTRY.match(entry)
        if not match:
            raise ValueError(f"malformed plan entry {entry!r}")
        raw_date, raw_amount = match.groups()
        out.append(
            (date(int(raw_date[0:4]), int(raw_date[5:7]), int(raw_date[8:10])), float(raw_amount))
        )
    return out


def validate_prediction(
    prediction: Prediction,
    request: Request,
    options: list[PaymentOption],
) -> list[Finding]:
    findings: list[Finding] = []

    def error(message: str) -> None:
        findings.append(Finding("ERROR", prediction.request_id, message))

    def warn(message: str) -> None:
        findings.append(Finding("WARN", prediction.request_id, message))

    if prediction.request_id != request.request_id:
        error("request_id mismatch")

    # --- bounds and enums: spec-stated --------------------------------------
    if not (0 <= prediction.amount_safe_to_pay <= request.requested_amount + 1e-6):
        error(
            f"amount_safe_to_pay {prediction.amount_safe_to_pay} outside "
            f"[0, {request.requested_amount}]"
        )
    if prediction.affordability_status not in AFFORDABILITY_STATUSES:
        error(f"bad affordability_status {prediction.affordability_status!r}")
    if prediction.recommended_payment_method not in PAYMENT_METHODS:
        error(f"bad recommended_payment_method {prediction.recommended_payment_method!r}")

    # --- formatting: round-trip, not self-comparison ------------------------
    # Checking that format_amount strips trailing zeros would only test the
    # formatter against itself. What can actually break is value corruption, so
    # assert the rendered string parses back to the amount it came from.
    # Exact string agreement with the published samples is checked in
    # evaluation/score_samples.py, where the truth strings exist.
    row = prediction.as_row()
    if abs(float(row["amount_safe_to_pay"]) - round(prediction.amount_safe_to_pay, 2)) > 1e-9:
        error(
            f"amount_safe_to_pay renders as {row['amount_safe_to_pay']!r} but holds "
            f"{prediction.amount_safe_to_pay!r}"
        )

    try:
        payments = parse_plan(prediction.payment_plan)
    except ValueError as exc:
        error(str(exc))
        return findings

    # --- plan structure: spec-stated ----------------------------------------
    if payments != sorted(payments, key=lambda p: p[0]):
        error("payment_plan is not in chronological order")

    if prediction.affordability_status == "not_affordable":
        # Inferred: all 7 not_affordable samples leave this blank.
        if prediction.earliest_date_for_full_payment is not None:
            warn("not_affordable should leave earliest_date_for_full_payment empty")

    if prediction.affordability_status == "affordable_now":
        # Inferred phrasing of a spec sentence; kept as WARN so it cannot block.
        if prediction.earliest_date_for_full_payment != request.request_date:
            warn("affordable_now normally has earliest_date_for_full_payment == request_date")

    method = prediction.recommended_payment_method

    if method == "not_recommended" and prediction.payment_plan != "none":
        error("not_recommended must have payment_plan 'none'")

    if method in ("full_payment", "wait"):
        if len(payments) != 1:
            error(f"{method} must have exactly one payment")
        elif abs(payments[0][1] - request.requested_amount) > MONEY_TOLERANCE:
            error(f"{method} payment must equal requested_amount")

    if method == "partial_payment":
        if prediction.affordability_status != "affordable_with_plan":
            error("partial_payment requires affordable_with_plan")
        if not request.allows_partial_payment:
            error("partial_payment used where the request forbids it")
        if len(payments) != 2:
            error("partial_payment must have exactly two payments")
        else:
            if abs(sum(a for _, a in payments) - request.requested_amount) > MONEY_TOLERANCE:
                error("partial_payment payments must sum to requested_amount")
            if payments[0][0] != request.request_date:
                error("partial_payment first payment must fall on request_date")
            if request.desired_completion_date and payments[1][0] > request.desired_completion_date:
                error("partial_payment completes after desired_completion_date")
            # No check that payments[1][0] == earliest_date_for_full_payment: it is
            # set that way by construction, so the assertion could never fail.
            # Verified against request_19, where the two dates genuinely differ -
            # the remainder (10,840) is safe on 2024-09-04 while the full amount is
            # not safe until 2024-09-15, and truth uses 2024-09-15. The spec's
            # literal reading is correct; the remainder's own date is not used.

    if method == "installments":
        # Validate by identity, not by float equality on a rendered string.
        matched = next(
            (o for o in options if o.payment_option_id == prediction.payment_option_id), None
        )
        if matched is None:
            error(
                f"installment plan references unknown payment_option_id "
                f"{prediction.payment_option_id!r}"
            )
        else:
            expected = installment_schedule(matched)
            if [d for d, _ in expected] != [d for d, _ in payments]:
                error(f"installment dates do not match {matched.payment_option_id}")
            elif any(abs(a - b) > MONEY_TOLERANCE for (_, a), (_, b) in zip(expected, payments)):
                error(f"installment amounts do not match {matched.payment_option_id}")
            if abs(sum(a for _, a in payments) - matched.total_payable_amount) > MONEY_TOLERANCE:
                error(
                    f"installments sum {sum(a for _, a in payments):.2f} != "
                    f"total_payable_amount {matched.total_payable_amount:.2f}"
                )

    # --- spending changes: spec-stated --------------------------------------
    if prediction.spending_changes_needed != "none":
        entries = prediction.spending_changes_needed.split("|")
        if len(entries) > 3:
            error("more than three spending changes")
        targets = []
        for entry in entries:
            if not CHANGE_ENTRY.match(entry):
                error(f"malformed spending change {entry!r}")
                continue
            targets.append(entry.split(":")[1])
        if len(set(targets)) != len(targets):
            error("stop and reduce_to must reference different events")

    return findings


def validate_output_rows(rows: list[dict], requests: list[Request]) -> list[Finding]:
    """Whole-file checks: column order, row count, one row per request."""
    findings: list[Finding] = []

    expected_ids = [r.request_id for r in requests]
    actual_ids = [r["request_id"] for r in rows]

    if len(rows) != len(requests):
        findings.append(Finding("ERROR", "-", f"row count {len(rows)} != {len(requests)}"))
    if len(set(actual_ids)) != len(actual_ids):
        findings.append(Finding("ERROR", "-", "duplicate request_id in output"))
    missing = set(expected_ids) - set(actual_ids)
    if missing:
        findings.append(Finding("ERROR", "-", f"missing request_ids: {sorted(missing)[:5]}"))

    for row in rows:
        if list(row.keys()) != OUTPUT_COLUMNS:
            findings.append(Finding("ERROR", row.get("request_id", "-"), "column order wrong"))
            break

    for row in rows:
        for column in OUTPUT_COLUMNS:
            if column == "earliest_date_for_full_payment":
                continue
            if row[column] == "":
                findings.append(Finding("ERROR", row["request_id"], f"empty {column}"))

    return findings


def summarise(findings: list[Finding]) -> tuple[int, int]:
    errors = sum(1 for f in findings if f.severity == "ERROR")
    warnings = sum(1 for f in findings if f.severity == "WARN")
    return errors, warnings
