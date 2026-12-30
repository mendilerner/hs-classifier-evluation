"""Evaluate the hscode_manager agent on the verified test products.

Each product in test-data/test_products.json is sent to the agent as one
request whose message lists the product's fields as key-value pairs
(product description: "...", brand: "...", ...). The first classification the
agent returns is scored against the product's declared HS code, and the run's
metrics are logged to MLflow. Settings come from .env (see .env.example);
results are written to results/.
"""

from mlflowfunctions import (
    mlflow_init,
    mlflow_log_data,
    mlflow_log_params,
    mlflow_log_metric,
)
import builtins
import collections
import datetime
import json
import os
import sys
import threading
import time
import base64
import http.server
import urllib.parse
import webbrowser
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import dotenv
import pandas as pd
import requests
import urllib3
from urllib3.exceptions import InsecureRequestWarning

import hs_code_comparison
import stage_report
from hs_code_comparison import compare_hs_codes, load_customs_book, on_same_branch

try:
    from tqdm import tqdm
except ImportError:  # optional: without it the per-product lines still print
    tqdm = None

dotenv.load_dotenv()
urllib3.disable_warnings(InsecureRequestWarning)

# Import CuraAuth after env is loaded
from cura_auth import CuraAuth

HERE = os.path.dirname(os.path.abspath(__file__))
# TEST_PRODUCTS_FILE (.env) runs another product file, e.g. a subset made for one experiment.
TEST_PRODUCTS_FILE = os.getenv("TEST_PRODUCTS_FILE") or os.path.join(HERE, "test-data", "test_products.json")
RESULTS_DIR = os.path.join(HERE, "results")

# ── Settings (.env) ─────────────────────────────────────────────────────────
NUM_RUNS = int(os.getenv("NUM_RUNS", "1"))
experiment_name = os.getenv("EXPERIMENT_NAME", "hs-classifier-verified-products")
experiment_description = os.getenv("EXPERIMENT_DESCRIPTION", "")
run_name = os.getenv("RUN_NAME") or datetime.datetime.now().strftime("run-%Y-%m-%d-%H%M")
run_description = os.getenv("RUN_DESCRIPTION", "")
username_for_agent = os.getenv("USERNAME_FOR_AGENT", "dev-user")
USE_TOKEN_AUTH = os.getenv("USE_TOKEN_AUTH", "false").lower() == "true"
# Off by default: write the stage report (stage_report.py) and log it to MLflow.
STAGE_REPORT_ENABLED = os.getenv("STAGE_REPORT_ENABLED", "false").lower() == "true"

test_params = {
    "agent_url": os.getenv(
        "AGENT_URL",
        "https://langraph-infrastructure.mdev.mehes.gov.il/api/v1/agents/run",
    ),
    "agent_name": os.getenv("AGENT_NAME", "hscode_manager"),
    "threads_number": int(os.getenv("THREADS_NUMBER", "16")),
    "request_timeout_seconds": int(os.getenv("REQUEST_TIMEOUT_SECONDS", "600")),
    # Labels only: the server decides the models, prompt and web search. Record
    # here what the server ran with so runs can be told apart in MLflow.
    "model_used_for_candidates_generation": os.getenv("MODEL_USED_FOR_CANDIDATES_GENERATION", ""),
    "model_used_for_process": os.getenv("MODEL_USED_FOR_PROCESS", ""),
    "llm_direct_prompt": os.getenv("LLM_DIRECT_PROMPT", ""),
    "server_notes": os.getenv("SERVER_NOTES", ""),
}

# ── User Authentication (Authorization Code with PKCE via CuraAuth) ──────────
REDIRECT_PORT = int(os.environ.get("CURA_CLI_REDIRECT_PORT", "8765"))
REDIRECT_URI  = f"http://localhost:{REDIRECT_PORT}/callback"
CACHE_FILE    = Path.home() / ".cura" / "token.json"

_user_token_lock = threading.Lock()


def _decode_exp(token: str) -> int:
    """Read the JWT `exp` (seconds since epoch) without verifying."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return int(json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0))
    except Exception:
        return 0


def _load_cache() -> dict:
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_cache(access_token: str, refresh_token: str) -> None:
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    CACHE_FILE.write_text(
        json.dumps({"access_token": access_token, "refresh_token": refresh_token}),
        encoding="utf-8",
    )


def _clear_cache() -> None:
    try:
        CACHE_FILE.unlink()
    except FileNotFoundError:
        pass


def _interactive_login(auth: CuraAuth):
    """Bypass WSL network limitations by letting the user paste the redirect URL."""
    # יצירת קישור ההתחברות המקורי עם ה-state וה-verifier הפנימיים של האובייקט
    login = auth.get_login_url(REDIRECT_URI)
    
    print("\n" + "="*70)
    print("🔐 MANUAL LOGIN REQUIRED (WSL Network Bypass)")
    print("="*70)
    print("1. Copy and paste this URL into your Windows browser and log in:\n")
    print(login["url"])
    print("\n2. After logging in, your browser will fail to load (Connection Refused).")
    print("3. Copy the ENTIRE URL from your browser's address bar and paste it below.")
    print("="*70 + "\n")
    
    # המתנה להדבקת ה-URL על ידי המשתמש
    user_input = input("👉 Paste the redirect URL or Code: ").strip()
    
    # חילוץ ה-code מתוך ה-URL שהודבק
    code = user_input
    if "code=" in user_input:
        parsed_url = urllib.parse.urlparse(user_input)
        params = urllib.parse.parse_qs(parsed_url.query)
        code = params.get("code", [None])[0]
        
    if not code:
        raise RuntimeError("Could not find the authorization code in your input.")
        
    print("🔄 Exchanging code for tokens...")
    
    # קריאה לפונקציה המקורית של הספרייה שלכם בדיוק עם הפרמטרים שהיא תומכת בהם
    return auth.exchange_code(
        code=code,
        redirect_uri=REDIRECT_URI,
        code_verifier=login["code_verifier"]
    )
    
def get_user_token(force_login: bool = False) -> str:
    """Return a valid USER access token (cache → silent refresh → browser login). Thread-safe."""
    global _user_token_lock
    with _user_token_lock:
        
        auth = CuraAuth(verify_ssl=False)

        if force_login:
            _clear_cache()
            ts = _interactive_login(auth)
            _save_cache(ts.access_token, ts.refresh_token)
            return ts.access_token

        cache = _load_cache()
        tok = cache.get("access_token")
        if tok and _decode_exp(tok) - 30 > time.time():          # 1) cached token still valid
            return tok
        if cache.get("refresh_token"):                            # 2) try a silent refresh
            try:
                ts = auth.refresh(cache["refresh_token"])
                _save_cache(ts.access_token, ts.refresh_token)
                return ts.access_token
            except Exception:
                pass
        ts = _interactive_login(auth)                            # 3) full browser login
        _save_cache(ts.access_token, ts.refresh_token)
        return ts.access_token


# ── Request ─────────────────────────────────────────────────────────────────
# Product fields sent to the agent, in message order, with the key each is
# written under. Only what describes the product: the invoice HS code would
# give the expected answer away.
MESSAGE_FIELDS = (
    ("description", "product description"),
    ("brand", "brand"),
    ("model", "model"),
    ("general_product", "general product"),
    ("purpose", "purpose"),
)


def build_message(product):
    """'product description: "...", brand: "...", ...' with only the fields the
    product has."""
    parts = []
    for field, key in MESSAGE_FIELDS:
        value = product.get(field)
        if value is None or (isinstance(value, float) and pd.isna(value)):
            continue
        value = str(value).strip()
        if value:
            parts.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    return ", ".join(parts)


_debug_lock = threading.Lock()


def query_agent(message, declared_hs_code=None):
    payload = {
        "agent_name": test_params["agent_name"],
        "input_data": {"message": message},
        "mode": "background",
    }
    # TEMP-EVAL (declared-code experiment): a product file with a declared_hs_code column
    # hands the customs agent's code to the manager, which passes it to the classifier as
    # a candidate. Never part of the message, so the classifier is not told the code.
    if declared_hs_code:
        payload["input_data"]["eval_declared_hs_code"] = declared_hs_code
    kwargs = dict(verify=False, timeout=test_params["request_timeout_seconds"])
    
    if USE_TOKEN_AUTH:
        # Get token. Thread-safe cached checks are handled internally.
        token = get_user_token()
        kwargs["headers"] = {"Authorization": f"Bearer {token}"}
    else:
        payload["username"] = username_for_agent

    response = requests.post(test_params["agent_url"], json=payload, **kwargs)
    
    # Handle expired token gracefully (HTTP 401 Unauthorized)
    if response.status_code == 401 and USE_TOKEN_AUTH:
        print("⚠️ Token expired during batch. Forcing a refresh/re-login...")
        token = get_user_token(force_login=True)
        kwargs["headers"] = {"Authorization": f"Bearer {token}"}
        response = requests.post(test_params["agent_url"], json=payload, **kwargs)

    with _debug_lock, open(os.path.join(RESULTS_DIR, "run-debug.jsonl"), "a", encoding="utf-8") as f:
        f.write(response.text + "\n")
    response.raise_for_status()
    return response.json()


# ── Scoring ─────────────────────────────────────────────────────────────────
# Server routes (metadata.classification_source), grouped by who produced the
# candidates. The server's own candidates_source is derived from the route name
# ("milvus" iff the route starts with "milvus"), which labels the hybrid route
# (no confident Milvus match, LLM proposes) as milvus and external_candidates
# (confident Milvus candidates) as llm - so it is not used here.
# Milvus decided alone, no LLM involved
MILVUS_DECIDED_ROUTES = {"milvus_single_leaf", "milvus_synthetic_leaf"}
# confident Milvus candidates, the LLM only evaluates them (proposes nothing)
MILVUS_CANDIDATE_ROUTES = {
    "external_candidates",
    "milvus_candidates",
    "milvus_synthetic_candidate",
    "milvus_multiple_leaves",
}
# no confident Milvus match: the LLM proposes, plus up to 3 weak Milvus hints
MILVUS_HINT_ROUTES = {"milvus_and_llm_hybrid"}
# TEMP-EVAL: the declared leaf got MATCH in check_declared_code and ended the run, before
# any LLM candidate search
DECLARED_ROUTES = {"declared_code_leaf"}


def candidates_source_for(route):
    if not route:
        return None
    if route in MILVUS_DECIDED_ROUTES or route in MILVUS_CANDIDATE_ROUTES:
        return "milvus"
    if route in MILVUS_HINT_ROUTES:
        return "llm_with_milvus_hints"
    if route in DECLARED_ROUTES:
        return "declared_code"
    return "llm"


def get_correct_until_level(predicted_code, actual_code):
    correct_until = 0
    for i in range(2, 11, 2):
        if predicted_code[:i] == actual_code[:i]:
            correct_until = i
        else:
            break
    return correct_until


def remove_even_trailing_zeros(code):
    zeros_removed = code.rstrip("0")
    return zeros_removed + "0" if len(zeros_removed) % 2 != 0 else zeros_removed


def first_classification(results):
    """The first entry of result.classification_results (the product sent)."""
    result = results.get("result") or {}
    if not isinstance(result, dict):
        return {}
    return (result.get("classification_results") or [{}])[0] or {}


def _code_covers(candidate, expected):
    """A candidate covers the correct code when either is a prefix of the other
    (expected codes aren't always padded to 10 digits)."""
    return (
        bool(candidate)
        and bool(expected)
        and (expected.startswith(candidate) or candidate.startswith(expected))
    )


def correct_in_candidates(codes, expected):
    """True/False if any candidate covers expected; None when the generator
    produced no candidates."""
    if not codes:
        return None
    return any(_code_covers(c, expected) for c in codes)


def candidate_fields(results, expected_code):
    """Routing and candidate-recall fields, computed for every row (success or
    failure) since candidate generation runs regardless of the final outcome.

    ``llm_candidate_stage_ran`` is False when the route never asks the LLM to
    propose candidates (Milvus decided alone, or handed confident candidates
    straight to evaluation) — those rows are excluded from LLM candidate recall.
    """
    entry = first_classification(results)
    summary = entry.get("classification_summary") or {}
    meta = (entry.get("classification_json") or {}).get("metadata") or {}
    # metadata is the fuller source; summary.llm_suggested_codes is often empty
    milvus = [
        c.get("code")
        for c in (meta.get("milvus_suggested_codes") or [])
        if isinstance(c, dict) and c.get("code")
    ]
    llm = list(meta.get("llm_suggested_codes") or summary.get("llm_suggested_codes") or [])
    route = summary.get("classification_source") or meta.get("classification_source")
    correct_in_milvus = correct_in_candidates(milvus, expected_code)
    correct_in_llm = correct_in_candidates(llm, expected_code)
    return {
        "route": route,
        "candidates_source": candidates_source_for(route),
        "classification_source": (
            ("milvus" if route in MILVUS_DECIDED_ROUTES else "llm") if route else None
        ),
        "correct_in_milvus_candidates": correct_in_milvus,
        "correct_in_llm_candidates": correct_in_llm,
        "correct_in_any_candidate": (correct_in_milvus is True) or (correct_in_llm is True),
        "llm_candidate_stage_ran": route not in MILVUS_DECIDED_ROUTES
        and route not in MILVUS_CANDIDATE_ROUTES
        and route not in DECLARED_ROUTES,
        **prefilter_fields(meta, expected_code),
    }


def _covers_expected(code, expected):
    """A candidate is correct when it is on the expected code's branch: the code
    itself, an ancestor, or a descendant. Book parent links first; digit prefixes
    only for a code the book does not hold."""
    same = on_same_branch(code, expected)
    if same is not None:
        return same
    return _code_covers(remove_even_trailing_zeros(code), expected)


def prefilter_fields(meta, expected_code):
    """What the rules_prefilter node did on this product (metadata.rules_prefilter).

    A removal is wrong when the removed code is on the expected code's branch -
    the node must never remove the correct code or one of its ancestors. All None
    when the run never reached the node (e.g. a Milvus leaf).
    """
    report = meta.get("rules_prefilter") or {}
    if not report:
        return {
            "prefilter_status": None,
            "prefilter_candidates_count": None,
            "prefilter_removed_count": None,
            "prefilter_not_checked_count": None,
            "prefilter_wrong_removals_count": None,
            "prefilter_wrong_candidates_count": None,
            "prefilter_wrong_candidates_removed_count": None,
            "prefilter_prompt_tokens": None,
        }
    candidates = report.get("candidates_in") or []
    removed = [r.get("code") for r in (report.get("removed") or []) if r.get("code")]
    wrong_candidates = [c for c in candidates if not _covers_expected(c, expected_code)]
    return {
        "prefilter_status": report.get("status"),
        "prefilter_candidates_count": len(candidates),
        "prefilter_removed_count": len(removed),
        # left out of the LLM call by the size limit, kept without a check
        "prefilter_not_checked_count": len(report.get("not_checked") or []),
        "prefilter_wrong_removals_count": sum(
            1 for c in removed if _covers_expected(c, expected_code)
        ),
        "prefilter_wrong_candidates_count": len(wrong_candidates),
        "prefilter_wrong_candidates_removed_count": sum(
            1 for c in removed if c in wrong_candidates
        ),
        "prefilter_prompt_tokens": report.get("prompt_tokens"),
    }


def _build_prefilter_metrics(results_df):
    """rules_prefilter over the products whose run reached it.

    Precision is per removal: removals that were not on the expected branch / all
    removals. It must stay 1.0 - 44b counts the products where it did not. Recall
    is the share of wrong candidates the node removed, on the products where it ran.
    """
    reached = results_df[results_df["prefilter_status"].notna()]
    ran = reached[reached["prefilter_status"] == "ok"]
    nan = float("nan")
    removed = ran["prefilter_removed_count"].sum()
    wrong_removed = ran["prefilter_wrong_removals_count"].sum()
    wrong_candidates = ran["prefilter_wrong_candidates_count"].sum()
    tokens = reached["prefilter_prompt_tokens"].dropna().astype(float)
    return {
        "43_prefilter_ran_rate": len(ran) / len(reached) if len(reached) else nan,
        "43b_prefilter_too_large_rate": (
            (reached["prefilter_status"] == "too_large").mean() if len(reached) else nan
        ),
        # products where the size limit left at least one candidate unchecked
        "43c_prefilter_partly_checked_rate": (
            (ran["prefilter_not_checked_count"] > 0).sum() / len(reached) if len(reached) else nan
        ),
        "44_prefilter_precision": (removed - wrong_removed) / removed if removed else nan,
        "44b_prefilter_products_with_wrong_removal_count": int(
            (ran["prefilter_wrong_removals_count"] > 0).sum()
        ),
        "45_prefilter_recall": (
            ran["prefilter_wrong_candidates_removed_count"].sum() / wrong_candidates
            if wrong_candidates else nan
        ),
        "46_prefilter_average_removed_per_product": (
            ran["prefilter_removed_count"].mean() if len(ran) else nan
        ),
        "47_prefilter_average_prompt_tokens": tokens.mean() if len(tokens) else nan,
        "47b_prefilter_max_prompt_tokens": tokens.max() if len(tokens) else nan,
    }


def rate_agent_result(product, results):
    """Score an agent response against product["expected_code"]."""
    expected_code = product["expected_code"]
    failed = {
        "description": product["description"],
        "did_server_responded": True,
        "success": False,
        "actual_code": expected_code,
        "full_result": json.dumps(results),
        **candidate_fields(results, expected_code),
        "any_leaf_full_match_incl_alternatives": None,
    }
    if not results.get("success"):
        print(f"Agent returned an unsuccessful result for {product['table_extraction_id']}")
        return failed

    entry = first_classification(results)
    summary = entry.get("classification_summary")
    if not summary or not summary.get("predicted_hs_code"):
        # NEEDS_CLARIFICATION with no code, or no product extracted
        return failed

    predicted_hs_code = summary["predicted_hs_code"]
    code_comparison = compare_hs_codes(predicted_hs_code, expected_code)

    # Also count a full leaf match among the alternatives
    any_leaf_full_match_incl_alt = code_comparison["any_leaf_full_match"]
    if not any_leaf_full_match_incl_alt:
        class_result = (entry.get("classification_json") or {}).get("classification_result") or {}
        for alt in class_result.get("alternative_matches") or []:
            if alt.get("hs_code") and compare_hs_codes(alt["hs_code"], expected_code)["any_leaf_full_match"]:
                any_leaf_full_match_incl_alt = True
                break

    token_usage = results.get("token_usage") or {}
    return {
        "description": product["description"],
        "did_server_responded": True,
        "success": True,
        "predicted_code": predicted_hs_code,
        "actual_code": expected_code,
        "did_found_leaf": summary["is_leaf"],
        "status": entry.get("classification_status"),
        "length_of_predicted_code": (
            10 if summary["is_leaf"] else len(remove_even_trailing_zeros(predicted_hs_code))
        ),
        "are_given_digits_correct": code_comparison.get("is_correct_hierarchy", False),
        "correct_until": get_correct_until_level(predicted_hs_code, expected_code),
        **candidate_fields(results, expected_code),
        "server_run_time_minutes": summary["total_runtime_minutes"],
        "llm_calls_count": summary["total_llm_calls"],
        "total_input_tokens": token_usage.get("total_input_tokens", 0),
        "total_output_tokens": token_usage.get("total_output_tokens", 0),
        "full_result": json.dumps(results),
        "mas_knia_mismatch": code_comparison["mas_knia_mismatch"],
        "general_customs_mismatch": code_comparison["general_customs_mismatch"],
        "requirements_mismatch": code_comparison["requirements_mismatch"],
        "any_leaf_full_match": code_comparison["any_leaf_full_match"],
        "any_leaf_full_match_incl_alternatives": any_leaf_full_match_incl_alt,
    }


def _declared_code_of(product):
    """The product's declared_hs_code as a string, or None (column absent, null or NaN)."""
    value = product.get("declared_hs_code")
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    return str(value).strip() or None


def identify_product(product):
    message = build_message(product)
    try:
        results = query_agent(message, _declared_code_of(product))
    except Exception as e:
        print(f"Error querying agent for {product['table_extraction_id']}: {e}")
        # Server never answered: no candidates at all -> counts as a miss.
        return {
            "table_extraction_id": product["table_extraction_id"],
            "message": message,
            "description": product["description"],
            "did_server_responded": False,
            "success": False,
            "actual_code": product["expected_code"],
            "correct_in_milvus_candidates": None,
            "correct_in_llm_candidates": None,
            "correct_in_any_candidate": False,
            "llm_candidate_stage_ran": True,
            "any_leaf_full_match_incl_alternatives": None,
        }
    return {
        "table_extraction_id": product["table_extraction_id"],
        "message": message,
        **rate_agent_result(product, results),
    }


# ── Metrics ─────────────────────────────────────────────────────────────────
def _build_comparison_metrics(success_df):
    """Tax and legal-requirements comparison over the success subset, for rows
    with non-null comparison values."""
    cols = [
        "mas_knia_mismatch",
        "general_customs_mismatch",
        "requirements_mismatch",
        "any_leaf_full_match",
        "any_leaf_full_match_incl_alternatives",
    ]
    subset = success_df[success_df[cols].notna().all(axis=1)]
    rate = lambda col: subset[col].astype(float).mean() if len(subset) else float("nan")
    return {
        "34_mas_knia_mismatch_rate": rate("mas_knia_mismatch"),
        "35_general_customs_mismatch_rate": rate("general_customs_mismatch"),
        "36_requirements_mismatch_rate": rate("requirements_mismatch"),
        "37_no_tax_or_requirements_mismatch_rate": rate("any_leaf_full_match"),
        "37b_no_tax_or_req_mismatch_incl_alternatives_rate": rate(
            "any_leaf_full_match_incl_alternatives"
        ),
    }


def compute_metrics(results_df):
    # success = a final HS code was produced (NEEDS_CLARIFICATION rows that
    # carry a code count as success). Correctness / distribution metrics are
    # computed over this success subset; candidate recall over all rows.
    for col in (
        "success", "length_of_predicted_code", "candidates_source", "classification_source",
        "prefilter_status", "prefilter_candidates_count", "prefilter_removed_count",
        "prefilter_not_checked_count",
        "prefilter_wrong_removals_count", "prefilter_wrong_candidates_count",
        "prefilter_wrong_candidates_removed_count", "prefilter_prompt_tokens",
    ):
        if col not in results_df.columns:
            results_df[col] = None
    results_df["success"] = results_df["success"] == True
    success_df = results_df[results_df["success"]]
    n_total = len(results_df)
    n_success = len(success_df)

    def correct_rate(rows):
        return rows["are_given_digits_correct"].astype(float).mean() if len(rows) else float("nan")

    metrics = {
        "01_total_tests_count": n_total,
        "02_success_rate": n_success / n_total,
        "03_failure_rate": (n_total - n_success) / n_total,
        "25_failure_count": n_total - n_success,
    }
    # length-distribution rates over ALL products; correctness within each
    # bucket over the success subset
    for n, digits in enumerate((2, 4, 6, 8, 10)):
        bucket = success_df[success_df["length_of_predicted_code"] == digits]
        metrics[f"{4 + 3 * n:02d}_response_with_{digits}_digits_rate"] = (
            results_df["length_of_predicted_code"] == digits
        ).mean()
        metrics[f"{5 + 3 * n:02d}_correct_when_return_{digits}_rate"] = correct_rate(bucket)
        metrics[f"{6 + 3 * n:02d}_average_correct_digits_when_return_{digits}"] = (
            bucket["correct_until"].mean() if len(bucket) else float("nan")
        )
    cand, cls = results_df["candidates_source"], results_df["classification_source"]
    s_cand, s_cls = success_df["candidates_source"], success_df["classification_source"]
    metrics.update({
        # routing over ALL products
        "19_candidates_from_milvus_rate": (cand == "milvus").mean(),
        "19b_candidates_from_llm_with_milvus_hints_rate": (cand == "llm_with_milvus_hints").mean(),
        "20_candidate_from_llm_rate": (cand == "llm").mean(),
        "21_classification_from_milvus_rate": (cls == "milvus").mean(),
        "22_classification_from_llm_rate": (cls == "llm").mean(),
        "23_candidate_from_milvus_and_classification_from_llm_rate": (
            (cand == "milvus") & (cls == "llm")
        ).mean(),
        "27_correct_response_rate_when_classification_from_milvus": correct_rate(
            success_df[s_cls == "milvus"]
        ),
        "28_correct_response_rate_when_classification_from_llm": correct_rate(
            success_df[s_cls == "llm"]
        ),
        "29_correct_response_rate_when_candidates_from_milvus_and_classification_from_llm": correct_rate(
            success_df[(s_cand == "milvus") & (s_cls == "llm")]
        ),
        "29b_correct_response_rate_when_candidates_from_llm_with_milvus_hints": correct_rate(
            success_df[s_cand == "llm_with_milvus_hints"]
        ),
        "29c_correct_response_rate_when_candidates_from_llm_only": correct_rate(
            success_df[s_cand == "llm"]
        ),
        "30_average_server_run_time_minutes_for_successful_responses": success_df[
            "server_run_time_minutes"
        ].astype(float).mean(),
        "31_average_llm_calls_count_for_successful_responses": success_df[
            "llm_calls_count"
        ].astype(float).mean(),
        "32_average_total_input_tokens_for_successful_responses": success_df[
            "total_input_tokens"
        ].astype(float).mean(),
        "33_average_total_output_tokens_for_successful_responses": success_df[
            "total_output_tokens"
        ].astype(float).mean(),
        "39_correct_response_rate_overall": correct_rate(success_df),
        # End-to-end accuracy over ALL products (failures count as wrong):
        # success_rate × correct_given_success = correct / n_total. Grades the
        # whole test set, not just the responses the agent managed to produce.
        "42_overall_correct_classification_rate": (
            (n_success / n_total) * correct_rate(success_df)
        ),
        # candidate recall over the WHOLE dataset (failed / no-candidate rows
        # are misses)
        "38_correct_in_any_candidate_rate": (results_df["correct_in_any_candidate"] == True).mean(),
        "40_correct_in_milvus_candidates_rate": (
            results_df["correct_in_milvus_candidates"] == True
        ).mean(),
        # only rows where the LLM was asked to propose candidates
        "41_correct_in_llm_candidates_rate": (
            results_df[results_df["llm_candidate_stage_ran"] == True]["correct_in_llm_candidates"]
            == True
        ).mean(),
        **_build_comparison_metrics(success_df),
        # rules_prefilter over ALL products that reached it (success or not)
        **_build_prefilter_metrics(results_df),
    })
    return metrics


# ── Progress ────────────────────────────────────────────────────────────────
class Progress:
    """One progress bar for all runs, pinned to the last line of the terminal.

    While it is active, print() writes above the bar (through tqdm.write), so
    log lines scroll without breaking it. The bar is off when tqdm is missing
    or stdout is not a terminal; the per-product lines are printed either way.
    """

    def __init__(self, total):
        self.lock = threading.Lock()
        self.counts = collections.Counter()
        self.bar = None
        if tqdm is not None:
            self.bar = tqdm(total=total, unit="product", dynamic_ncols=True, disable=None)
            if self.bar.disable:
                self.bar = None

    def __enter__(self):
        if self.bar:
            self._print = builtins.print
            builtins.print = self._write
        return self

    def __exit__(self, *exc):
        if self.bar:
            builtins.print = self._print
            self.bar.close()

    def _write(self, *args, sep=" ", end="\n", file=None, flush=False):
        if file not in (None, sys.stdout):
            return self._print(*args, sep=sep, end=end, file=file, flush=flush)
        tqdm.write(sep.join(str(a) for a in args), end=end)

    @staticmethod
    def _outcome(row):
        if not row.get("did_server_responded"):
            return "server error"
        if not row.get("success"):
            return "no code"
        return "correct" if row.get("are_given_digits_correct") else "wrong"

    def product_done(self, future, run_index):
        # Runs in the worker thread when a product finishes. A product whose
        # scoring raised still advances the bar; collect_run re-raises it.
        if future.exception() is not None:
            outcome = "crashed"
            print(f"run {run_index} | scoring crashed: {future.exception()!r}")
        else:
            row = future.result()
            outcome = self._outcome(row)
            print(f"run {run_index} | {row['table_extraction_id']} | {outcome:12} | "
                  f"expected {row.get('actual_code')} agent {row.get('predicted_code') or '-'}")
        with self.lock:
            self.counts[outcome] += 1
            if self.bar:
                self.bar.set_postfix({k: n for k, n in self.counts.items() if n}, refresh=False)
                self.bar.update(1)


# ── Run ─────────────────────────────────────────────────────────────────────
def submit_run(test_products, run_index, executor, progress):
    print(f"Run {run_index}/{NUM_RUNS}: submitting agent queries for all products...")
    futures = [executor.submit(identify_product, product) for product in test_products]
    for f in futures:
        f.add_done_callback(lambda f, r=run_index: progress.product_done(f, r))
    return futures


def collect_run(submitted, run_index):
    result_list = [f.result() for f in submitted]
    results_df = pd.DataFrame(result_list)
    path = os.path.join(RESULTS_DIR, f"classification-results-run{run_index}.csv")
    results_df.to_csv(path)
    print(f"Results saved to {path}")
    return results_df


def select_products(data):
    """The products to run, from the content of TEST_PRODUCTS_FILE.

    TEMP-EVAL: test_products_with_submitted.json is {"_about", "products"}. Of it, only the
    products matched to a declared code run, without the columns about the matching.
    Any other file is a plain list and runs as it is.
    """
    if isinstance(data, list):
        return data
    fields = ["table_extraction_id", "hs_code", "description", "brand", "model",
              "general_product", "purpose", "declared_hs_code"]
    return [{k: p.get(k) for k in fields} for p in data["products"] if p.get("declared_hs_code")]


def main():
    os.makedirs(RESULTS_DIR, exist_ok=True)
    print(
        f"Testing {test_params['agent_name']} at {test_params['agent_url']} with "
        f"{test_params['threads_number']} threads, {test_params['request_timeout_seconds']}s "
        f"timeout per request, {NUM_RUNS} run(s)."
    )

    # Trigger OAuth login early in a single thread before spinning up the batch executor pool
    if USE_TOKEN_AUTH:
        print("🔐 Initializing authentication context...")
        try:
            get_user_token()
            print("🔑 Authentication context ready.")
        except Exception as auth_err:
            print(f"❌ Failed authentication context initialization: {auth_err}")
            sys.exit(1)

    mlflow_init(
        experiment_name=experiment_name,
        experiment_description=experiment_description,
        run_name=run_name,
        run_description=run_description,
        files_lst=[__file__, hs_code_comparison.__file__, stage_report.__file__],
    )

    with open(TEST_PRODUCTS_FILE, encoding="utf-8") as f:
        products_df = pd.DataFrame(select_products(json.load(f)))
    products_df["table_extraction_id"] = products_df["table_extraction_id"].astype(str)
    products_df = products_df.rename(columns={"hs_code": "expected_code"})
    products_df["message"] = products_df.apply(build_message, axis=1)

    mlflow_log_data(products_df, "test-products")
    mlflow_log_params({**test_params, "products_count": len(products_df), "num_runs": NUM_RUNS})

    print("Loading customs book index...")
    load_customs_book()

    test_products = products_df.drop(columns=["message"]).to_dict(orient="records")
    per_run_metrics = []
    run_results = {}
    with Progress(total=NUM_RUNS * len(test_products)) as progress, ThreadPoolExecutor(
        max_workers=test_params["threads_number"]
    ) as executor:
        # Every run is submitted up front so all runs share one pool.
        submitted = [
            submit_run(test_products, run_index, executor, progress)
            for run_index in range(1, NUM_RUNS + 1)
        ]
        for run_index, run_submitted in zip(range(1, NUM_RUNS + 1), submitted):
            results_df = collect_run(run_submitted, run_index)
            mlflow_log_data(results_df, f"classification-results-run{run_index}")
            per_run_metrics.append(compute_metrics(results_df))
            run_results[f"run{run_index}"] = results_df

    # Where each failed product was lost, as one HTML page (an artifact, not metrics).
    # A failure here must not cost the run's metrics, so it only prints a warning.
    if STAGE_REPORT_ENABLED:
        try:
            report_path = stage_report.write_stage_report(
                run_results, os.path.join(RESULTS_DIR, "stage-report.html"), title=run_name)
            stage_report.log_report_to_mlflow(report_path)
            print(f"Stage report saved to {report_path}")
        except Exception as e:
            print(f"Could not build the stage report: {e}")

    per_run_df = pd.DataFrame(per_run_metrics, index=[f"run{i}" for i in range(1, NUM_RUNS + 1)])
    per_run_df.to_csv(os.path.join(RESULTS_DIR, "metrics-per-run.csv"))
    mlflow_log_data(per_run_df.reset_index(names="run"), "metrics-per-run")

    avg_metrics = per_run_df.mean(numeric_only=True).to_dict()
    pd.DataFrame([avg_metrics]).to_csv(os.path.join(RESULTS_DIR, "metrics.csv"), index=False)
    mlflow_log_metric(avg_metrics)

    print(f"\nAveraged metrics over {NUM_RUNS} run(s):")
    for key, value in avg_metrics.items():
        print(f"{key}: {value}")


if __name__ == "__main__":
    main()
