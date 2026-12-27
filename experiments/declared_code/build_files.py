"""Build the two product files of the declared-code experiment.

The experiment measures what adding the customs agent's declared code to the
classifier's first candidate list (inject_declared_code, at 4 digits = the heading)
does. The classifier adds the heading only when no first candidate is that heading,
above it or below it, so only rows where that is expected are worth running. Which
rows those are is read off the first candidates of the three baseline runs.

  declared_exp_run1.json - the real declared code. Groups (column exp_group):
      gain        declared code = label, and the heading would be added in >= 1 of
                  the 3 baseline runs. Can it fix the row?
      regression  declared code != label (all of them, they are few). Can it break it?
      control     declared code = label and already covered in all 3 runs. Nothing
                  should change; what changes is run-to-run noise.
  declared_exp_run2.json - a fake declared code (column exp_group = "decoy").
      Rows the classifier got right in all 3 baseline runs, with a correct declared
      code. declared_hs_code is replaced by a code from a neighbouring heading of the
      same chapter (the nearest heading number below, else above), kept only where it
      would be added in >= 2 of the 3 runs. Does a plausible wrong code pull the
      classifier off the right answer? (At 4 digits a fake code under the same heading
      would be cut back to the right heading, so only another heading is a wrong code.)
  declared_exp_baseline.json - every row of both files once, without any declared code:
      a baseline run on the same rows, for when the baseline runs at hand ran on other
      server code.

Every row keeps the fields of test_products.json; the label stays in hs_code.
declared_hs_code is the code that is sent; the other added columns are for the
analysis only and are never sent to the agent (run_test sends the message fields
and declared_hs_code only).

usage:
  python experiments/declared_code/build_files.py BOOK_JSON DECLARED_JSON BASELINE_CSV...
    BOOK_JSON      the classifier's customs_book_hierarchical.json (same as the server's)
    DECLARED_JSON  test_products_with_declared.json (declared code per line)
    BASELINE_CSV   the classification-results-run*.csv files of the baseline runs
"""
import csv
import json
import os
import random
import sys
from collections import defaultdict

csv.field_size_limit(10**9)
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
TEST_PRODUCTS = os.path.join(ROOT, "test-data", "test_products.json")
OUT_1 = os.path.join(ROOT, "test-data", "declared_exp_run1.json")
OUT_2 = os.path.join(ROOT, "test-data", "declared_exp_run2.json")
OUT_BASE = os.path.join(ROOT, "test-data", "declared_exp_baseline.json")
N_CONTROL, N_DECOY, SEED = 20, 50, 20261227
FIELDS = ["table_extraction_id", "hs_code", "description", "brand", "model", "general_product", "purpose"]

# ── Book ────────────────────────────────────────────────────────────────────
NODE, PARENT, BY_CODE = {}, {}, defaultdict(list)


def _walk(children, parent):
    for key, node in children.items():
        cid = str(node.get("CustomsItemID", key))
        NODE[cid], PARENT[cid] = node, parent
        BY_CODE[node.get("CI_BaseFullClassification")].append(cid)
        _walk(node.get("children") or {}, cid)


def chain(cid):
    """cid and its ancestors, nearest first."""
    out = []
    while cid:
        out.append(cid)
        cid = PARENT.get(cid)
    return out


def leaf_id(code):
    ids = BY_CODE.get(str(code or "").ljust(10, "0")[:10]) or []
    leaves = [i for i in ids if NODE[i].get("IsLeaf") == 1]
    return (leaves or ids or [None])[-1]


def code_ids(code):
    return BY_CODE.get(str(code or "").ljust(10, "0")[:10]) or []


def heading_of(cid):
    """The depth-2 item (heading) on cid's branch (sections are depth 0)."""
    branch = list(reversed(chain(cid)))
    return branch[2] if len(branch) > 2 else None


def would_add(declared_leaf, candidates):
    """inject_declared_code's rule at 4 digits: is the heading added?"""
    h = heading_of(declared_leaf)
    if h is None or candidates is None:
        return False
    if set(chain(h)) & candidates:          # the heading or an item above it is a candidate
        return False
    if any(h in chain(c) for c in candidates):  # a candidate sits under the heading
        return False
    return True


# ── Baseline runs ───────────────────────────────────────────────────────────
# Routes that end on a Milvus leaf (or a Milvus conflict) and never reach
# inject_declared_code, so nothing is added there.
NOT_REACHED = {"milvus_single_leaf", "milvus_synthetic_leaf", "milvus_multiple_leaves"}


def first_candidates(row):
    """First candidates of a baseline row: the LLM's suggestions + every evaluated item.
    None when the row's route never reaches inject_declared_code."""
    if row.get("route") in NOT_REACHED:
        return None
    try:
        cj = json.loads(row["full_result"])["result"]["classification_results"][0].get("classification_json") or {}
    except Exception:
        return set()
    meta = cj.get("metadata") or {}
    out = set()
    for code in meta.get("llm_suggested_codes") or []:
        out.update(code_ids(code))
    for level in (cj.get("reasoning_chain") or {}).values():
        out.update(str(k) for k in (level.get("evaluations") or {}))
    return out


def main():
    book_path, declared_path, baseline_paths = sys.argv[1], sys.argv[2], sys.argv[3:]
    with open(book_path, encoding="utf-8") as f:
        _walk(json.load(f)["customs_book"], None)
    with open(TEST_PRODUCTS, encoding="utf-8") as f:
        products = {int(p["table_extraction_id"]): p for p in json.load(f)}
    with open(declared_path, encoding="utf-8") as f:
        declared = {int(p["table_extraction_id"]): p for p in json.load(f)["products"]}
    runs = []
    for path in baseline_paths:
        with open(path, encoding="utf-8") as f:
            runs.append({int(r["table_extraction_id"]): r for r in csv.DictReader(f)})

    def base_row(t):
        return {k: products[t].get(k) for k in FIELDS}

    def correct_all(t):
        return all(R[t]["any_leaf_full_match"] == "True" for R in runs)

    rng = random.Random(SEED)
    gain, regression, covered = [], [], []
    for t, p in sorted(declared.items()):
        code = p.get("declared_hs_code")
        if not code or t not in products:
            continue
        leaf = leaf_id(code)
        adds = sum(would_add(leaf, first_candidates(R[t])) for R in runs) if leaf else 0
        row = {**base_row(t), "declared_hs_code": code,
               "declared_match_status": p.get("match_status"),
               "declared_match_reason": p.get("match_reason"),
               "baseline_adds_heading_runs": adds}
        if code != p["hs_code"]:
            regression.append({**row, "exp_group": "regression"})
        elif adds:
            gain.append({**row, "exp_group": "gain"})
        else:
            covered.append({**row, "exp_group": "control"})
    control = rng.sample(covered, N_CONTROL)
    file1 = gain + regression + control

    # Decoys: neighbouring heading of the same chapter.
    headings_by_chapter = defaultdict(list)
    for cid, node in NODE.items():
        if len(chain(cid)) == 3:  # depth 2 = heading
            headings_by_chapter[PARENT[cid]].append(cid)
    for lst in headings_by_chapter.values():
        lst.sort(key=lambda c: NODE[c]["CI_BaseFullClassification"])

    def first_leaf(cid):
        node = NODE[cid]
        while node.get("children"):
            node = next(iter(node["children"].values()))
        return node["CI_BaseFullClassification"]

    pool = []
    for t, p in sorted(declared.items()):
        code = p.get("declared_hs_code")
        if not code or code != p["hs_code"] or t not in products or not correct_all(t):
            continue
        h = heading_of(leaf_id(code))
        if h is None:
            continue
        siblings = headings_by_chapter[PARENT[h]]
        i = siblings.index(h)
        neighbour = siblings[i - 1] if i > 0 else (siblings[i + 1] if i + 1 < len(siblings) else None)
        if neighbour is None:
            continue
        fake = first_leaf(neighbour)
        if sum(would_add(leaf_id(fake), first_candidates(R[t])) for R in runs) < 2:
            continue
        pool.append({**base_row(t), "declared_hs_code": fake, "exp_group": "decoy",
                     "real_declared_hs_code": code, "decoy_level": 3,
                     "decoy_heading": NODE[neighbour]["CI_BaseFullClassification"][:4]})
    file2 = rng.sample(pool, min(N_DECOY, len(pool)))

    baseline = list({r["table_extraction_id"]: {k: r[k] for k in FIELDS} for r in file1 + file2}.values())
    for path, rows in ((OUT_1, file1), (OUT_2, file2), (OUT_BASE, baseline)):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=1)
    print(f"{OUT_1}: {len(file1)} rows (gain {len(gain)}, regression {len(regression)}, control {len(control)} of {len(covered)})")
    print(f"{OUT_2}: {len(file2)} rows (decoy pool {len(pool)})")
    print(f"{OUT_BASE}: {len(baseline)} rows (both files, no declared code)")


if __name__ == "__main__":
    main()
