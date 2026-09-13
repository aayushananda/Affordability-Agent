"""Reconstruction of a single user's financial position as of a request date.

This module owns two things the rest of the pipeline depends on:

1. Currency normalisation - every event amount is expressed in the user's
   ``home_currency`` using the dated rate for its settlement date.
2. Cash-relevance classification - which event rows represent money that will
   actually move inside the forecast window, and which are already baked into
   ``current_available_balance`` or must be ignored outright.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from typing import Iterable, Optional

from loaders import (
    ExchangeRate,
    FinancialEvent,
    FinancialProfile,
    load_exchange_rates,
    load_financial_events,
    load_financial_profiles,
    load_images,
    load_messages,
    load_payment_options,
)

# Statuses whose rows never represent money movement, in any direction.
DEAD_STATUSES = frozenset({"cancelled", "failed", "unrealized"})

# Statuses whose rows are already reflected in current_available_balance.
HISTORICAL_STATUSES = frozenset({"settled"})

# Statuses whose rows are still in flight on the request date.
IN_FLIGHT_STATUSES = frozenset({"pending", "scheduled"})


class MissingExchangeRate(LookupError):
    """Raised when a conversion is required but no dated rate row supports it."""


class ExchangeRateTable:
    """Dated FX lookup. Exact (date, from, to) first, then the inverse row."""

    def __init__(self, rates: Iterable[ExchangeRate]):
        self._direct: dict[tuple[date, str, str], float] = {}
        for rate in rates:
            self._direct[(rate.rate_date, rate.from_currency, rate.to_currency)] = rate.rate

    def convert(self, amount: float, from_currency: str, to_currency: str, on: date) -> float:
        if from_currency == to_currency:
            return amount
        direct = self._direct.get((on, from_currency, to_currency))
        if direct is not None:
            return amount * direct
        inverse = self._direct.get((on, to_currency, from_currency))
        if inverse:
            return amount / inverse
        raise MissingExchangeRate(
            f"no rate for {from_currency}->{to_currency} on {on.isoformat()}"
        )


@dataclass
class Dataset:
    """Every participant-facing input, loaded once and shared across requests."""

    profiles: dict[str, FinancialProfile]
    events_by_user: dict[str, list[FinancialEvent]]
    payment_options: dict[str, list]
    exchange_rates: ExchangeRateTable
    messages_by_user: dict[str, list] = field(default_factory=dict)
    images_by_event: dict[str, list] = field(default_factory=dict)
    events_by_id: dict[str, FinancialEvent] = field(default_factory=dict)

    @classmethod
    def load(cls) -> "Dataset":
        events_by_user: dict[str, list[FinancialEvent]] = {}
        events_by_id: dict[str, FinancialEvent] = {}
        for event in load_financial_events():
            events_by_user.setdefault(event.user_id, []).append(event)
            events_by_id[event.event_id] = event
        for events in events_by_user.values():
            events.sort(key=lambda e: (e.event_date, e.event_id))

        messages_by_user: dict[str, list] = {}
        for message in load_messages():
            messages_by_user.setdefault(message.user_id, []).append(message)

        images_by_event: dict[str, list] = {}
        for image in load_images():
            if image.related_event_id:
                images_by_event.setdefault(image.related_event_id, []).append(image)

        return cls(
            profiles=load_financial_profiles(),
            events_by_user=events_by_user,
            payment_options=load_payment_options(),
            exchange_rates=ExchangeRateTable(load_exchange_rates()),
            messages_by_user=messages_by_user,
            images_by_event=images_by_event,
            events_by_id=events_by_id,
        )

    def state_for(self, user_id: str, as_of: date, evidence=None) -> "UserFinancialState":
        events = self.events_by_user.get(user_id, [])
        if evidence is not None:
            events = apply_evidence_to_events(
                events, evidence, self.profiles[user_id].home_currency
            )
        return UserFinancialState(
            profile=self.profiles[user_id],
            events=events,
            rates=self.exchange_rates,
            as_of=as_of,
        )


def apply_evidence_to_events(
    events: list[FinancialEvent], evidence, home_currency: str = ""
) -> list[FinancialEvent]:
    """Rewrite event rows according to validated evidence deltas.

    Applied here rather than inside the forecast so recurrence detection sees the
    corrected amounts and dates too. Every delta has already passed
    evidence.reject_unsafe_delta(); this function does no validation of its own and
    must never be called with raw model output.
    """
    adjusted: list[FinancialEvent] = []
    for event in events:
        if event.event_id in evidence.cancellations:
            # "cancelled" is already a dead status everywhere downstream.
            adjusted.append(replace(event, status="cancelled"))
            continue

        amount = event.amount
        currency = event.currency
        if event.event_id in evidence.amendments:
            amount = evidence.amendments[event.event_id]
        elif event.amount is None:
            amount = evidence.amount_resolutions.get(
                event.event_id, evidence.blank_amount_fallbacks.get(event.event_id)
            )
            if amount is not None and event.event_id in evidence.blank_amount_fallbacks:
                # The fallback is a median of the user's own history and is therefore
                # already in HOME currency. Marking the filled row home-currency stops
                # home_amount() converting it a second time - the defect that turned a
                # 2,169 INR estimate into 180,817 on a USD-denominated blank row.
                currency = home_currency

        event_date = event.event_date
        settlement_date = event.settlement_date
        if event.event_id in evidence.delays:
            event_date = evidence.delays[event.event_id]
            settlement_date = evidence.delays[event.event_id]

        if (amount, currency, event_date, settlement_date) != (
            event.amount, event.currency, event.event_date, event.settlement_date
        ):
            event = replace(
                event,
                amount=amount,
                currency=currency,
                event_date=event_date,
                settlement_date=settlement_date,
            )
        adjusted.append(event)
    return adjusted


@dataclass
class UserFinancialState:
    profile: FinancialProfile
    events: list[FinancialEvent]
    rates: ExchangeRateTable
    as_of: date

    # -- currency -----------------------------------------------------------

    def home_amount(self, event: FinancialEvent) -> Optional[float]:
        """Event amount in home currency, or None when the amount is unknown."""
        if event.amount is None:
            return None
        if event.currency == self.profile.home_currency:
            return event.amount
        return self.rates.convert(
            event.amount, event.currency, self.profile.home_currency, event.cash_date
        )

    # -- classification -----------------------------------------------------

    def is_dead(self, event: FinancialEvent) -> bool:
        """Cancelled, failed, unrealized, or non-cash: never touches the balance."""
        return event.status in DEAD_STATUSES or event.direction == "non_cash"

    def counts_as_future_cash(self, event: FinancialEvent) -> bool:
        """Does this row move money on or after the request date?

        Rules, all from problem_statement.md:
        - failed / cancelled / unrealized / non_cash never move money
        - settled rows are already inside current_available_balance
        - pending debits are reserved
        - pending credits are NOT counted until they settle
        - scheduled rows are confirmed commitments in both directions
        """
        if self.is_dead(event):
            return False
        if event.status in HISTORICAL_STATUSES:
            return False
        if event.status == "pending" and event.direction == "credit":
            return False
        return event.status in IN_FLIGHT_STATUSES

    def cash_history(self) -> list[FinancialEvent]:
        """Settled, cash-moving rows up to the request date, oldest first."""
        return [
            e
            for e in self.events
            if not self.is_dead(e)
            and e.status in HISTORICAL_STATUSES
            and e.event_date <= self.as_of
        ]

    def series_members(self) -> list[FinancialEvent]:
        """Rows eligible to define a recurring series.

        Includes in-flight rows so the latest occurrence anchors the projection,
        which is what stops a scheduled salary from being projected twice.
        """
        return [
            e
            for e in self.events
            if not self.is_dead(e) and e.amount is not None
        ]

    def committed_flows(self, horizon_end: date) -> list[FinancialEvent]:
        """In-flight rows settling inside the forecast window."""
        out = []
        for event in self.events:
            if not self.counts_as_future_cash(event):
                continue
            if event.amount is None:
                continue
            if event.cash_date > horizon_end:
                continue
            out.append(event)
        return sorted(out, key=lambda e: (e.cash_date, e.event_id))
