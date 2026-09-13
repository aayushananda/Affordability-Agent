"""Plan selection: turns a forecast into a recommended payment plan.

Every eligible way of paying is built as a candidate, each candidate is tested
against the 90-day safety check, and the survivors are ranked by the six-level
ladder in problem_statement.md ("Choosing Between Safe Plans"). Nothing here
guesses: a method the user will not consider is never built, and an installment
plan is only ever a verbatim copy of a supplied payment option.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from itertools import combinations
from typing import Optional

from forecast import (
    Forecast,
    earliest_full_payment_date,
    trough_with_adjustments,
    trough_with_payments,
)
from loaders import FinancialEvent, FinancialProfile, PaymentOption, Request

AFFORDABILITY_STATUSES = (
    "affordable_now",
    "affordable_with_plan",
    "affordable_later",
    "not_affordable",
)

PAYMENT_METHODS = (
    "full_payment",
    "partial_payment",
    "installments",
    "wait",
    "not_recommended",
)

MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


# --------------------------------------------------------------------------
# formatting
#
# The amount columns use two different conventions in sample_requests.csv and
# both are reproduced exactly:
#   amount_safe_to_pay  strips trailing zeros   -> 603.3, 462, 17229139.2
#   payment_plan        keeps two decimals      -> 620.40, 996.60, 38016
# --------------------------------------------------------------------------

def format_amount(value: float) -> str:
    """amount_safe_to_pay: plain repr with trailing zeros stripped."""
    rounded = round(value, 2)
    if rounded == int(rounded):
        return str(int(rounded))
    return f"{rounded:.2f}".rstrip("0").rstrip(".")


def format_plan_amount(value: float) -> str:
    """payment_plan and reduce_to: two decimals unless the amount is whole."""
    rounded = round(value, 2)
    if rounded == int(rounded):
        return str(int(rounded))
    return f"{rounded:.2f}"


def format_money(currency: str, value: float) -> str:
    """Explanation prose: thousands separators, decimals only when needed."""
    rounded = round(value, 2)
    if rounded == int(rounded):
        return f"{currency} {int(rounded):,}"
    return f"{currency} {rounded:,.2f}"


def format_date_long(when: date) -> str:
    return f"{when.day} {MONTH_NAMES[when.month - 1]} {when.year}"


# --------------------------------------------------------------------------
# spending changes
#
# The column and the prose are generated separately and must never share a
# string: the column identifies events ("stop:event_476"), while the prose names
# them ("Stop the family streaming plan").
# --------------------------------------------------------------------------

@dataclass
class SpendingChange:
    action: str                       # "stop" | "reduce_to"
    event: FinancialEvent
    new_amount: Optional[float] = None
    series_reference: str = ""        # links the change to projected recurring flows

    @property
    def _event_number(self) -> int:
        digits = re.findall(r"\d+", self.event.event_id)
        return int(digits[-1]) if digits else 0

    @property
    def sort_key(self) -> tuple:
        """RENDER order inside one change set: stop first, then reduce_to.

        Matches request_21's column `stop:event_1815|reduce_to:event_1816:23.50`.
        """
        return (self.action == "reduce_to", self._event_number)

    @property
    def selection_key(self) -> tuple:
        """PREFERENCE between competing change sets: reduce_to before stop.

        The opposite of render order, and the two are genuinely different
        questions. request_11 has both a permitted stop (cloud_storage) and a
        permitted reduce (dining) available, either of which closes the gap, and
        truth chooses `reduce_to:event_989` - keeping the service at a lower
        amount rather than cancelling it outright. INFERRED from n=1; the spec
        says nothing about stop-versus-reduce preference.
        """
        return (self.action == "stop", self._event_number)

    def render(self) -> str:
        """spending_changes_needed column format."""
        if self.action == "stop":
            return f"stop:{self.event.event_id}"
        return f"reduce_to:{self.event.event_id}:{format_plan_amount(self.new_amount)}"

    def phrase(self, currency: str, capitalise: bool) -> str:
        """Prose fragment naming the event by its description.

        Only the leading character is lowered. Verified safe: all 164 distinct
        descriptions in financial_events.csv are sentence-case, none title-case,
        so this never produces "the family Streaming Plan".
        """
        name = self.event.description[0].lower() + self.event.description[1:]
        if self.action == "stop":
            text = f"stop the {name}"
        else:
            text = f"reduce the {name} to {format_money(currency, self.new_amount)}"
        return text[0].upper() + text[1:] if capitalise else text


def render_spending_changes(changes: list[SpendingChange]) -> str:
    return "|".join(change.render() for change in changes) if changes else "none"


def describe_spending_changes(changes: list[SpendingChange], currency: str) -> str:
    """"Stop X", or "Stop X and reduce Y to Z"."""
    if not changes:
        return ""
    parts = [change.phrase(currency, capitalise=(i == 0)) for i, change in enumerate(changes)]
    if len(parts) == 1:
        return parts[0]
    return ", ".join(parts[:-1]) + " and " + parts[-1]


# --------------------------------------------------------------------------
# records
# --------------------------------------------------------------------------

@dataclass
class Prediction:
    request_id: str
    amount_safe_to_pay: float
    affordability_status: str
    recommended_payment_method: str
    payment_plan: str
    earliest_date_for_full_payment: Optional[date]
    spending_changes_needed: str
    decision_explanation: str
    # Not a CSV column. Carried so validators can check an installment plan by
    # identity instead of re-deriving it through float equality on a rendered string.
    payment_option_id: Optional[str] = None

    def as_row(self) -> dict:
        return {
            "request_id": self.request_id,
            "amount_safe_to_pay": format_amount(self.amount_safe_to_pay),
            "affordability_status": self.affordability_status,
            "recommended_payment_method": self.recommended_payment_method,
            "payment_plan": self.payment_plan,
            "earliest_date_for_full_payment": (
                self.earliest_date_for_full_payment.isoformat()
                if self.earliest_date_for_full_payment
                else ""
            ),
            "spending_changes_needed": self.spending_changes_needed,
            "decision_explanation": self.decision_explanation,
        }


@dataclass
class CandidatePlan:
    method: str
    payments: list[tuple[date, float]]
    total_paid: float
    option: Optional[PaymentOption] = None
    spending_changes: list[SpendingChange] = field(default_factory=list)

    @property
    def status(self) -> str:
        """Attaching spending changes turns any plan into affordable_with_plan.

        Computed rather than stored so Phase 3 can attach changes to an existing
        candidate without reaching back into candidate construction.
        """
        if self.spending_changes:
            return "affordable_with_plan"
        if self.method == "full_payment":
            return "affordable_now"
        if self.method == "wait":
            return "affordable_later"
        return "affordable_with_plan"

    @property
    def start_date(self) -> date:
        return self.payments[0][0]

    @property
    def final_date(self) -> date:
        return self.payments[-1][0]

    @property
    def payment_count(self) -> int:
        return len(self.payments)

    def completes_by(self, deadline: Optional[date]) -> bool:
        return deadline is None or self.final_date <= deadline

    def render_plan(self) -> str:
        return "|".join(
            f"{when.isoformat()}:{format_plan_amount(amount)}" for when, amount in self.payments
        )


def installment_duration_months(option: PaymentOption) -> int:
    """Plan length in months. Every frequency in this dataset is 28-31 days."""
    frequency = option.payment_frequency_days or 30
    if 28 <= frequency <= 31:
        return option.number_of_payments
    return -(-option.number_of_payments * frequency // 30)


def installment_schedule(option: PaymentOption) -> list[tuple[date, float]]:
    """The option's own schedule, copied exactly. Never synthesised."""
    frequency = option.payment_frequency_days or 30
    return [
        (option.first_payment_date + timedelta(days=frequency * index), option.payment_amount)
        for index in range(option.number_of_payments)
    ]


# --------------------------------------------------------------------------
# candidate construction
# --------------------------------------------------------------------------

def build_candidates(
    request: Request,
    profile: FinancialProfile,
    options: list[PaymentOption],
    amount_safe_to_pay: float,
    earliest_full: Optional[date],
) -> list[CandidatePlan]:
    """Every plan the user would actually accept, before the safety check."""
    accepted = set(profile.payment_methods_user_will_consider)
    candidates: list[CandidatePlan] = []

    if "full_payment" in accepted and earliest_full == request.request_date:
        candidates.append(
            CandidatePlan(
                method="full_payment",
                payments=[(request.request_date, request.requested_amount)],
                total_paid=request.requested_amount,
            )
        )

    if "full_payment" in accepted and earliest_full and earliest_full > request.request_date:
        candidates.append(
            CandidatePlan(
                method="wait",
                payments=[(earliest_full, request.requested_amount)],
                total_paid=request.requested_amount,
            )
        )

    if "installments" in accepted and profile.max_installment_months is not None:
        for option in options:
            if option.payment_method != "installments":
                continue
            if installment_duration_months(option) > profile.max_installment_months:
                continue
            candidates.append(
                CandidatePlan(
                    method="installments",
                    payments=installment_schedule(option),
                    total_paid=option.total_payable_amount,
                    option=option,
                )
            )

    if (
        request.allows_partial_payment
        and "partial_payment" in accepted
        and 0 < amount_safe_to_pay < request.requested_amount
        and earliest_full is not None
        and request.desired_completion_date is not None
        and earliest_full <= request.desired_completion_date
    ):
        remainder = round(request.requested_amount - amount_safe_to_pay, 2)
        candidates.append(
            CandidatePlan(
                method="partial_payment",
                payments=[
                    (request.request_date, round(amount_safe_to_pay, 2)),
                    (earliest_full, remainder),
                ],
                total_paid=request.requested_amount,
            )
        )

    return candidates


def option_order(option: Optional[PaymentOption]) -> tuple:
    """Numeric ordering for the final tie-break: payment_option_9 < payment_option_10."""
    if option is None:
        return (0, "")
    digits = re.findall(r"\d+", option.payment_option_id)
    return (int(digits[-1]) if digits else 0, option.payment_option_id)


# --------------------------------------------------------------------------
# spending-change search
# --------------------------------------------------------------------------

MAX_SPENDING_CHANGES = 3


def available_spending_changes(
    forecast, profile: FinancialProfile, events_by_id: dict[str, FinancialEvent]
) -> list[SpendingChange]:
    """Changes the user has actually permitted, on projected recurring expenses.

    Three independent gates, all required:
      - the series is a recurring *expense* (debit)
      - its category is not in expense_categories_to_protect
      - the category appears in the willing-to-stop / willing-to-reduce list AND
        the event's own flexibility allows that action

    A `reduce_to` also needs `minimum_allowed_amount`, which is the target value
    exactly (confirmed on request_11 and request_21).
    """
    out: list[SpendingChange] = []
    for series in forecast.detection.series:
        if series.key.direction != "debit":
            continue
        category = series.key.category
        if category in profile.expense_categories_to_protect:
            continue
        event = events_by_id.get(series.representative_event_id)
        if event is None:
            continue
        reference = str(series.key)
        if category in profile.expense_categories_user_is_willing_to_stop and event.is_stoppable:
            out.append(SpendingChange("stop", event, None, reference))
        if (
            category in profile.expense_categories_user_is_willing_to_reduce
            and event.is_reducible
            and event.minimum_allowed_amount is not None
            and event.minimum_allowed_amount < series.amount
        ):
            out.append(
                SpendingChange("reduce_to", event, event.minimum_allowed_amount, reference)
            )
    return out


def _partition(changes: tuple[SpendingChange, ...]) -> tuple[frozenset[str], dict[str, float]]:
    stopped = frozenset(c.series_reference for c in changes if c.action == "stop")
    reduced = {c.series_reference: c.new_amount for c in changes if c.action == "reduce_to"}
    return stopped, {k: v for k, v in reduced.items() if k not in stopped}


def change_set_cost(forecast, changes: tuple[SpendingChange, ...]) -> float:
    """Total outflow removed across the forecast window by this change set.

    This is the disruption the user actually absorbs: cash they stop spending on
    things they wanted, summed over every projected occurrence in the window.
    """
    stopped, reduced = _partition(changes)
    total = 0.0
    for flow in forecast.flows:
        if flow.source != "recurring":
            continue
        if flow.reference in stopped:
            total += -flow.amount                                   # debits are negative
        elif flow.reference in reduced:
            total += max(0.0, -flow.amount - reduced[flow.reference])
    return total


def least_disruptive_change_set(
    forecast,
    payments: list[tuple[date, float]],
    options: list[SpendingChange],
) -> Optional[list[SpendingChange]]:
    """Permitted changes that make the schedule safe with the least disruption.

    Selection minimises the TOTAL AMOUNT of change, not the number of changes.
    Derived from all three published samples that carry changes:

      request_21  deficit 31.05. A single `shopping` reduce saves 76.78 and would
                  suffice, but truth chooses stop cloud_storage (11.00) + reduce
                  streaming (23.50) = 34.50, the smallest sufficient total - two
                  changes in preference to one larger one.
      request_11  the cheapest sufficient single change is the dining reduce, and
                  truth picks exactly that over the larger entertainment reduce.
      request_06  only one permitted change exists; trivially consistent.

    Ties break toward fewer changes, then reduce_to before stop, then lower event id.
    """
    if not options:
        return None
    best: Optional[tuple] = None
    for size in range(1, MAX_SPENDING_CHANGES + 1):
        for combination in combinations(options, size):
            # One action per event: stop and reduce_to must target different events.
            event_ids = [c.event.event_id for c in combination]
            if len(set(event_ids)) != len(event_ids):
                continue
            stopped, reduced = _partition(combination)
            if trough_with_adjustments(forecast, payments, stopped, reduced) < (
                forecast.minimum_balance - 1e-6
            ):
                continue
            ordered = sorted(combination, key=lambda c: c.selection_key)
            key = (
                round(change_set_cost(forecast, combination), 2),
                len(combination),
                tuple(c.selection_key for c in ordered),
            )
            if best is None or key < best[0]:
                best = (key, combination)
    if best is None:
        return None
    return sorted(best[1], key=lambda c: c.sort_key)


def rank_key(candidate: CandidatePlan, request: Request) -> tuple:
    """The six-level ladder from problem_statement.md, lowest tuple wins.

    1 complete by desired_completion_date   2 no spending changes
    3 minimise total paid                   4 start earlier
    5 fewer payments                        6 lowest payment_option_id

    Level 1 deprioritises a late-completing plan rather than eliminating it. The
    spec makes completion a *ranking* criterion, and defines not_affordable as
    "cannot be completed safely within the forecast period" - the 90-day window,
    not desired_completion_date. See decisions.md for the rejected reading.
    """
    return (
        0 if candidate.completes_by(request.desired_completion_date) else 1,
        1 if candidate.spending_changes else 0,
        round(candidate.total_paid, 2),
        candidate.start_date,
        candidate.payment_count,
        option_order(candidate.option),
    )


# --------------------------------------------------------------------------
# explanation templating
# --------------------------------------------------------------------------

def explain(
    candidate: Optional[CandidatePlan],
    request: Request,
    profile: FinancialProfile,
    amount_safe_to_pay: float,
) -> str:
    """Reproduce the phrasing used in sample_requests.csv."""
    currency = profile.home_currency
    minimum = format_money(currency, profile.minimum_balance_to_keep)
    total = format_money(currency, request.requested_amount)

    if candidate is None:
        # LOW CONFIDENCE - see decisions.md. Two wordings appear in the samples and
        # only 2 of 7 rows use this one, so the selector is inferred, not given.
        # A safe/requested ratio threshold fits the same 7 rows equally well.
        accepted = set(profile.payment_methods_user_will_consider)
        partial_only = accepted == {"partial_payment"} and request.allows_partial_payment
        if partial_only:
            return (
                f"Do not proceed with the {total} request. "
                f"Although {format_money(currency, amount_safe_to_pay)} is available today, "
                f"the full amount cannot be completed safely within 90 days."
            )
        deadline = (
            format_date_long(request.desired_completion_date)
            if request.desired_completion_date
            else "the requested date"
        )
        return (
            f"Do not make this payment by {deadline}. "
            f"None of the available options keeps the {minimum} minimum protected."
        )

    changes = describe_spending_changes(candidate.spending_changes, currency)

    if candidate.method == "full_payment":
        if changes:
            return f"{changes}, then pay {total} today. This leaves at least {minimum} available."
        return f"Pay {total} today. This leaves at least {minimum} available over the next 90 days."

    if candidate.method == "wait":
        return (
            f"Pay {total} in full on {format_date_long(candidate.start_date)}. "
            f"Paying earlier would take the balance below the {minimum} minimum."
        )

    if candidate.method == "installments":
        per_payment = format_money(currency, candidate.payments[0][1])
        return (
            f"Use {candidate.payment_count} installments of {per_payment}, "
            f"starting {format_date_long(candidate.start_date)}. "
            f"This leaves at least {minimum} available."
        )

    if candidate.method == "partial_payment":
        today_amount = format_money(currency, candidate.payments[0][1])
        remainder = format_money(currency, candidate.payments[1][1])
        return (
            f"Pay {today_amount} today and the remaining {remainder} on "
            f"{format_date_long(candidate.payments[1][0])}. "
            f"This completes the full request and keeps the {minimum} minimum protected."
        )

    return ""


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------

def plan_request(
    request: Request,
    profile: FinancialProfile,
    forecast: Forecast,
    options: list[PaymentOption],
    events_by_id: Optional[dict[str, FinancialEvent]] = None,
) -> Prediction:
    # amount_safe_to_pay is defined *before* optional spending changes
    # (problem_statement.md line 182), so it is computed from the unchanged forecast.
    amount_safe_to_pay = round(max(0.0, min(request.requested_amount, forecast.headroom)), 2)
    earliest_full = earliest_full_payment_date(forecast, request.requested_amount)

    candidates = build_candidates(
        request, profile, options, amount_safe_to_pay, earliest_full
    )

    # A full payment today is only built when it is already safe, so add an
    # unconditional full-payment candidate that spending changes can rescue.
    if "full_payment" in set(profile.payment_methods_user_will_consider) and not any(
        c.method == "full_payment" for c in candidates
    ):
        candidates.append(
            CandidatePlan(
                method="full_payment",
                payments=[(request.request_date, request.requested_amount)],
                total_paid=request.requested_amount,
            )
        )

    change_options = (
        available_spending_changes(forecast, profile, events_by_id) if events_by_id else []
    )

    safe: list[CandidatePlan] = []
    for candidate in candidates:
        if trough_with_payments(forecast, candidate.payments) >= forecast.minimum_balance - 1e-6:
            safe.append(candidate)
            continue
        rescue = least_disruptive_change_set(forecast, candidate.payments, change_options)
        if rescue:
            candidate.spending_changes = rescue
            safe.append(candidate)

    # `wait` is the fallback for "nothing immediate is safe", not a competitor to an
    # immediate method. problem_statement.md line 189 lists full_payment /
    # partial_payment / installments as the immediate methods and introduces wait
    # separately, as eligible "when full payment becomes safe later". Truth bears this
    # out on request_06 and request_11: both have a safe change-free wait AND a
    # same-day full payment reachable with one permitted spending change, and both
    # choose the same-day payment - which ladder level 2 ("require no spending
    # changes") would otherwise rank below waiting.
    if any(c.method != "wait" for c in safe):
        safe = [c for c in safe if c.method != "wait"]

    safe.sort(key=lambda c: rank_key(c, request))
    chosen = safe[0] if safe else None

    if chosen is None:
        # All 7 not_affordable samples leave this column blank, so a capacity date
        # is never emitted alongside a "cannot complete" verdict.
        return Prediction(
            request_id=request.request_id,
            amount_safe_to_pay=amount_safe_to_pay,
            affordability_status="not_affordable",
            recommended_payment_method="not_recommended",
            payment_plan="none",
            earliest_date_for_full_payment=None,
            spending_changes_needed="none",
            decision_explanation=explain(None, request, profile, amount_safe_to_pay),
        )

    return Prediction(
        request_id=request.request_id,
        amount_safe_to_pay=amount_safe_to_pay,
        affordability_status=chosen.status,
        recommended_payment_method=chosen.method,
        payment_plan=chosen.render_plan(),
        earliest_date_for_full_payment=earliest_full,
        spending_changes_needed=render_spending_changes(chosen.spending_changes),
        decision_explanation=explain(chosen, request, profile, amount_safe_to_pay),
        payment_option_id=chosen.option.payment_option_id if chosen.option else None,
    )
