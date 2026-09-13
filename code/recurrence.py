"""Detection of recurring income and expense series from event history.

The dataset's recurring series are regular but not clean: a salary series can
carry off-cycle adjustment rows (user_03 shows gaps of 30,31,30,31,5,11), and
income can be weekly rather than monthly (user_10 shows 7,7,7,10). So detection
does not trust raw consecutive gaps. It picks a dominant cadence, then selects
the largest subset of rows actually consistent with it and anchors the forward
projection on the latest member of that subset.

Every series records which rule fired (``RecurringSeries.rule``) and every
rejected group records why (``DetectionTrace.outcome``), so a wrong forecast can
be traced back to the decision that caused it.
"""

from __future__ import annotations

import calendar
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional

from loaders import FinancialEvent

MONTHLY_MIN_GAP = 28
MONTHLY_MAX_GAP = 31
MAX_INTERVAL_DAYS = 31      # anything rarer than monthly is not a usable cadence
INTERVAL_TOLERANCE = 1      # observed intervals (7/10/14/21) are exact in this data
MAX_STREAMS_PER_GROUP = 3   # e.g. primary salary + second household income

# Rule names, surfaced in traces and debug output.
RULE_MONTHLY = "MONTHLY_DAY_OF_MONTH"
RULE_INTERVAL = "FIXED_INTERVAL"
RULE_LOW_OBS_INCOME = "LOW_OBS_INCOME"
RULE_SINGLE_OBS_INCOME = "SINGLE_OBS_INCOME"

SKIP_TOO_FEW = "skipped:too_few_observations"
SKIP_IRREGULAR = "skipped:irregular_cadence"
SKIP_NO_AMOUNT = "skipped:no_usable_amount"
SKIP_SINGLE_OBS = "skipped:single_observation"


def add_months(anchor: date, months: int) -> date:
    """Calendar-month step that clamps to the last valid day of the target month."""
    index = anchor.month - 1 + months
    year = anchor.year + index // 12
    month = index % 12 + 1
    return date(year, month, min(anchor.day, calendar.monthrange(year, month)[1]))


@dataclass(frozen=True)
class SeriesKey:
    category: str
    event_type: str
    direction: str

    def __str__(self) -> str:
        return f"{self.category}/{self.event_type}/{self.direction}"


@dataclass
class RecurringSeries:
    key: SeriesKey
    rule: str
    cadence: str                      # "monthly" | "interval"
    interval_days: Optional[int]
    anchor_date: date                 # latest consistent occurrence; projection starts AFTER this
    amount: float                     # per-occurrence, home currency, signed by direction
    member_event_ids: list[str]
    member_indices: list[int]
    observation_count: int
    consistent_count: int
    flexibility: str
    representative_event_id: str
    stream_index: int = 0             # >0 means a second stream inside one category
    coverage: float = 1.0

    @property
    def is_income(self) -> bool:
        return self.key.direction == "credit"

    def occurrences(self, window_start: date, window_end: date) -> list[date]:
        """Projected dates strictly after the anchor, inside [start, end]."""
        out: list[date] = []
        step = 1
        while True:
            if self.cadence == "monthly":
                nxt = add_months(self.anchor_date, step)
            else:
                nxt = self.anchor_date + timedelta(days=self.interval_days * step)
            if nxt > window_end:
                break
            if nxt >= window_start:
                out.append(nxt)
            step += 1
            if step > 400:           # guard against a degenerate interval
                break
        return out


@dataclass
class DetectionTrace:
    key: SeriesKey
    observation_count: int
    gaps: list[int]
    dominant_cadence: str
    rule: str
    outcome: str
    amount: Optional[float] = None
    anchor_date: Optional[date] = None
    consistent_count: int = 0
    stream_index: int = 0


@dataclass
class DetectionReport:
    series: list[RecurringSeries] = field(default_factory=list)
    traces: list[DetectionTrace] = field(default_factory=list)


# --------------------------------------------------------------------------
# cadence helpers
# --------------------------------------------------------------------------

def _anchor_day(d: date) -> int:
    """Day-of-month, treating any month-end as the same slot (28th->31st)."""
    return 31 if d.day == calendar.monthrange(d.year, d.month)[1] and d.day >= 28 else d.day


def _monthly_consistent(dates: list[date], indices: list[int]) -> list[int]:
    """Indices whose day-of-month matches the dominant one (month-end aware)."""
    days = [_anchor_day(dates[i]) for i in indices]
    if not days:
        return []
    dominant = Counter(days).most_common(1)[0][0]
    return [i for i, day in zip(indices, days) if day == dominant]


def _interval_consistent(dates: list[date], indices: list[int], interval: int) -> list[int]:
    """Largest subset lying on one arithmetic grid of the given interval."""
    best: list[int] = []
    for reference in indices:
        picked = []
        for i in indices:
            offset = abs((dates[i] - dates[reference]).days) % interval
            if offset <= INTERVAL_TOLERANCE or interval - offset <= INTERVAL_TOLERANCE:
                picked.append(i)
        if len(picked) > len(best):
            best = picked
    return best


def _months_between(a: date, b: date) -> int:
    return (b.year - a.year) * 12 + (b.month - a.month)


@dataclass
class Hypothesis:
    cadence: str                 # "monthly" | "interval"
    interval_days: Optional[int]
    indices: list[int]
    coverage: float              # observed occurrences / grid slots they span
    group_size: int              # how many rows the whole group holds

    @property
    def count(self) -> int:
        return len(self.indices)

    @property
    def reach(self) -> float:
        """Fraction of the group's rows this hypothesis actually explains."""
        return self.count / max(self.group_size, 1)

    @property
    def score(self) -> float:
        """Density on its own grid, weighted by how much of the group it covers.

        Coverage alone is not enough. A monthly hypothesis matching just two dates
        in consecutive months scores coverage 1.0, and with coverage as the sole
        primary key it outranked a 35-observation every-5-days hypothesis whose
        coverage was also 1.0 - dropping user_06's transport and groceries series
        entirely as "too few observations". Weighting by reach makes a hypothesis
        that explains 2 of 35 rows lose to one that explains 35 of 35.
        """
        return min(self.coverage, 1.0) * self.reach


def _score_hypotheses(dates: list[date], indices: list[int]) -> list[Hypothesis]:
    """Evaluate every plausible cadence and score each by grid coverage.

    Raw consecutive gaps cannot be trusted: a category holding two interleaved
    streams (user_13 has a salary on the 15th AND a second household income on
    the 20th) produces alternating 5/25-day gaps, and picking the most common
    gap yields a bogus "every 5 days" series paying 18 salaries per quarter.
    Scoring each hypothesis by how completely it fills its own grid makes the
    monthly reading win on the evidence instead of by assumption.
    """
    hypotheses: list[Hypothesis] = []
    total = max(len(indices), 1)

    monthly = _monthly_consistent(dates, indices)
    if len(monthly) >= 2:
        span = _months_between(dates[monthly[0]], dates[monthly[-1]]) + 1
        hypotheses.append(
            Hypothesis("monthly", None, monthly, len(monthly) / max(span, 1), total)
        )

    gaps = {
        (dates[indices[i + 1]] - dates[indices[i]]).days
        for i in range(len(indices) - 1)
    }
    for gap in sorted(g for g in gaps if 0 < g <= MAX_INTERVAL_DAYS):
        picked = _interval_consistent(dates, indices, gap)
        if len(picked) < 2:
            continue
        span = (dates[picked[-1]] - dates[picked[0]]).days // gap + 1
        hypotheses.append(
            Hypothesis("interval", gap, picked, len(picked) / max(span, 1), total)
        )

    # Coverage is capped at 1.0: a tolerant interval grid can match more rows than
    # it has slots (a 30/31-alternating monthly series scores 1.25 against a 31-day
    # grid), which would otherwise let a drifting interval outrank true monthly.
    # On a tie, calendar-monthly wins, because a fixed 31-day step walks off the
    # billing day and loses the next real occurrence.
    hypotheses.sort(
        key=lambda h: (
            round(h.score, 4),
            h.cadence == "monthly",
            h.count,
            h.interval_days or 99,
        ),
        reverse=True,
    )
    return hypotheses


def _aggregate(amounts: list[float], rule: str) -> float:
    if not amounts:
        return 0.0
    if rule == "max":
        return max(amounts)
    if rule == "mean":
        return sum(amounts) / len(amounts)
    if rule == "median":
        return statistics.median(amounts)
    if rule == "last":
        return amounts[-1]
    if rule == "p75":
        ordered = sorted(amounts)
        return ordered[min(len(ordered) - 1, int(0.75 * len(ordered)))]
    raise ValueError(f"unknown amount rule {rule!r}")


# --------------------------------------------------------------------------
# detection
# --------------------------------------------------------------------------

def detect_series(state, config) -> DetectionReport:
    """Group a user's cash events into recurring series with a named rule each."""
    report = DetectionReport()

    groups: dict[SeriesKey, list[FinancialEvent]] = defaultdict(list)
    for event in state.series_members():
        groups[SeriesKey(event.category, event.event_type, event.direction)].append(event)

    for key, events in sorted(groups.items(), key=lambda kv: str(kv[0])):
        events.sort(key=lambda e: (e.event_date, e.event_id))
        _detect_group(state, config, key, events, report)

    return report


def _detect_group(state, config, key, events, report) -> None:
    """Extract every recurring stream inside one category group.

    A category can hold more than one real stream (a primary salary and a second
    household income). After the best-supported stream is taken, detection runs
    again on the rows it did not claim.
    """
    dates = [e.event_date for e in events]
    is_income = key.direction == "credit"
    remaining = list(range(len(events)))

    for stream_index in range(MAX_STREAMS_PER_GROUP):
        series = _build_series(
            state, config, key, events, dates, remaining, is_income, report, stream_index
        )
        if series is None:
            return
        report.series.append(series)
        claimed = set(series.member_indices)
        remaining = [i for i in remaining if i not in claimed]
        if len(remaining) < 2:
            return


def _build_series(state, config, key, events, dates, indices, is_income, report, stream_index):
    def trace(rule, outcome, **kw):
        report.traces.append(
            DetectionTrace(
                key=key,
                observation_count=len(indices),
                gaps=[(dates[indices[i + 1]] - dates[indices[i]]).days
                      for i in range(min(len(indices) - 1, 10))],
                dominant_cadence=kw.pop("cadence", "-"),
                rule=rule,
                outcome=outcome,
                stream_index=stream_index,
                **kw,
            )
        )

    # --- single observation -------------------------------------------------
    if len(indices) == 1:
        event = events[indices[0]]
        if is_income and config.single_obs_income_rule == "assume_monthly":
            amount = state.home_amount(event)
            if amount is None:
                trace(RULE_SINGLE_OBS_INCOME, SKIP_NO_AMOUNT)
                return None
            trace(RULE_SINGLE_OBS_INCOME, "recurring", cadence="monthly",
                  amount=amount, anchor_date=event.event_date, consistent_count=1)
            return RecurringSeries(
                key=key, rule=RULE_SINGLE_OBS_INCOME, cadence="monthly", interval_days=None,
                anchor_date=event.event_date, amount=amount,
                member_event_ids=[event.event_id], member_indices=list(indices),
                observation_count=1, consistent_count=1, flexibility=event.flexibility,
                representative_event_id=event.event_id,
            )
        trace(RULE_SINGLE_OBS_INCOME if is_income else "-", SKIP_SINGLE_OBS)
        return None
    if not indices:
        return None

    hypotheses = _score_hypotheses(dates, indices)
    if not hypotheses:
        trace("-", SKIP_IRREGULAR, cadence="none")
        return None
    best = hypotheses[0]

    members = [events[i] for i in best.indices]
    amounts = [state.home_amount(e) for e in members]
    kept = [(i, e, a) for i, e, a in zip(best.indices, members, amounts) if a is not None]
    if not kept:
        trace("-", SKIP_NO_AMOUNT, cadence=best.cadence)
        return None
    member_indices = [i for i, _, _ in kept]
    members = [e for _, e, _ in kept]
    amounts = [a for _, _, a in kept]

    # --- minimum observation rules -----------------------------------------
    # Income is the trap: salary often appears only twice, and dropping it makes
    # the whole forecast run away negative. Income therefore qualifies on two
    # consistent observations; expenses still need three.
    required = config.low_obs_income_min if is_income else config.min_observations
    if len(members) < required:
        trace("-", SKIP_TOO_FEW, cadence=best.cadence, consistent_count=len(members))
        return None

    rule = RULE_MONTHLY if best.cadence == "monthly" else RULE_INTERVAL
    if is_income and len(members) < config.min_observations:
        rule = RULE_LOW_OBS_INCOME

    window = amounts[-config.amount_window:]
    amount_rule = config.income_amount_rule if is_income else config.expense_amount_rule
    amount = _aggregate(window, amount_rule)

    anchor = members[-1].event_date
    cadence_label = "monthly" if best.cadence == "monthly" else str(best.interval_days)
    trace(rule, "recurring", cadence=cadence_label, amount=amount,
          anchor_date=anchor, consistent_count=len(members))

    return RecurringSeries(
        key=key,
        rule=rule,
        cadence=best.cadence,
        interval_days=best.interval_days,
        anchor_date=anchor,
        amount=amount,
        member_event_ids=[e.event_id for e in members],
        member_indices=member_indices,
        observation_count=len(indices),
        consistent_count=len(members),
        flexibility=members[-1].flexibility,
        representative_event_id=members[-1].event_id,
        stream_index=stream_index,
        coverage=best.coverage,
    )
