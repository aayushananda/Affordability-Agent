"""Grid-search ForecastConfig against the solved samples.

RETAINED AS PROVENANCE, NOT ON ANY RUN PATH. This is the Phase 1 config search
whose results are cited in decisions.md; `main.py` never imports it. Kept so the
recorded score progression can be reproduced and audited, not because the
pipeline needs it.

Variable series (groceries, transport, dining, utilities) have no single "true"
per-occurrence amount, so how they are aggregated is a modelling choice rather
than something the spec dictates. This script measures that choice instead of
guessing it.

    python3 code/evaluation/sweep_config.py
    python3 code/evaluation/sweep_config.py --top 15
"""

from __future__ import annotations

import argparse
import itertools
import sys
from dataclasses import replace
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from financial_state import Dataset  # noqa: E402
from forecast import DEFAULT_CONFIG, safe_amount_today  # noqa: E402
from loaders import load_solved_samples  # noqa: E402

EXPENSE_RULES = ["max", "mean", "median", "last", "p75"]
INCOME_RULES = ["max", "mean", "median", "last"]
WINDOWS = [3, 6, 12, 999]
PROJECT_INCOME = [True, False]


def evaluate(dataset, samples, config) -> tuple[int, float]:
    close = 0
    errors = []
    for sample in samples:
        predicted = safe_amount_today(
            dataset, sample.user_id, sample.request_date, sample.requested_amount, config
        )
        denominator = max(abs(sample.requested_amount), 1.0)
        error = abs(predicted - sample.amount_safe_to_pay) / denominator
        errors.append(error)
        close += error <= 0.01
    return close, sum(errors) / len(errors)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--top", type=int, default=12)
    args = parser.parse_args()

    dataset = Dataset.load()
    samples = load_solved_samples()

    results = []
    for expense, income, window, project in itertools.product(
        EXPENSE_RULES, INCOME_RULES, WINDOWS, PROJECT_INCOME
    ):
        config = replace(
            DEFAULT_CONFIG,
            expense_amount_rule=expense,
            income_amount_rule=income,
            amount_window=window,
            project_income=project,
        )
        close, mean_error = evaluate(dataset, samples, config)
        results.append((close, -mean_error, expense, income, window, project))

    results.sort(reverse=True)
    print(f"\n{'within1%':>9}{'mean_err':>11}  {'expense':<8}{'income':<8}{'window':>7}{'project_income':>16}")
    print("-" * 62)
    for close, neg_error, expense, income, window, project in results[: args.top]:
        window_label = "all" if window == 999 else str(window)
        print(f"{close:>6}/25{-neg_error:>11.4f}  {expense:<8}{income:<8}{window_label:>7}{str(project):>16}")
    print()


if __name__ == "__main__":
    main()
