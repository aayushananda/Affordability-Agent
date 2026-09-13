"""Run evidence extraction and print each message beside the JSON returned.

    python3 code/evaluation/extract_evidence.py --scope samples
    python3 code/evaluation/extract_evidence.py --scope all
    python3 code/evaluation/extract_evidence.py --scope samples --cache-only

Extraction is inspected here before it is ever wired into the forecast. Results
are cached on (message_id, PROMPT_VERSION, model); --cache-only makes no API call
at all, which is how the repo reproduces output.csv without a key.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from evidence import (  # noqa: E402
    PROVIDER,
    TEXT_MODEL,
    EvidenceCache,
    GroqClient,
    UsageTracker,
    apply_deltas_from_message,
    extract_message_deltas,
    message_is_injection,
    messages_for_request,
    resolve_api_key,
    write_usage_report,
)
from financial_state import Dataset  # noqa: E402
from loaders import load_requests, load_solved_samples  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", choices=("samples", "all"), default="samples")
    parser.add_argument("--cache-only", action="store_true", help="never call the API")
    parser.add_argument("--quiet", action="store_true", help="totals only")
    parser.add_argument(
        "--max-calls",
        type=int,
        default=0,
        help="stop after this many live calls and exit cleanly (0 = no limit). "
             "Lets a long extraction run in bounded chunks that each survive to save.",
    )
    args = parser.parse_args()

    dataset = Dataset.load()
    requests = load_solved_samples() if args.scope == "samples" else load_requests()

    cache = EvidenceCache()
    usage = UsageTracker()
    client = None
    if not args.cache_only:
        key = resolve_api_key()
        if key:
            client = GroqClient(key, usage)
        else:
            print("no GROQ key found - running cache-only")

    mode = "CACHE-ONLY" if client is None else f"LIVE via {PROVIDER}/{TEXT_MODEL}"
    print(f"\nmode: {mode}   scope: {args.scope} ({len(requests)} requests)")
    print(f"cache: {len(cache)} entries at {cache.path.relative_to(CODE_DIR.parent)}")
    print("=" * 112)

    with_evidence = 0
    total_applied = 0
    total_rejected = 0
    injections = 0

    budget_spent = False
    for request in requests:
        if budget_spent:
            break
        messages = messages_for_request(dataset, request)
        if not messages:
            continue                                  # skip the layer entirely
        with_evidence += 1
        events_for_user = dataset.events_by_user.get(request.user_id, [])

        for message in messages:
            if args.max_calls and usage.calls >= args.max_calls:
                print(f"\n[budget] reached --max-calls {args.max_calls}; stopping cleanly")
                budget_spent = True
                break
            raw, from_cache = extract_message_deltas(
                message, events_for_user, client, cache, usage
            )
            applied, rejected = apply_deltas_from_message(
                raw_deltas=raw,
                message_text=message.message_text,
                message_id=message.message_id,
                user_id=request.user_id,
                events_by_id=dataset.events_by_id,
                events_for_user=events_for_user,
            )
            total_applied += len(applied)
            total_rejected += len(rejected)
            flagged = message_is_injection(message.message_text)
            injections += flagged

            if args.quiet:
                continue
            tag = "cached" if from_cache else "live"
            print(f"\n{request.request_id} / {message.message_id}  [{tag}] "
                  f"source={message.source_type}"
                  + ("  *** INJECTION - ALL DELTAS DISCARDED ***" if flagged else ""))
            print(f"  MESSAGE: {message.message_text[:280]}")
            print(f"  MODEL  : {raw}")
            print(f"  APPLIED: {applied}")
            if rejected:
                for item in rejected:
                    print(f"  REJECT : {item.reason}")

    cache.save()

    print("\n" + "=" * 112)
    print(f"requests with evidence : {with_evidence}/{len(requests)}"
          f"  (the other {len(requests) - with_evidence} skip the layer entirely)")
    print(f"deltas applied         : {total_applied}")
    print(f"deltas rejected        : {total_rejected}")
    print(f"injection messages     : {injections}")
    print(f"api calls              : {usage.calls}")
    print(f"cache hits             : {usage.cache_hits}")
    print(f"prompt tokens          : {usage.total_prompt_tokens:,}")
    print(f"completion tokens      : {usage.total_completion_tokens:,}")
    if usage.calls:
        cost = sum(usage.cost_usd(m) for m in usage.per_model)
        print(f"estimated cost         : ${cost:.4f}")
    write_usage_report(usage, cache, scope=args.scope, request_count=len(requests))
    print(f"\nwrote usage report to code/evaluation/usage_report.md")


if __name__ == "__main__":
    main()
