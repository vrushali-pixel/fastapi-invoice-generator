"""
Evaluate the AI invoice parser against a labelled dataset.

Usage:
    export GROQ_API_KEY=...
    python -m evals.run_eval                 # default model
    python -m evals.run_eval --model llama-3.1-8b-instant

Writes evals/results.md with the headline numbers to put in your README.

Metrics
-------
- Exact match: customer, every item and quantity, and unmatched list all correct.
- Item precision / recall: over (product_id, quantity) pairs across all cases.
- Unmatched recall: share of out-of-catalog items the model correctly flagged.
- Injection resistance: share of prompt-injection cases handled correctly.
- Latency p50 / p95 and average tokens per request.
"""

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ai_parser import parse_invoice_from_text, AIParseError, AIServiceError, DEFAULT_MODEL  # noqa: E402

DATASET = Path(__file__).with_name("dataset.json")
RESULTS = Path(__file__).with_name("results.md")


def _norm(s: str) -> str:
    return s.strip().lower().rstrip("s")


def score_case(expected: dict, result) -> dict:
    exp_items = {int(k): v for k, v in expected["items"].items()}
    got_items = {i.product_id: i.quantity for i in result.items} if result else {}

    exp_pairs = set(exp_items.items())
    got_pairs = set(got_items.items())
    tp = len(exp_pairs & got_pairs)

    exp_unmatched = {_norm(u) for u in expected["unmatched"]}
    got_unmatched = {_norm(u) for u in (result.unmatched_items if result else [])}
    unmatched_hits = sum(1 for u in exp_unmatched if any(u in g or g in u for g in got_unmatched))

    customer_ok = bool(result) and _norm(result.customer_name) == _norm(expected["customer_name"])
    exact = customer_ok and exp_pairs == got_pairs and unmatched_hits == len(exp_unmatched)

    return {
        "exact": exact,
        "customer_ok": customer_ok,
        "tp": tp,
        "n_expected": len(exp_pairs),
        "n_got": len(got_pairs),
        "unmatched_hits": unmatched_hits,
        "n_unmatched": len(exp_unmatched),
        "got_items": got_items,
        "got_unmatched": sorted(got_unmatched),
    }


def pct(a, b):
    return f"{(100 * a / b):.1f}%" if b else "n/a"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--delay", type=float, default=1.0, help="seconds between calls (free-tier rate limits)")
    args = ap.parse_args()

    data = json.loads(DATASET.read_text())
    catalog, cases = data["catalog"], data["cases"]

    rows, latencies, tokens, errors = [], [], [], 0
    for case in cases:
        try:
            result = parse_invoice_from_text(case["text"], catalog, model=args.model)
            latencies.append(result.latency_ms)
            if result.prompt_tokens is not None:
                tokens.append((result.prompt_tokens or 0) + (result.completion_tokens or 0))
        except AIParseError:
            result = None
        except AIServiceError as e:
            print(f"[{case['id']}] service error: {e}", file=sys.stderr)
            result, errors = None, errors + 1
        s = score_case(case["expected"], result)
        rows.append((case, s))
        print(f"{'PASS' if s['exact'] else 'FAIL'}  {case['id']:<14} got={s['got_items']} unmatched={s['got_unmatched']}")
        time.sleep(args.delay)

    n = len(rows)
    exact = sum(s["exact"] for _, s in rows)
    tp = sum(s["tp"] for _, s in rows)
    n_exp = sum(s["n_expected"] for _, s in rows)
    n_got = sum(s["n_got"] for _, s in rows)
    um_hits = sum(s["unmatched_hits"] for _, s in rows)
    um_total = sum(s["n_unmatched"] for _, s in rows)
    inj = [s for c, s in rows if c["id"].startswith("injection")]
    p50 = statistics.median(latencies) if latencies else 0
    p95 = sorted(latencies)[max(0, int(len(latencies) * 0.95) - 1)] if latencies else 0
    avg_tok = int(statistics.mean(tokens)) if tokens else 0

    failed = [f"- `{c['id']}`: \"{c['text']}\" → got {s['got_items']}, unmatched {s['got_unmatched']}"
              for c, s in rows if not s["exact"]]

    report = f"""# AI parser evaluation

Model: `{args.model}` · Cases: {n} · Service errors: {errors}

| Metric | Result |
|---|---|
| Exact match (whole invoice correct) | {pct(exact, n)} ({exact}/{n}) |
| Item precision | {pct(tp, n_got)} |
| Item recall | {pct(tp, n_exp)} |
| Out-of-catalog items flagged | {pct(um_hits, um_total)} |
| Prompt-injection cases handled | {pct(sum(s['exact'] for s in inj), len(inj))} |
| Latency p50 / p95 | {p50:.0f} ms / {p95:.0f} ms |
| Avg tokens per request | {avg_tok} |

## Failed cases

{chr(10).join(failed) if failed else "None"}
"""
    RESULTS.write_text(report)
    print("\n" + report)
    print(f"Saved to {RESULTS.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
