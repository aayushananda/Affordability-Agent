"""90-day cash-flow forecast and the trough that defines what is safe to pay.

The whole solution rests on one quantity: ``trough``, the lowest end-of-day
balance over the forecast window. Paying X today shifts every later balance down
by exactly X, so:

    amount_safe_to_pay = clamp(0, requested_amount, trough - minimum_balance_to_keep)

Flows come from two sources, and they never overlap: in-flight dataset rows
(pending debits and scheduled events) are taken literally, while recurring series
are projected strictly *after* their latest observed occurrence.

Run the day-by-day table for any user with:

    python3 code/forecast.py user_01 2024-03-03
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

from recurrence import DetectionReport, detect_series


@dataclass(frozen=True)
class ForecastConfig:
    horizon_days: int = 90

    # How a variable series' per-occurrence amount is estimated.
    expense_amount_rule: str = "last"     # max | mean | median | last | p75
    income_amount_rule: str = "last"
    amount_window: int = 3

    # Minimum consistent observations before a series is projected forward.
    min_observations: int = 3
    low_obs_income_min: int = 2

    # What to do with a user whose income has exactly one observation.
    # "skip" is the spec-literal reading ("detect recurrence only when history
    # supports it"); "assume_monthly" keeps those users solvent.
    single_obs_income_rule: str = "skip"

    # Whether recurring income is projected past its latest confirmed occurrence.
    project_income: bool = True


DEFAULT_CONFIG = ForecastConfig()


@dataclass
class CashFlow:
    on: date
    amount: float          # signed: negative is money out
    source: str            # "committed" | "recurring"
    label: str
    reference: str         # event_id or series key


@dataclass
class Forecast:
    user_id: str
    as_of: date
    horizon_end: date
    opening_balance: float
    minimum_balance: float
    currency: str
    flows: list[CashFlow]
    daily_balances: list[tuple[date, float]]
    trough: float
    trough_date: date
    detection: DetectionReport

    @property
    def headroom(self) -> float:
        """How much could leave the account today without breaching the floor."""
        return self.trough - self.minimum_balance


def build_forecast(
    dataset,
    user_id: str,
    as_of: date,
    config: ForecastConfig = DEFAULT_CONFIG,
    evidence=None,
) -> Forecast:
    state = dataset.state_for(user_id, as_of, evidence=evidence)
    profile = state.profile
    horizon_end = as_of + timedelta(days=config.horizon_days)

    flows: list[CashFlow] = []

    # 1. In-flight dataset rows, taken literally.
    for event in state.committed_flows(horizon_end):
        amount = state.home_amount(event)
        if amount is None:
            continue
        signed = -amount if event.direction == "debit" else amount
        # A row still pending on the request date has not hit the balance yet,
        # even if its stated settlement date has already passed.
        on = max(event.cash_date, as_of)
        flows.append(
            CashFlow(
                on=on,
                amount=signed,
                source="committed",
                label=f"{event.status} {event.category}",
                reference=event.event_id,
            )
        )

    # 2. Recurring series, projected strictly after their anchor.
    detection = detect_series(state, config)
    committed_slots = {(f.on, f.reference) for f in flows}
    overrides = evidence.recurring_amount_overrides if evidence is not None else {}
    for series in detection.series:
        if series.is_income and not config.project_income:
            continue
        amount = overrides.get(series.key.category, series.amount)
        signed = amount if series.is_income else -amount
        for occurrence in series.occurrences(as_of, horizon_end):
            flows.append(
                CashFlow(
                    on=occurrence,
                    amount=signed,
                    source="recurring",
                    label=f"{series.key.category} [{series.rule}]",
                    reference=str(series.key),
                )
            )

    # 3. Recurring commitments stated by evidence with no matching event row.
    if evidence is not None:
        for commitment in evidence.new_commitments:
            signed = commitment.amount if commitment.direction == "credit" else -commitment.amount
            occurrence = commitment.start_date
            while occurrence <= horizon_end:
                if occurrence >= as_of:
                    flows.append(
                        CashFlow(
                            on=occurrence,
                            amount=signed,
                            source="recurring",
                            label=f"{commitment.category} [EVIDENCE]",
                            reference=f"evidence:{commitment.category}",
                        )
                    )
                occurrence += timedelta(days=commitment.frequency_days)

    flows.sort(key=lambda f: (f.on, f.reference))

    # 3. Walk the window day by day.
    balance = profile.current_available_balance
    daily: list[tuple[date, float]] = []
    trough = balance
    trough_date = as_of

    by_day: dict[date, float] = {}
    for flow in flows:
        by_day[flow.on] = by_day.get(flow.on, 0.0) + flow.amount

    cursor = as_of
    while cursor <= horizon_end:
        balance += by_day.get(cursor, 0.0)
        daily.append((cursor, balance))
        if balance < trough:
            trough = balance
            trough_date = cursor
        cursor += timedelta(days=1)

    return Forecast(
        user_id=user_id,
        as_of=as_of,
        horizon_end=horizon_end,
        opening_balance=profile.current_available_balance,
        minimum_balance=profile.minimum_balance_to_keep,
        currency=profile.home_currency,
        flows=flows,
        daily_balances=daily,
        trough=trough,
        trough_date=trough_date,
        detection=detection,
    )


def safe_amount_today(
    dataset,
    user_id: str,
    as_of: date,
    requested_amount: float,
    config: ForecastConfig = DEFAULT_CONFIG,
) -> float:
    """clamp(0, requested_amount, trough - minimum_balance_to_keep)."""
    forecast = build_forecast(dataset, user_id, as_of, config)
    return round(max(0.0, min(requested_amount, forecast.headroom)), 2)


def trough_with_adjustments(
    forecast: Forecast,
    payments: list[tuple[date, float]],
    stopped: frozenset[str] = frozenset(),
    reduced: Optional[dict[str, float]] = None,
) -> float:
    """Trough after optional spending changes are applied to recurring flows.

    ``stopped`` and ``reduced`` are keyed by series reference. Only projected
    recurring occurrences are affected - an already-settled or in-flight dataset
    row cannot be retroactively stopped.
    """
    reduced = reduced or {}
    by_day: dict[date, float] = {}
    for flow in forecast.flows:
        amount = flow.amount
        if flow.source == "recurring":
            if flow.reference in stopped:
                continue
            if flow.reference in reduced:
                amount = -reduced[flow.reference]
        by_day[flow.on] = by_day.get(flow.on, 0.0) + amount
    for when, amount in payments:
        if forecast.as_of <= when <= forecast.horizon_end:
            by_day[when] = by_day.get(when, 0.0) - amount

    balance = forecast.opening_balance
    trough = balance
    cursor = forecast.as_of
    while cursor <= forecast.horizon_end:
        balance += by_day.get(cursor, 0.0)
        if balance < trough:
            trough = balance
        cursor += timedelta(days=1)
    return trough


def trough_with_payments(forecast: Forecast, payments: list[tuple[date, float]]) -> float:
    """Lowest end-of-day balance once the given outflows are added to the plan.

    Payments falling outside the forecast window are ignored: the 90-day safety
    check is the only test the spec defines, so a 24-month installment plan is
    judged on the payments that land inside it.
    """
    by_day: dict[date, float] = {}
    for flow in forecast.flows:
        by_day[flow.on] = by_day.get(flow.on, 0.0) + flow.amount
    for when, amount in payments:
        if forecast.as_of <= when <= forecast.horizon_end:
            by_day[when] = by_day.get(when, 0.0) - amount

    balance = forecast.opening_balance
    trough = balance
    cursor = forecast.as_of
    while cursor <= forecast.horizon_end:
        balance += by_day.get(cursor, 0.0)
        if balance < trough:
            trough = balance
        cursor += timedelta(days=1)
    return trough


def earliest_full_payment_date(forecast: Forecast, amount: float) -> Optional[date]:
    """First day the whole amount can leave as one payment and stay safe.

    Paying on day d lowers every balance from d onward by the same amount, so the
    test is ``min(balance[t] for t >= d) - amount >= minimum_balance``. Walking
    backwards keeps that suffix minimum in one pass.

    This is a pure capacity measure: it ignores the user's method preferences,
    which is why it can equal request_date even when installments are recommended
    (problem_statement.md line 163).
    """
    suffix_minimum = float("inf")
    earliest: Optional[date] = None
    for when, balance in reversed(forecast.daily_balances):
        suffix_minimum = min(suffix_minimum, balance)
        if suffix_minimum - amount >= forecast.minimum_balance:
            earliest = when
    return earliest


# --------------------------------------------------------------------------
# debugging
# --------------------------------------------------------------------------

def explain(forecast: Forecast, only_flow_days: bool = True) -> str:
    """Human-readable day-by-day table, for eyeballing a single user."""
    lines = []
    lines.append(f"user={forecast.user_id}  as_of={forecast.as_of}  horizon_end={forecast.horizon_end}")
    lines.append(
        f"opening_balance={forecast.opening_balance:,.2f} {forecast.currency}   "
        f"minimum_balance={forecast.minimum_balance:,.2f}"
    )
    lines.append("")
    lines.append("DETECTED SERIES")
    lines.append("-" * 118)
    lines.append(f"{'series':<40}{'rule':<24}{'cadence':<12}{'anchor':<12}{'amount':>16}{'n':>5}{'consistent':>11}")
    lines.append("-" * 118)
    for s in sorted(forecast.detection.series, key=lambda x: str(x.key)):
        cadence = "monthly" if s.cadence == "monthly" else f"every {s.interval_days}d"
        lines.append(
            f"{str(s.key):<40}{s.rule:<24}{cadence:<12}{str(s.anchor_date):<12}"
            f"{s.amount:>16,.2f}{s.observation_count:>5}{s.consistent_count:>11}"
        )
    lines.append("")
    lines.append("REJECTED GROUPS")
    lines.append("-" * 118)
    for t in forecast.detection.traces:
        if t.outcome == "recurring":
            continue
        lines.append(f"{str(t.key):<40}{t.outcome:<34}n={t.observation_count:<4} gaps={t.gaps}")
    lines.append("")
    lines.append("DAY BY DAY" + ("  (days with cash movement only)" if only_flow_days else ""))
    lines.append("-" * 118)
    lines.append(f"{'date':<12}{'delta':>18}{'balance':>20}  {'detail'}")
    lines.append("-" * 118)

    by_day: dict[date, list[CashFlow]] = {}
    for flow in forecast.flows:
        by_day.setdefault(flow.on, []).append(flow)

    for day, balance in forecast.daily_balances:
        todays = by_day.get(day, [])
        if only_flow_days and not todays and day != forecast.as_of:
            continue
        delta = sum(f.amount for f in todays)
        detail = "; ".join(f"{f.label} {f.amount:+,.2f} ({f.reference})" for f in todays)
        marker = "  <-- TROUGH" if day == forecast.trough_date else ""
        lines.append(f"{str(day):<12}{delta:>18,.2f}{balance:>20,.2f}  {detail}{marker}")

    lines.append("-" * 118)
    lines.append(f"trough      = {forecast.trough:,.2f} on {forecast.trough_date}")
    lines.append(f"minimum     = {forecast.minimum_balance:,.2f}")
    lines.append(f"headroom    = {forecast.headroom:,.2f}   <-- amount_safe_to_pay before capping at requested")
    return "\n".join(lines)


def main() -> None:
    import sys
    from financial_state import Dataset
    from loaders import parse_date

    if len(sys.argv) < 3:
        print("usage: python3 code/forecast.py <user_id> <YYYY-MM-DD> [--all-days]")
        raise SystemExit(2)

    dataset = Dataset.load()
    forecast = build_forecast(dataset, sys.argv[1], parse_date(sys.argv[2]))
    print(explain(forecast, only_flow_days="--all-days" not in sys.argv))


if __name__ == "__main__":
    main()
