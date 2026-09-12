"""Typed readers for the Buy or Wait? dataset.

Every file under ``dataset/`` is read exactly once into frozen dataclasses so the
rest of the pipeline never touches raw CSV rows or does ad-hoc string parsing.
Paths resolve relative to this file so the package works from any CWD.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
DATASET_DIR = REPO_ROOT / "dataset"
IMAGE_DIR = DATASET_DIR / "media" / "images"


# --------------------------------------------------------------------------
# field parsers
# --------------------------------------------------------------------------

def parse_date(raw: str) -> Optional[date]:
    raw = (raw or "").strip()
    if not raw:
        return None
    return date(int(raw[0:4]), int(raw[5:7]), int(raw[8:10]))


def parse_money(raw: str) -> Optional[float]:
    """Blank money is *unknown*, never zero (problem_statement.md line 45)."""
    raw = (raw or "").strip()
    if not raw:
        return None
    return float(raw)


def parse_int(raw: str) -> Optional[int]:
    raw = (raw or "").strip()
    if not raw:
        return None
    return int(float(raw))


def parse_pipe_list(raw: str) -> tuple[str, ...]:
    raw = (raw or "").strip()
    if not raw:
        return ()
    return tuple(part.strip() for part in raw.split("|") if part.strip())


def parse_bool(raw: str) -> bool:
    return (raw or "").strip().lower() == "true"


# --------------------------------------------------------------------------
# records
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class FinancialEvent:
    event_id: str
    user_id: str
    event_type: str
    description: str
    category: str
    direction: str            # debit | credit | non_cash
    amount: Optional[float]   # None == unknown, resolved later from an image
    currency: str
    event_date: date
    settlement_date: Optional[date]
    status: str               # settled | pending | scheduled | cancelled | failed | unrealized
    linked_event_id: str
    flexibility: str          # fixed | reducible | stoppable | reducible_or_stoppable
    minimum_allowed_amount: Optional[float]

    @property
    def cash_date(self) -> date:
        """The date money actually moves. Settlement wins over booking date."""
        return self.settlement_date or self.event_date

    @property
    def is_reducible(self) -> bool:
        return self.flexibility in ("reducible", "reducible_or_stoppable")

    @property
    def is_stoppable(self) -> bool:
        return self.flexibility in ("stoppable", "reducible_or_stoppable")


@dataclass(frozen=True)
class FinancialProfile:
    user_id: str
    home_currency: str
    current_available_balance: float
    minimum_balance_to_keep: float
    financial_priorities: tuple[str, ...]
    expense_categories_to_protect: tuple[str, ...]
    expense_categories_user_is_willing_to_reduce: tuple[str, ...]
    expense_categories_user_is_willing_to_stop: tuple[str, ...]
    payment_methods_user_will_consider: tuple[str, ...]
    max_installment_months: Optional[int]   # blank == will not consider installments


@dataclass(frozen=True)
class Request:
    request_id: str
    user_id: str
    request_date: date
    request_type: str
    requested_amount: float
    desired_completion_date: Optional[date]
    allows_partial_payment: bool
    request_text: str


@dataclass(frozen=True)
class SolvedSample(Request):
    """A row of sample_requests.csv: a Request plus its published answer."""
    amount_safe_to_pay: float = 0.0
    affordability_status: str = ""
    recommended_payment_method: str = ""
    payment_plan: str = ""
    earliest_date_for_full_payment: Optional[date] = None
    spending_changes_needed: str = ""
    decision_explanation: str = ""


@dataclass(frozen=True)
class PaymentOption:
    payment_option_id: str
    request_id: str
    payment_method: str
    payment_amount: float
    number_of_payments: int
    first_payment_date: date
    payment_frequency_days: Optional[int]
    financing_fee: float
    total_payable_amount: float


@dataclass(frozen=True)
class Message:
    message_id: str
    user_id: str
    request_id: str
    related_event_id: str
    sent_at: str
    source_type: str
    message_text: str


@dataclass(frozen=True)
class ImageRef:
    image_id: str
    user_id: str
    request_id: str
    related_event_id: str

    @property
    def path(self) -> Path:
        return IMAGE_DIR / f"{self.image_id}.png"


@dataclass(frozen=True)
class ExchangeRate:
    rate_date: date
    from_currency: str
    to_currency: str
    rate: float


# --------------------------------------------------------------------------
# loaders
# --------------------------------------------------------------------------

def _rows(filename: str) -> list[dict]:
    with open(DATASET_DIR / filename, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def load_financial_events() -> list[FinancialEvent]:
    return [
        FinancialEvent(
            event_id=r["event_id"],
            user_id=r["user_id"],
            event_type=r["event_type"],
            description=r["description"],
            category=r["category"],
            direction=r["direction"],
            amount=parse_money(r["amount"]),
            currency=r["currency"],
            event_date=parse_date(r["event_date"]),
            settlement_date=parse_date(r["settlement_date"]),
            status=r["status"],
            linked_event_id=r["linked_event_id"].strip(),
            flexibility=r["flexibility"],
            minimum_allowed_amount=parse_money(r["minimum_allowed_amount"]),
        )
        for r in _rows("financial_events.csv")
    ]


def load_financial_profiles() -> dict[str, FinancialProfile]:
    profiles = {}
    for r in _rows("financial_profiles.csv"):
        profiles[r["user_id"]] = FinancialProfile(
            user_id=r["user_id"],
            home_currency=r["home_currency"],
            current_available_balance=parse_money(r["current_available_balance"]) or 0.0,
            minimum_balance_to_keep=parse_money(r["minimum_balance_to_keep"]) or 0.0,
            financial_priorities=parse_pipe_list(r["financial_priorities"]),
            expense_categories_to_protect=parse_pipe_list(r["expense_categories_to_protect"]),
            expense_categories_user_is_willing_to_reduce=parse_pipe_list(
                r["expense_categories_user_is_willing_to_reduce"]),
            expense_categories_user_is_willing_to_stop=parse_pipe_list(
                r["expense_categories_user_is_willing_to_stop"]),
            payment_methods_user_will_consider=parse_pipe_list(r["payment_methods_user_will_consider"]),
            max_installment_months=parse_int(r["max_installment_months"]),
        )
    return profiles


def _request_kwargs(r: dict) -> dict:
    return dict(
        request_id=r["request_id"],
        user_id=r["user_id"],
        request_date=parse_date(r["request_date"]),
        request_type=r["request_type"],
        requested_amount=parse_money(r["requested_amount"]) or 0.0,
        desired_completion_date=parse_date(r["desired_completion_date"]),
        allows_partial_payment=parse_bool(r["allows_partial_payment"]),
        request_text=r["request_text"],
    )


def load_requests() -> list[Request]:
    return [Request(**_request_kwargs(r)) for r in _rows("requests.csv")]


def load_solved_samples() -> list[SolvedSample]:
    return [
        SolvedSample(
            **_request_kwargs(r),
            amount_safe_to_pay=parse_money(r["amount_safe_to_pay"]) or 0.0,
            affordability_status=r["affordability_status"],
            recommended_payment_method=r["recommended_payment_method"],
            payment_plan=r["payment_plan"],
            earliest_date_for_full_payment=parse_date(r["earliest_date_for_full_payment"]),
            spending_changes_needed=r["spending_changes_needed"],
            decision_explanation=r["decision_explanation"],
        )
        for r in _rows("sample_requests.csv")
    ]


def load_payment_options() -> dict[str, list[PaymentOption]]:
    by_request: dict[str, list[PaymentOption]] = {}
    for r in _rows("request_payment_options.csv"):
        option = PaymentOption(
            payment_option_id=r["payment_option_id"],
            request_id=r["request_id"],
            payment_method=r["payment_method"],
            payment_amount=parse_money(r["payment_amount"]) or 0.0,
            number_of_payments=parse_int(r["number_of_payments"]) or 1,
            first_payment_date=parse_date(r["first_payment_date"]),
            payment_frequency_days=parse_int(r["payment_frequency_days"]),
            financing_fee=parse_money(r["financing_fee"]) or 0.0,
            total_payable_amount=parse_money(r["total_payable_amount"]) or 0.0,
        )
        by_request.setdefault(option.request_id, []).append(option)
    for options in by_request.values():
        options.sort(key=lambda o: o.payment_option_id)
    return by_request


def load_messages() -> list[Message]:
    return [
        Message(
            message_id=r["message_id"],
            user_id=r["user_id"],
            request_id=r["request_id"].strip(),
            related_event_id=r["related_event_id"].strip(),
            sent_at=r["sent_at"],
            source_type=r["source_type"],
            message_text=r["message_text"],
        )
        for r in _rows("messages.csv")
    ]


def load_images() -> list[ImageRef]:
    return [
        ImageRef(
            image_id=r["image_id"],
            user_id=r["user_id"],
            request_id=r["request_id"].strip(),
            related_event_id=r["related_event_id"].strip(),
        )
        for r in _rows("images.csv")
    ]


def load_exchange_rates() -> list[ExchangeRate]:
    return [
        ExchangeRate(
            rate_date=parse_date(r["rate_date"]),
            from_currency=r["from_currency"],
            to_currency=r["to_currency"],
            rate=float(r["rate"]),
        )
        for r in _rows("exchange_rates.csv")
    ]


OUTPUT_COLUMNS = [
    "request_id",
    "amount_safe_to_pay",
    "affordability_status",
    "recommended_payment_method",
    "payment_plan",
    "earliest_date_for_full_payment",
    "spending_changes_needed",
    "decision_explanation",
]
