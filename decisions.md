# Decisions log

One line per real decision: what was chosen, what was rejected, why.
Appended as the build proceeds. Phase 1 = deterministic core only.

## Phase 0 — skeleton

- **Flat imports inside `code/`, not `code.` package imports.** Chose adding `code/` to
  `sys.path`; rejected `import code.loaders` because `code` is a Python stdlib module name
  and shadowing it is a latent footgun.
- **`float` for money, not `Decimal`.** Chose float; rejected Decimal because the scoring
  tolerance is 1% and every sample value survives float round-tripping at 2dp. Revisit only
  if exact-match scoring turns out to be the grading rule.
- **Scorer built before any forecasting logic, verified against a dummy predictor that
  returns 0.** Established the floor baseline: 0/25 within 1%, mean rel err 0.4932.
- **`evidence.py` / `prompts.py` are stubs returning empty results**, not absent files, so the
  deterministic core is already wired to the Phase 4 seam and scores without it.

## Phase 1 — deterministic forecast

- **Cash-relevance rules taken literally from the spec.** settled = already in
  `current_available_balance` (no future flow); pending debit = reserved; pending credit =
  ignored; scheduled = counted both directions; cancelled/failed/unrealized/non_cash = dead.
  Verified no settled event has `event_date > request_date` anywhere in the dataset, so the
  opening balance is unambiguous.
- **Recurrence anchors on the latest *consistent* occurrence and projects strictly after it.**
  Rejected "project from the last event regardless of cadence" because salary series carry
  off-cycle adjustment rows (user_03 gaps `30,31,30,31,5,11`) that would poison the anchor.
- **This anchoring is also the anti-double-count mechanism.** In-flight rows are added as
  literal flows *and* are eligible series members; because projection starts strictly after
  the anchor, a scheduled salary or pending grocery charge is counted exactly once.
  Rejected an explicit dedup pass as redundant.
- **Income qualifies on 2 consistent observations; expenses need 3.** This is the salary trap:
  6 users have exactly 1 salary row and 15 have exactly 2, and a uniform "3+" rule drops
  income entirely and runs the forecast to negative infinity. Rule name `LOW_OBS_INCOME` is
  recorded on the series so it shows up in the debug table.
- **Monthly cadence is day-of-month anchored, not +30 days.** Chose `add_months` with
  month-end clamping; rejected fixed 30-day stepping because rent/utilities/salary are
  clearly calendar-monthly (gaps alternate 30/31) and 30-day stepping drifts a full day per
  month across a 90-day window.
- **Cadence detection scores competing hypotheses instead of trusting consecutive gaps.**
  (Superseded the original most-common-gap rule in step 4 below.) Each candidate — monthly by
  day-of-month, and every observed interval — is scored by how completely it fills its own
  grid; best coverage wins, monthly breaks ties. Handles weekly salary (user_10: `7,7,7,10`)
  and polluted series in one mechanism.
- **FX: exact `(date, from, to)` lookup, falling back to the inverse row on the same date.**
  Rejected rate chaining and nearest-date fallback; confirmed all 140 conversions the dataset
  needs (USD→{IDR,INR,EUR}, EUR→{ZAR,USD}) have direct dated rows.

## Phase 1 — calibration (scores are measured, not estimated)

Score progression on `amount_safe_to_pay`, all via `code/evaluation/score_samples.py`:

| # | change | within 1% | mean rel err |
|---|---|---|---|
| 0 | dummy predictor (returns 0) — harness gate | 0/25 | 0.4932 |
| 1 | first deterministic forecast | 7/25 | 0.1350 |
| 2 | config sweep winner (expense=mean, window=3) | 9/25 | 0.1219 |
| 3 | income rule reverted to `last` | 8/25 | 0.1332 |
| 4 | multi-stream + hypothesis-scored cadence | 11/25 | 0.1415 |
| 5 | coverage capped at 1.0, monthly tie-break | 5/25 | 0.1381 |
| 6 | expense rule `last`, window 3 (final) | 6/25 | 0.1375 |

- **Step 4 fixed a provable bug.** `user_13` holds two income streams in one category
  ("Primary household salary" on the 15th, "Second household income" on the 20th).
  Merging them produced alternating 5/25-day gaps, so the most-common-gap rule picked
  "every 5 days" and projected **18 salaries per quarter** (+6,378/month projected against
  +466/month actual). Fixed by scoring cadence hypotheses on grid coverage and then
  recursing on unclaimed rows to extract secondary streams.
- **Rejected `description` as a grouping sub-key.** It separates income streams correctly but
  1,021 of 2,852 groups have randomised per-occurrence descriptions (groceries has 7 variants
  for one weekly series), so it would shatter every variable expense series.
- **Step 5 lowered the score while making detection more correct**, and that is recorded
  deliberately. Capping coverage stopped a 31-day grid outranking true calendar-monthly;
  the drifting grid had been accidentally compensating for error elsewhere. Verified the fix
  is right by comparing projected monthly net against actual settled history:
  `user_13` +543/+599 projected vs +467/+666 actual; `user_05` +1,759/+2,464 vs ~+1,900.
  Kept the correct detection and the lower score rather than the flattering bug.
- **Rejected `income_amount_rule="median"`** even though it scored better. It changes exactly
  1 of 25 samples — request_08 — and that is the sample whose message says the next salary is
  *reduced*. The median was approximating an evidence effect through the wrong mechanism.
  `last` is the spec-literal reading ("count confirmed salary").
- **Confirmed recurring income must be projected past the confirmed row.** Tested directly:
  with income projection off, user_01's trough falls to ~26,585 and `amount_safe_to_pay`
  would be 8,585 against a truth of 25,256. Projection on is required. This resolves the
  spec ambiguity between "count confirmed salary" and "do not invent future income".
- **Expense aggregation (`last`, window 3) is NOT settled.** `mean`/`median`/`last` sit within
  1 sample of each other; on 25 samples that is noise, not signal. Left at the value that is
  best on the evidence-free subset and flagged rather than presented as tuned.

### Open, blocking

- `amount_safe_to_pay = trough90 - minimum_balance` is confirmed in structure but
  **incomplete**. `request_05`, `request_13` and `request_25` have no messages, no images and
  no blank amounts, yet remain far off (0.95, 0.54, 0.01) while the underlying forecast now
  reproduces those users' real monthly cash behaviour. Something in the ground-truth
  definition is still unaccounted for, and the spec does not state it.
- **19 of 25 samples depend on messages/images/blank amounts**, so only 6 can be scored
  honestly in Phase 1. Further forecast tuning against the full 25 is fitting the evidence
  layer's absence.

## Phase 1 — the tradeoff kept deliberately (for live defence)

**Kept correct recurrence detection at the cost of 6 within-1% samples.**

Steps 4 and 5 together moved the score from **11/25 within 1% down to 5/25**. That was
accepted, not tolerated, because the detection they replaced was provably wrong:

- `user_13` carries two income streams inside one category — "Primary household salary" on
  the 15th and "Second household income" on the 20th. Grouping by
  `(category, event_type, direction)` merged them into alternating 5/25-day gaps, so the
  most-common-gap rule selected **"every 5 days"** and projected **18 salaries per quarter**:
  **+6,378/month projected against +466/month actual** — a ~13.7x overstatement of income.
- Step 5 then capped hypothesis coverage at 1.0. Without the cap a 31-day interval grid
  scored 1.25 and outranked true calendar-monthly; the 31-day step drifts off the billing day
  and silently drops the next real occurrence (user_13 rent lost its 2024-03-02 event).

The drifting grid had been **accidentally compensating** for residual error elsewhere, which
is why removing it lowered the score. Correctness was verified independently of the samples,
against each user's own settled history: after the fix, projected monthly net is
`user_13` **+543/+599 vs +467/+666 actual**, `user_05` **+1,759/+2,464 vs ~+1,900 actual**.

A model that reproduces real cash behaviour and scores 5/25 is a better foundation than one
that scores 11/25 by mis-projecting income 13.7x. Reverting would buy points now and fail on
the hidden set. Phase 1 forecast tuning is closed until Phase 4 evidence lands.

## Task A — request_05's unexplained drawdown (time-boxed, 4 hypotheses, none explain it)

- **`scheduled` events ARE projected forward** as explicit committed flows (7 of 8 in-window
  across the samples). The single miss, `event_1442`, is a blank-amount scheduled rent whose
  value lives in an image — Phase 4, not a forecast defect. `user_05` has **no** scheduled rows.
- **`pending` debits ARE reserved** (7 of 8). The miss, `event_1786`, is likewise a
  blank-amount pending utility. `user_05` has **no** pending rows.
- **The window is correct**: anchored on `request_date`, inclusive both ends (91 daily rows,
  90-day delta). user_05's trough is *invariant* at horizons of 89/90/91/120/180 days because
  that user runs cash-positive, so the trough is structurally early in the window.
- **request_25 is NOT a rounding/boundary artifact.** Absolute error 589,813 against a truth of
  1,425,000 = **41% error**, which the metric reports as 0.0097 only because it normalises by a
  60,496,000 `requested_amount`. Added a second metric normalised by the truth value so this
  class of error stops hiding.

Conclusion: none of the four explain request_05. Not pursued further; no rule invented.

## Phase 2 — planner

- **Spending changes are generated twice, never shared.** The column identifies events
  (`stop:event_476`), the prose names them ("Stop the family streaming plan"). `SpendingChange`
  carries structured data with separate `render()` and `phrase()` methods. Rejected storing one
  pre-rendered string: it cannot serve both and would have silently corrupted the column.
- **`reduce_to` targets the event's `minimum_allowed_amount` exactly.** Confirmed on both
  samples: event_989 min_allowed 665950 -> `reduce_to:event_989:665950`; event_1816 min_allowed
  23.5 -> `reduce_to:event_1816:23.50`. Phase 3 does not need to search for a reduction target.
- **`CandidatePlan.status` is computed, not stored.** Any plan carrying spending changes becomes
  `affordable_with_plan`; otherwise the method decides. request_06 is
  affordable_with_plan/full_payment, so a hardcoded `affordable_now` was wrong. Computing it
  means Phase 3 can attach changes without reaching back into candidate construction.
- **`not_affordable` emits an empty `earliest_date_for_full_payment`.** All 7 such samples are
  blank, including request_14/24 where a capacity date plausibly exists. Without this the
  partial-only users would have emitted a date where truth is blank.
- **Prose lowercases only the leading character of a description.** Verified rather than
  assumed: all 164 distinct descriptions in financial_events.csv are sentence-case, none
  title-case, so "the family Streaming Plan" cannot occur.
- **Installment plans are validated by `payment_option_id`, not by float equality.** The
  previous check compared `installment_schedule(option)` against amounts parsed back from a
  rendered 2dp string; any non-2dp amount would fail to match, no option would be found, and
  the run would have blocked. `Prediction` now carries the option id (not a CSV column).
- **`payment_option_id` tie-break sorts numerically.** Lexicographic ordering put
  `payment_option_10` before `payment_option_9`.
- **Formatting is validated by round-trip, plus a real string comparison in the scorer.**
  The old checks asserted `format_amount` strips trailing zeros — something it does by
  construction, so they could never fire. Now validators assert the rendered string parses back
  to the same value, and `score_samples.py` compares `as_row()` output against the literal
  strings in sample_requests.csv. Currently 0 mismatches.

### Late completion: deprioritise, not eliminate  (decision + rejected reading)

**Chosen:** a plan finishing after `desired_completion_date` stays a candidate and loses at
rank level 1. **Rejected:** eliminating it and falling through to `not_affordable`.

Reasons: the spec makes completion a *ranking* criterion, not an eligibility gate; and
`not_affordable` is defined as "cannot be completed safely within the forecast period" — the
90-day window, not the deadline. Against it: the not_affordable explanation reads "Do not make
this payment by <desired date>", which hints at elimination. **No sample separates the two** —
every sample's earliest date lands on or before its deadline.

Measured impact: **4 of 250 rows** change (request_77, request_108, request_112, request_136),
all `affordable_later/wait` -> `not_affordable/not_recommended`. Low stakes either way; revisit
if Phase 4 evidence moves any of those four.

### Low-confidence: the not_affordable explanation variant

Two wordings exist and only 2 of 7 samples use the "Do not proceed with the ... request" form.
Two hypotheses fit **all 7 rows equally well**:

- **(implemented)** partial_payment is the user's only considered method AND the request allows
  partial payment — request_14/24 qualify, request_15 fails on `allows_partial=false`,
  request_10 fails because it also considers installments.
- **(equally consistent)** `amount_safe_to_pay / requested_amount` above a threshold: the two
  "Do not proceed" rows sit at 0.110 and 0.122, every other row below 0.05.

n=2 positive examples. Treat as a guess, not a finding.

## Validator severity

Split into ERROR (stated in problem_statement.md) and WARN (inferred from samples). WARN is
printed loudly and never blocks. Moved to WARN: `partial_payment` second payment equalling
`earliest_date_for_full_payment` (inferred from ONE sample and probably too strong — the
remainder is smaller than the full amount, so its own earliest safe date is generally earlier),
and `affordable_now` implying `earliest == request_date`.

**output.csv is always written**, even with ERROR findings; the process exits non-zero instead.
One bad row out of 250 must never leave nothing to submit at the deadline.

## Pre-Phase-3 checks

### API smoke test — BLOCKED, no credential

`python3 code/evidence.py` returns `{"ok": false, "stage": "credentials"}`. `ANTHROPIC_API_KEY`,
`CLAUDE_API_KEY` and `ANTHROPIC_AUTH_TOKEN` are all unset, there is no `.env`, and the `ant` CLI
is not installed. SDK is installed (anthropic 1.5.0) and the call path is written and verified:
model pinned to `claude-opus-5`, key read from env only, typed error handling per stage
(credentials / sdk / auth / quota / network / http / json). **Phase 4 cannot start until a key
is exported.** Found at hour ~3 rather than hour 13, which was the point of running it early.

### What the spec says about model access — nothing is provided

Exhaustive grep of `problem_statement.md`, `README.md`, `AGENTS.md`, and `dataset/`:

- README:133 "**If you use** API keys or secrets, read them from environment variables."
- AGENTS.md §6.4 "Read secrets from environment variables only."
- AGENTS.md:85 "Use environment variables and a `.env` file **when needed**."
- problem_statement.md:247 the usage report must cover "**model providers and names** … If
  multiple models are used, include both per-model and overall totals."

No `.env.example`, no `requirements.txt`, no endpoint, no key, no config file anywhere. The
phrasing is consistently conditional and provider-agnostic: the contest assumes **bring your own
credential** from whatever provider you choose. `evaluation/usage_report.md` is nonetheless a
mandatory artifact (§6.5), so model usage is clearly expected.

### Explanation templating — done; the remaining failures are not templating

Conditional diagnostic: of the **13 rows where status AND method AND payment_plan are all
correct, 4 have a wrong explanation**, and only 2 are template faults:

- `request_04` — the `wait` wording. Truth "Wait until D, then pay X in full. Paying sooner
  would put the ... minimum at risk."; ours "Pay X in full on D. Paying earlier would take the
  balance below the ... minimum." **5 of 6 wait samples use our form.**
- `request_09` — the `affordable_now` wording. Truth "This keeps the EUR 600 minimum available
  over the next 90 days."; ours "This leaves at least EUR 600 available over the next 90 days."
  **2 of 3 affordable_now samples use our form.**

Both are single-example variants with no discoverable selector. Not chased, by instruction.

- `request_14` / `request_24` — **the right template with the wrong amount.** Byte-identical
  wording; only the interpolated `amount_safe_to_pay` differs (759.82 vs 597.74; 18,281.23 vs
  13,420). Forecaster error leaking into prose. **Not to be fixed by touching templates.**

`decision_explanation` therefore sits low because upstream is wrong, not because templates are.

### Partial payment second date — spec reading confirmed, hypothesis disproved

`request_19`: the remainder (10,840) is safe on **2024-09-04**, the same day; the full amount is
not safe until **2024-09-15**; truth's plan is `2024-09-04:28820|2024-09-15:10840` with
`earliest_date_for_full_payment` = **2024-09-15**. Truth uses the **full-amount** date, not the
remainder's own earlier date. Construction unchanged; the tautological WARN was deleted rather
than left as dead code.

## Phase 3 — spending-change search

- **Three independent gates, all required**: the series is a recurring debit; its category is
  not in `expense_categories_to_protect`; the category appears in the willing-to-stop /
  willing-to-reduce list AND the event's own `flexibility` permits that action. A `reduce_to`
  additionally needs `minimum_allowed_amount`, which is the target exactly.
- **Render order and selection preference are different questions**, and conflating them was a
  real bug. `SpendingChange.sort_key` renders stop before reduce_to (matches request_21's
  `stop:event_1815|reduce_to:event_1816:23.50`); `selection_key` prefers reduce_to when choosing
  *between* competing sets.
- **A full-payment candidate is now built unconditionally** when the user accepts it, so
  spending changes have something to rescue. Previously it was only constructed when already
  safe, which meant changes could never turn a "not affordable" row into
  affordable_with_plan/full_payment.
- **`amount_safe_to_pay` is computed from the unchanged forecast**, per problem_statement.md
  line 182 ("before optional spending changes"). Confirmed against request_06: truth's safe is
  603.30 while the recommended plan pays the full 620.40 after stopping a subscription.

### UNVALIDATED: the change-set selection tie-break

Implemented: minimise the **total amount** of change across the window
(`change_set_cost`), then fewer changes, then reduce-before-stop, then lower event id.
Rationale is first-principles — least disruption absorbed by the user.

**This is not validated, and I could not validate it.** Two candidate rules were tried
(fewest-changes-then-id, and minimise-total-amount); each scored 1/3 on an isolation test that
forces the trigger by raising `minimum_balance` by truth's implied deficit. That test is **not a
valid instrument**: spending savings accrue on specific dates relative to the trough, and our
trough date differs from truth's, so a change set that is sufficient in our forecast is not
necessarily sufficient in truth's. Only `request_06` (single permitted change, no choice to make)
matches under either rule.

Conclusion: the tie-break cannot be settled until the forecaster agrees with truth on the trough.
Revisit after Phase 4. Do not read the 1/3 as evidence for or against either rule.

### Phase 3 impact across the 250

| status / method | before | after |
|---|---|---|
| affordable_now / full_payment | 75 | 75 |
| not_affordable / not_recommended | 67 | **60** |
| affordable_with_plan / installments | 50 | **57** |
| affordable_later / wait | 49 | 48 |
| affordable_with_plan / partial_payment | 9 | 9 |
| affordable_with_plan / full_payment | 0 | **1** |

Only **8 of 250** rows carry a spending change, and only **1** lands in
affordable_with_plan/full_payment against ~12% (≈30 rows) in the samples. The machinery is not
the limit — the trigger is. Most rows already look safe without changes because the forecaster
is optimistic about the trough, so no change is ever required. This is the same root cause as
the amount misses and it is expected to move once Phase 4 lands.
