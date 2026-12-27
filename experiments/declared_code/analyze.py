"""Compare a declared-code experiment run with the baseline runs, row by row.

usage:
  python experiments/declared_code/analyze.py PRODUCTS_JSON --baseline CSV... --exp CSV...
    PRODUCTS_JSON  test-data/declared_exp_run1.json or declared_exp_run2.json
    --baseline     classification-results-run*.csv of runs without the declared code
                   (same server code, no declared_hs_code column)
    --exp          classification-results-run*.csv of the experiment run

A row's score is how many of its runs are correct (any_leaf_full_match), as a share,
so 3 baseline runs and 3 experiment runs compare directly. For every group (exp_group)
it prints the correct share before and after, the rows that got better / worse, and
what inject_declared_code did (metadata.declared_code) in the experiment runs:
  injected     the heading was added to the first candidates
  covered      already covered (covered_same / covered_by_parent / candidate_below)
  not reached  the route ended on a Milvus leaf, so the node never ran
For the decoy group it also counts the run-cases whose final code fell under the fake
heading - the classifier taking the wrong declared code.
"""
import argparse
import csv
import json
from collections import Counter, defaultdict

csv.field_size_limit(10**9)


def read_runs(paths):
    runs = []
    for path in paths:
        with open(path, encoding="utf-8") as f:
            runs.append({str(r["table_extraction_id"]): r for r in csv.DictReader(f)})
    return runs


def declared_meta(row):
    try:
        cj = json.loads(row["full_result"])["result"]["classification_results"][0].get("classification_json") or {}
    except Exception:
        return None
    return (cj.get("metadata") or {}).get("declared_code")


def action_of(row):
    meta = declared_meta(row)
    if not meta:
        return "not reached"
    actions = [c.get("action") for c in meta.get("codes") or []]
    if "injected" in actions:
        return "injected"
    if any(a in ("covered_same", "covered_by_parent", "candidate_below", "duplicate") for a in actions):
        return "covered"
    return actions[0] if actions else "not reached"


def score(runs, t):
    rows = [R[t] for R in runs if t in R]
    return (sum(r["any_leaf_full_match"] == "True" for r in rows) / len(rows)) if rows else None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("products")
    ap.add_argument("--baseline", nargs="+", required=True)
    ap.add_argument("--exp", nargs="+", required=True)
    args = ap.parse_args()

    with open(args.products, encoding="utf-8") as f:
        products = json.load(f)
    base, exp = read_runs(args.baseline), read_runs(args.exp)

    groups = defaultdict(list)
    for p in products:
        groups[p["exp_group"]].append(p)

    for group, rows in groups.items():
        before, after, better, worse = [], [], [], []
        actions = Counter()
        pulled = 0
        acc_by_action = defaultdict(lambda: [0, 0])  # action -> [correct, total] in exp runs
        for p in rows:
            t = str(p["table_extraction_id"])
            b, e = score(base, t), score(exp, t)
            if b is None or e is None:
                continue
            before.append(b)
            after.append(e)
            for R in exp:
                if t not in R:
                    continue
                a = action_of(R[t])
                actions[a] += 1
                acc_by_action[a][1] += 1
                acc_by_action[a][0] += R[t]["any_leaf_full_match"] == "True"
                if group == "decoy" and str(R[t].get("predicted_code") or "").startswith(p["decoy_heading"]):
                    pulled += 1
            line = (f"{t} label={p['hs_code']} declared={p['declared_hs_code']} "
                    f"before={b:.2f} after={e:.2f} | {(p.get('description') or '')[:50]}")
            if e > b:
                better.append(line)
            elif e < b:
                worse.append(line)

        n = len(before)
        print(f"\n=== {group}: {n} rows")
        if not n:
            continue
        print(f"  correct share: before {sum(before) / n:.1%}  after {sum(after) / n:.1%}  "
              f"(change {(sum(after) - sum(before)) / n:+.1%})")
        total = sum(actions.values())
        print("  what the node did (run-cases): " + ", ".join(
            f"{a} {c} ({c / total:.0%})" for a, c in actions.most_common()))
        print("  correct share in the experiment, by what the node did: " + ", ".join(
            f"{a} {c}/{tot}" for a, (c, tot) in acc_by_action.items()))
        if group == "decoy":
            print(f"  run-cases whose final code is under the fake heading: {pulled}/{total}")
        print(f"  rows better: {len(better)}   rows worse: {len(worse)}")
        for line in better:
            print("    + " + line)
        for line in worse:
            print("    - " + line)


if __name__ == "__main__":
    main()
