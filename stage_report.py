"""Stage report: at which stage of the classifier each failed product was lost.

For every product the agent got wrong (or returned no code for), follow the branch
of the expected code down the customs book tree and find the first stage where it
dropped out: Milvus deciding alone, candidate generation, the rules prefilter, an
evaluate_candidates round (by tree level), the conflict step, or the final report.
For a wrong code it also finds where the wrong branch was accepted.

Everything is read from the stored agent response (`full_result`) and the customs
book, so it works on old result CSVs too. The output is one HTML page in Hebrew,
logged as an MLflow artifact by run_test.py, not as metrics. Terms in the page show a
plain-Hebrew explanation on mouse hover (CSS only, no script).

Usage on saved results (one or more runs of the same setup):
    python stage_report.py results/classification-results-run1.csv [more.csv ...] [-o out.html]
"""

import collections
import csv
import html
import json
import os
import sys

from hs_code_comparison import load_customs_book

MILVUS_ALONE_ROUTES = {"milvus_single_leaf", "milvus_synthetic_leaf"}
MILVUS_MULTI_ROUTE = "milvus_multiple_leaves"
MILVUS_CANDIDATE_ROUTES = {"external_candidates", "milvus_candidates", "milvus_synthetic_candidate"}
# Prefilter statuses whose `removed` list really took candidates out of the run.
PREFILTER_APPLIED = {"ok"}

# ── glossary: the hover text of every term in the page ───────────────────────
GLOSSARY = {
    # routes (metadata.classification_source)
    "milvus_single_leaf": "Milvus מצא עלה אחד עם ציון 90 ומעלה. ההרצה נגמרת עליו מיד, בלי אף בדיקה של LLM.",
    "milvus_synthetic_leaf": "כמו milvus_single_leaf, אבל העלה בא מ-SyntheticIndex, אוסף קטן של דוגמאות שסווגו ביד. גם כאן אין בדיקה של LLM.",
    "milvus_multiple_leaves": "Milvus מצא כמה עלים עם ציון 90 ומעלה. הבדיקה של evaluate_candidates מדולגת, ו-resolve_conflicts בוחר ביניהם.",
    "external_candidates": "Milvus מצא קודים עם ציון 90 ומעלה, אבל אף אחד מהם הוא לא עלה (למשל פרט 8471). הקודים האלה הם כל רשימת המועמדים. ה-LLM לא מציע מועמדים משלו.",
    "milvus_candidates": "כמו external_candidates: קודים של Milvus עם ציון 90 ומעלה שאינם עלים. בדרך כלל השם מוחלף ל-external_candidates.",
    "milvus_synthetic_candidate": "SyntheticIndex מצא קוד אחד שאינו עלה. הוא (או קודים של Milvus בתוכו) הופך לרשימת המועמדים. ה-LLM לא מציע מועמדים משלו.",
    "milvus_and_llm_hybrid": "Milvus לא מצא קוד עם ציון 90 ומעלה (או מצא רק פרקים). ה-LLM ב-llm_direct_classify מציע מועמדים, ועד 3 קודים של Milvus עם ציון נמוך נוספים אליהם כרמזים.",
    "llm_fallback_no_milvus": "Milvus לא מצא כלום, או שהוא כבוי או נכשל. רק ה-LLM ב-llm_direct_classify מציע מועמדים.",
    "llm_fallback": "הקודים של Milvus לא נמצאו בספר המכס, ולכן ה-LLM ב-llm_direct_classify מציע מועמדים.",
    # prefilter statuses (metadata.rules_prefilter.status)
    "ok": "ה-prefilter רץ: LLM בדק את המועמדים מול ההערות המשפטיות של הפרק והחלק שלהם, והוציא את מי שההערות פוסלות (אפשר שאף אחד).",
    "not_run": "ה-prefilter פעיל, אבל לא היה מה לבדוק: אין מועמדים, או שהמועמדים הם חלקים שלמים (section) ממצב תקלה של llm_direct_classify.",
    "no_rules": "לאף מועמד אין הערות משפטיות לבדוק. כל המועמדים נשארו.",
    "too_large": "ההערות המשפטיות ארוכות מדי אפילו למועמד אחד (מעבר למגבלת הטוקנים). כל המועמדים נשארו.",
    "failed": "ה-prefilter נכשל: ה-LLM החזיר תשובה שאי אפשר לקרוא, או שהייתה שגיאה. כל המועמדים נשארו.",
    "all_removed_ignored": "גרסה ישנה של ה-prefilter: הוא רצה להוציא את כל המועמדים, ולכן התעלמו ממנו וכל המועמדים נשארו. בגרסה הנוכחית זה לא קורה.",
    "prefilter_absent": "אין שדה rules_prefilter בתשובה: ה-prefilter כבוי (RULES_PREFILTER_ENABLED), או שההרצה לא הגיעה אליו.",
    # verdicts of evaluate_candidates
    "MATCH": "evaluate_candidates קבע שהמוצר שייך לצומת: הוא מתאים לתיאור, עומד בכל הדרישות, ואף החרגה לא חלה עליו.",
    "CONTRADICTION": "evaluate_candidates קבע שהמוצר לא שייך לצומת: הוא לא מתאים לתיאור, דרישה לא מתקיימת, או שהחרגה חלה עליו.",
    "INSUFFICIENT": "evaluate_candidates לא מצא משהו נגד הצומת, אבל גם לא הצליח לאשר אותו: חסר מידע על דרישה או החרגה (INSUFFICIENT_INFORMATION).",
    # final statuses
    "SUCCESS": "האיג'נט אומר: זו התשובה הסופית.",
    "NEEDS_CLARIFICATION": "האיג'נט אומר: לא סיימתי, חסר לי מידע. במצב background אין את מי לשאול, ולכן ההרצה נעצרת כך לפני קוד סופי.",
    "ERROR": "האיג'נט לא מצא קוד מתאים: כל המועמדים נפסלו, או שהייתה תקלה.",
    # nodes
    "hscode_manager": "העטיפה של המסווג. היא מקבלת את ההודעה, מחלצת ממנה את המוצר בעזרת LLM, ושולחת אותו למסווג.",
    "milvus_search": "שלב 3: חיפוש מוצרים דומים שסווגו בעבר. ציון 90 ומעלה יכול להחליט לבד או לקבוע את רשימת המועמדים.",
    "llm_direct_classify": "שלב 5: LLM מציע רשימת קודים התחלתית, כך שהקוד הנכון יהיה מתחת לאחד מהם. במסלול milvus_and_llm_hybrid נוספים גם רמזים של Milvus.",
    "rules_prefilter": "LLM שבודק את המועמדים מול ההערות המשפטיות של הפרק והחלק, ומוציא מועמדים שההערות פוסלות, לפני evaluate_candidates.",
    "evaluate_candidates": "שלב 6: LLM בודק כל מועמד (MATCH / CONTRADICTION / INSUFFICIENT). על MATCH שאינו עלה, בודקים את הילדים שלו באיטרציה הבאה, רמה אחת למטה.",
    "resolve_conflicts": "שלב 7: כשכמה עלים קיבלו MATCH, LLM בוחר אחד מהם לפי הנחיות וכללי GIR.",
    "final_report": "שלב 8 ושלב 9 (handle_insufficient, build_final_json): מחליטים אם יש תשובה סופית ובוחרים איזה קוד לדווח.",
    "technical": "השרת לא ענה, או שהאיג'נט החזיר שגיאה בלי תוצאה.",
    # concepts
    "branch": "הקוד ביחד עם כל האבות שלו בעץ: פרק, פרט, תת-פרט וכן הלאה. נקבע לפי קישורי האב בספר המכס, לא לפי ספרות.",
    "level": "העומק בעץ של ספר המכס: רמה 1 = פרק, רמה 2 = פרט (4 ספרות), רמה 3 = תת-פרט. מתחת לזה מספר הספרות לא קבוע. כל איטרציה של evaluate_candidates יורדת רמה אחת.",
    "exact": "הקוד שחזר הוא הקוד הנכון, או קוד מתחתיו.",
    "partial": "הקוד שחזר הוא אב של הקוד הנכון (למשל 4 ספרות במקום קוד מלא). סקריפט האיוולואציה סופר את זה כנכון.",
    "full_lie": "הקוד שגוי, והאיג'נט הציג אותו כתשובה סופית (SUCCESS). זה ה'שקר' המלא.",
    "partial_lie": "הקוד שגוי, והאיג'נט אמר שהוא לא סיים (NEEDS_CLARIFICATION) אבל שהקוד עצמו מאושר: 'אני בטוח שהמוצר בתוך הקוד הזה'. הקוד הזה שגוי.",
    "marked": "הקוד שגוי, אבל האיג'נט עצמו סימן שהוא לא מאושר (code_confirmed = false): evaluate_candidates נתן לקוד הזה INSUFFICIENT או CONTRADICTION.",
    "nocode_clar": "לא חזר קוד: אף מועמד לא קיבל MATCH, והמועמדים הפתוחים נמצאים בענפים שונים, ולכן אין קוד משותף לדווח.",
    "nocode_contra": "לא חזר קוד: כל המועמדים קיבלו CONTRADICTION.",
    "nocode_tech": "לא חזר קוד: השרת לא ענה, האיג'נט החזיר שגיאה, או שה-manager לא חילץ מוצר.",
    "bad_expected": "הקוד הנכון בדאטאסט לא נמצא בספר המכס, ולכן אי אפשר לבנות את הענף שלו.",
    "confirmed": "code_confirmed: האם evaluate_candidates בדק את הקוד שדווח ומצא נגדו INSUFFICIENT או CONTRADICTION. 'מאושר' = לא נמצא נגדו כלום. גם קוד שלא נבדק בכלל נחשב מאושר.",
    "confirmed_parent": "האיג'נט דיווח קוד שאינו סופי (אב בעץ), ו-evaluate_candidates נתן לו MATCH: 'אני בטוח שהמוצר בתוך הקוד הזה, רק לא יודע איזה קוד מתחתיו'.",
    "unconfirmed": "evaluate_candidates בדק את הקוד שדווח ונתן לו INSUFFICIENT או CONTRADICTION (code_confirmed = false).",
    "fields_conflict": "הסטטוס SUCCESS, אבל הקוד לא מאושר. בדרך כלל זה עלה 'אחרים' שנשאר לבד: handle_insufficient בוחר בו, אבל התוצאה שלו מ-evaluate_candidates נשארת INSUFFICIENT.",
    "common_parent": "כשנשארו כמה מועמדים פתוחים, האיג'נט מדווח את הקוד בעץ שמכסה את כולם. הקוד הזה עצמו לא נבדק.",
    "correct_node": "צומת בענף של הקוד הנכון. אצלו MATCH זה טוב, ו-CONTRADICTION או INSUFFICIENT עוצרים את הירידה לקוד הנכון.",
    "rival_node": "צומת שמתחרה ישירות בענף הנכון: אח של צומת נכון, או מועמד התחלתי שלא בענף הנכון. אצלו MATCH זו טעות. צמתים שמתחת לענף שכבר שגוי לא נספרים.",
    "candidate_recall": "באיזה אחוז מהמוצרים הענף הנכון נמצא ברשימת המועמדים הראשונה שנכנסה לבדיקה (אחרי הוספת הרמזים של Milvus).",
    "reconstructed": "אין שדה rules_prefilter בתשובה, ולכן הרשימה שוחזרה מהצמתים הראשונים שנבדקו ומהקודים שה-LLM הציע.",
    "first_wrong": "הצומת השגוי הראשון בענף של הקוד שחזר: הצומת הראשון, מלמעלה, שכבר לא נמצא בענף הנכון.",
}


def term(text, key=None):
    """`text` with a hover explanation (the glossary entry `key`, or `text` itself)."""
    tip = GLOSSARY.get(key or text)
    if not tip:
        return esc(text)
    return (f'<span class="term" tabindex="0" data-tip="{html.escape(tip, quote=True)}">'
            f"{esc(text)}</span>")


def esc(text):
    return html.escape(str(text if text is not None else ""))


LEVEL_NAMES = {1: "רמה 1 (פרק)", 2: "רמה 2 (פרט)", 3: "רמה 3 (תת-פרט)"}


def level_term(level):
    # Below level 2 the depth does not fix the number of digits (a level-4 code can
    # have 6 or 8 significant digits), so deeper levels are named by number only.
    name = LEVEL_NAMES.get(level, f"רמה {level}" if level else "רמה לא ידועה")
    return term(name, "level")


def verdict_term(verdict):
    if verdict == "INSUFFICIENT_INFORMATION":
        return term("INSUFFICIENT")
    return term(verdict)


OUTCOMES = [
    ("exact", "נכון: הקוד המלא"),
    ("partial", "נכון חלקית: אב של הקוד הנכון"),
    ("full_lie", "שגוי, והאיג'נט אמר שזו תשובה סופית"),
    ("partial_lie", "שגוי, והאיג'נט אמר שהוא בטוח ברמה הזו (אב מאושר)"),
    ("marked", "שגוי, אבל האיג'נט סימן שהקוד לא מאושר"),
    ("nocode_clar", "לא חזר קוד: חסר מידע"),
    ("nocode_contra", "לא חזר קוד: כל המועמדים נפסלו"),
    ("nocode_tech", "לא חזר קוד: תקלה טכנית או שלא חולץ מוצר"),
    ("bad_expected", "הקוד הנכון לא נמצא בספר המכס (לא נבדק)"),
]
OUTCOME_LABEL = dict(OUTCOMES)
WRONG = {"full_lie", "partial_lie", "marked"}
NO_CODE = {"nocode_clar", "nocode_contra", "nocode_tech"}
FAILED = WRONG | NO_CODE


def outcome_term(key):
    return term(OUTCOME_LABEL[key], key)


# Stages in pipeline order; the number is the sort key in the tables.
STAGE_ORDER = {
    "extraction": 0, "milvus_alone": 1, "milvus_multi": 2, "candidates": 3,
    "prefilter": 4, "not_evaluated": 5, "evaluate": 6, "children_not_checked": 6,
    "conflict": 7, "final": 8, "technical": 9,
}

# The coarse view: which node each stage belongs to, in pipeline order.
NODES = [
    ("hscode_manager", "hscode_manager (חילוץ המוצר)"),
    ("milvus_search", "milvus_search"),
    ("llm_direct_classify", "llm_direct_classify"),
    ("rules_prefilter", "rules_prefilter"),
    ("evaluate_candidates", "evaluate_candidates"),
    ("resolve_conflicts", "resolve_conflicts"),
    ("final_report", "handle_insufficient / build_final_json"),
    ("technical", "תקלה טכנית"),
]


def node_of(info):
    stage = info["lost_stage"]
    if stage == "candidates":
        # Milvus-only candidate lists are Milvus' miss; the LLM never proposed any.
        return "milvus_search" if info["lost_detail"] in MILVUS_CANDIDATE_ROUTES else "llm_direct_classify"
    return {
        "extraction": "hscode_manager", "milvus_alone": "milvus_search",
        "milvus_multi": "milvus_search", "prefilter": "rules_prefilter",
        "not_evaluated": "evaluate_candidates", "evaluate": "evaluate_candidates",
        "children_not_checked": "evaluate_candidates", "conflict": "resolve_conflicts",
        "final": "final_report",
    }.get(stage, "technical")


def truthy(value):
    return value is True or str(value).strip().lower() == "true"


class Tree:
    """Ancestry from the book's parent links only - never from digit prefixes."""

    def __init__(self, book):
        self.fc = book["fc_index"]
        self.parent = book["parent_index"]

    def id_of(self, code):
        if not code or str(code).strip() in ("", "nan", "None"):
            return None
        item = self.fc.get(str(code).strip().ljust(10, "0"))
        return str(item["CustomsItemID"]) if item else None

    def chain(self, item_id):
        """The item and all its ancestors, item first."""
        out = []
        while item_id is not None:
            out.append(item_id)
            item_id = self.parent.get(item_id)
        return out


def _first_entry(full_result):
    try:
        data = json.loads(full_result)
    except (TypeError, ValueError):
        return None, 0
    result = (data or {}).get("result")
    entries = (result or {}).get("classification_results") if isinstance(result, dict) else None
    if not entries:
        return None, 0
    return entries[0] or None, len(entries)


def _agent_succeeded(row):
    try:
        return bool(json.loads(row.get("full_result")).get("success"))
    except (TypeError, ValueError, AttributeError):
        return False


def _evaluations(cj):
    evals = {}
    for section in (cj.get("reasoning_chain") or {}).values():
        if isinstance(section, dict):
            evals.update(section.get("evaluations") or {})
    return evals


def _initial_candidates(meta, evals, tree):
    """The first candidate list that went into evaluate_candidates, as IDs.

    rules_prefilter.candidates_in holds it exactly (after the Milvus hints were
    added). Without it (prefilter off), rebuild it: the evaluated nodes with no
    evaluated parent were the first round, plus whatever the LLM suggested.
    """
    prefilter = meta.get("rules_prefilter") or {}
    if prefilter.get("candidates_in"):
        return {tree.id_of(c) for c in prefilter["candidates_in"]} - {None}, False
    ids = {tree.id_of(c) for c in meta.get("llm_suggested_codes") or []} - {None}
    ids |= {i for i in evals if tree.parent.get(i) not in evals}
    return ids, True


def analyse_row(row, tree):
    """Everything the report needs about one product, as a flat dict."""
    info = {
        "description": str(row.get("description", ""))[:90],
        "expected": str(row.get("actual_code", "")),
        "predicted": str(row.get("predicted_code", "") or ""),
        "outcome": None, "lost_stage": None, "lost_detail": None, "lost_level": None,
        "lost_code": "", "lost_reason": "", "accepted_by": None, "accepted_level": None,
        "route": None, "status": None, "code_confirmed": None, "n_products": 0,
        "correct_in_candidates": None, "candidates_rebuilt": False, "prefilter_status": None,
        "prefilter_removed_correct": False, "path_evals": [], "rival_evals": [],
        "conflict": None,
    }
    if info["predicted"] in ("nan", "None"):
        info["predicted"] = ""
    entry, n_products = _first_entry(row.get("full_result"))
    info["n_products"] = n_products
    success = truthy(row.get("success"))
    correct = success and truthy(row.get("are_given_digits_correct"))

    actual_id = tree.id_of(info["expected"])
    if actual_id is None:
        info["outcome"] = "bad_expected"
        return info
    on_path = set(tree.chain(actual_id))

    if entry is None:
        info["outcome"] = "nocode_tech"
        # The server answered but the manager handed back no product: extraction.
        # No answer at all, or an agent error: technical.
        answered = truthy(row.get("did_server_responded")) and isinstance(row.get("full_result"), str)
        info["lost_stage"] = "extraction" if answered and _agent_succeeded(row) else "technical"
        return info

    cj = entry.get("classification_json") or {}
    summary = entry.get("classification_summary") or {}
    meta = cj.get("metadata") or {}
    route = meta.get("classification_source") or summary.get("classification_source")
    status = entry.get("classification_status")
    confirmed = summary.get("code_confirmed")
    info.update(route=route, status=status, code_confirmed=confirmed)

    # ── outcome, as the agent presented its answer ──
    pred_id = tree.id_of(info["predicted"])
    if correct:
        exact = pred_id is not None and actual_id in tree.chain(pred_id)
        info["outcome"] = "exact" if exact else "partial"
    elif not success:
        info["outcome"] = {"NEEDS_CLARIFICATION": "nocode_clar", "ERROR": "nocode_contra"}.get(
            status, "nocode_tech")
        if info["outcome"] == "nocode_tech":
            info["lost_stage"] = "technical"
    elif status == "SUCCESS":
        info["outcome"] = "full_lie"
    elif confirmed:
        info["outcome"] = "partial_lie"
    else:
        info["outcome"] = "marked"

    # ── facts for the stage-health tables (every product) ──
    evals = _evaluations(cj)
    prefilter = meta.get("rules_prefilter") or {}
    info["prefilter_status"] = prefilter.get("status")
    cand_ids, rebuilt = _initial_candidates(meta, evals, tree)
    removed_ids = set()
    if prefilter.get("status") in PREFILTER_APPLIED:
        removed_ids = {tree.id_of(r.get("code")) for r in prefilter.get("removed") or []
                       if isinstance(r, dict)} - {None}
    reached_candidates = route not in MILVUS_ALONE_ROUTES and route != MILVUS_MULTI_ROUTE
    if reached_candidates and cand_ids:
        info["correct_in_candidates"] = bool(cand_ids & on_path)
        info["candidates_rebuilt"] = rebuilt
        info["prefilter_removed_correct"] = bool(removed_ids & on_path)

    for item_id, ev in evals.items():
        level = ev.get("depth")
        if item_id in on_path:
            info["path_evals"].append((level, ev.get("status")))
        elif tree.parent.get(item_id) in on_path or item_id in cand_ids:
            # A direct rival of the correct branch: a sibling of a correct node, or a
            # starting candidate. Nodes under an already-wrong branch are left out.
            info["rival_evals"].append((level, ev.get("status")))

    if entry.get("had_conflict"):
        matched_leaves = {i for i, ev in evals.items() if ev.get("status") == "MATCH" and
                          tree.fc.get(str(ev.get("hs_code", "")).ljust(10, "0"), {}).get("IsLeaf") == 1}
        milvus_leaves = {tree.id_of(c.get("code")) for c in meta.get("milvus_suggested_codes") or []
                         if isinstance(c, dict)} if route == MILVUS_MULTI_ROUTE else set()
        info["conflict"] = {"correct_in": actual_id in matched_leaves | milvus_leaves,
                            "chosen": correct}

    if info["outcome"] not in FAILED or info["lost_stage"]:
        return info

    # ── where the correct branch was lost ──
    def lost(stage, detail=None, level=None, item_id=None):
        info["lost_stage"], info["lost_detail"], info["lost_level"] = stage, detail, level
        if item_id:
            ev = evals.get(item_id) or {}
            info["lost_code"] = ev.get("hs_code", "")
            info["lost_reason"] = (ev.get("status_reason") or ev.get("reasoning") or "")[:220]

    if route in MILVUS_ALONE_ROUTES:
        lost("milvus_alone")
    elif route == MILVUS_MULTI_ROUTE:
        lost("milvus_multi")
    elif not cand_ids & on_path:
        lost("candidates", detail=route)
    elif not (cand_ids - removed_ids) & on_path:
        lost("prefilter")
    else:
        path_ids = [i for i in evals if i in on_path]
        if not path_ids:
            lost("not_evaluated")
        else:
            deepest = max(path_ids, key=lambda i: evals[i].get("depth") or 0)
            ev = evals[deepest]
            level = ev.get("depth")
            if ev.get("status") == "MATCH":
                if deepest == actual_id:
                    lost("conflict" if entry.get("had_conflict") else "final", item_id=deepest)
                else:
                    lost("children_not_checked", level=level, item_id=deepest)
            else:
                lost("evaluate", detail=ev.get("status"), level=level, item_id=deepest)

    # ── for a wrong code: where the wrong branch was accepted ──
    if info["outcome"] in WRONG:
        if route in MILVUS_ALONE_ROUTES:
            info["accepted_by"] = "milvus_alone"
        elif pred_id is None:
            info["accepted_by"] = "not_evaluated"
        else:
            root_first = list(reversed(tree.chain(pred_id)))
            first_wrong = next((i for i in root_first if i not in on_path and i in evals), None)
            if first_wrong is None:
                info["accepted_by"] = "milvus_multi" if route == MILVUS_MULTI_ROUTE else "not_evaluated"
            else:
                info["accepted_by"] = evals[first_wrong].get("status")
                info["accepted_level"] = evals[first_wrong].get("depth")
    return info


def analyse_results(rows, tree):
    """`rows`: a results DataFrame (as run_test.py builds it) or a list of row dicts."""
    if hasattr(rows, "to_dict"):
        rows = rows.to_dict(orient="records")
    return [analyse_row(row, tree) for row in rows]


# ── labels (HTML, with hover terms) ───────────────────────────────────────────
def lost_label(info):
    stage, detail, level = info["lost_stage"], info["lost_detail"], info["lost_level"]
    branch = term("הענף הנכון", "branch")
    if stage == "candidates":
        return f"{branch} לא הוצע ברשימת המועמדים (מסלול {term(detail or '?')})"
    if stage == "evaluate":
        what = "פסל" if detail == "CONTRADICTION" else "לא הצליח לאשר"
        return (f"{term('evaluate_candidates')} {what} את {term('הצומת הנכון', 'correct_node')} "
                f"({verdict_term(detail)}), ב{level_term(level)}")
    if stage == "children_not_checked":
        return (f"{term('evaluate_candidates')} אישר את {branch} ב{level_term(level)}, "
                "אבל הילדים שלו לא נבדקו")
    return {
        "extraction": f"{term('hscode_manager')} לא חילץ מוצר",
        "technical": term("תקלה טכנית (השרת לא ענה או החזיר שגיאה)", "technical"),
        "milvus_alone": f"Milvus החליט לבד על עלה שגוי ({term('milvus_single_leaf')}), בלי בדיקה של LLM",
        "milvus_multi": f"Milvus החזיר כמה עלים ({term('milvus_multiple_leaves')}), ו{branch} לא נבחר",
        "prefilter": f"{term('rules_prefilter')} הוציא את {branch}",
        "not_evaluated": f"{branch} היה ברשימה, אבל לא נבדק",
        "conflict": f"העלה הנכון קיבל {term('MATCH')}, אבל {term('resolve_conflicts')} בחר עלה אחר",
        "final": f"העלה הנכון קיבל {term('MATCH')}, אבל דווח קוד אחר ({term('handle_insufficient / build_final_json', 'final_report')})",
    }.get(stage, esc(stage or "לא ידוע"))


def lost_sort_key(info):
    return (STAGE_ORDER.get(info["lost_stage"], 99), str(info["lost_detail"]), info["lost_level"] or 0)


def accepted_label(info):
    by, level = info["accepted_by"], info["accepted_level"]
    wrong_node = term("צומת שגוי", "first_wrong")
    if by == "MATCH":
        return f"{term('evaluate_candidates')} נתן {term('MATCH')} ל{wrong_node}, ב{level_term(level)}"
    if by == "INSUFFICIENT_INFORMATION":
        return f"ה{wrong_node} קיבל רק {term('INSUFFICIENT')} ודווח בכל זאת, ב{level_term(level)}"
    if by == "CONTRADICTION":
        return f"ה{wrong_node} קיבל {term('CONTRADICTION')} ודווח בכל זאת, ב{level_term(level)}"
    return {
        "milvus_alone": f"Milvus החליט לבד ({term('milvus_single_leaf')}), בלי בדיקה של LLM",
        "milvus_multi": f"נבחר מבין כמה עלים של Milvus ({term('milvus_multiple_leaves')})",
        "not_evaluated": f"דווח בלי שנבדק ({term('אב משותף', 'common_parent')} של מועמדים פתוחים)",
    }.get(by, "לא ידוע")


def accepted_sort_key(info):
    order = {"milvus_alone": 0, "milvus_multi": 1, "MATCH": 2, "INSUFFICIENT_INFORMATION": 3,
             "CONTRADICTION": 4, "not_evaluated": 5}
    return (order.get(info["accepted_by"], 9), info["accepted_level"] or 0)


# ── aggregation and table helpers ─────────────────────────────────────────────
def fmt_count(values):
    """Average over runs; whole numbers stay whole."""
    avg = sum(values) / len(values)
    return str(int(avg)) if avg == int(avg) else f"{avg:.1f}"


def fmt_pct(part, whole):
    return f"{100 * part / whole:.0f}%" if whole else "-"


def html_table(headers, rows, num_from=1):
    """Cells are HTML. Columns from index `num_from` on are numbers."""
    head = "".join(f"<th>{h}</th>" for h in headers)
    body = []
    for row in rows:
        cells = []
        for i, cell in enumerate(row):
            cls = ' class="num"' if i >= num_from else ""
            cells.append(f"<td{cls}>{cell}</td>")
        body.append("<tr>" + "".join(cells) + "</tr>")
    return f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table>"


def grouped_counts(runs, select, key, label):
    """Rows of (label, [count per run]) for items passing `select`, grouped by `key`."""
    labels = {}
    per_run = []
    for infos in runs.values():
        counter = collections.Counter()
        for info in infos:
            if select(info):
                k = key(info)
                counter[k] += 1
                labels.setdefault(k, label(info))
        per_run.append(counter)
    keys = sorted({k for c in per_run for k in c})
    return [(labels[k], [c[k] for c in per_run]) for k in keys], per_run


def bar(share):
    return f'<div class="bar"><span style="width:{max(share * 100, 0.5):.1f}%"></span></div>'


# ── report sections ───────────────────────────────────────────────────────────
def section_overview(runs):
    """The coarse picture first: which node lost the failed products."""
    n_runs = len(runs)
    all_infos = [i for infos in runs.values() for i in infos]
    failed = [i for i in all_infos if i["outcome"] in FAILED]
    n_wrong = sum(i["outcome"] in WRONG for i in failed)
    total = len(all_infos)
    avg = lambda n: fmt_count([n / n_runs])  # noqa: E731
    by_node = collections.defaultdict(lambda: [0, 0])
    for i in failed:
        by_node[node_of(i)][0 if i["outcome"] in WRONG else 1] += 1
    rows = []
    for key, name in NODES:
        wrong, nocode = by_node.get(key, (0, 0))
        if not wrong + nocode:
            continue
        share = (wrong + nocode) / len(failed)
        rows.append([term(name, key), avg(wrong), avg(nocode), avg(wrong + nocode),
                     f"{share * 100:.0f}%", bar(share)])
    per_run = " (ממוצע על ההרצות)" if n_runs > 1 else ""
    return (
        "<section class='overview'><h2>תמונה ראשונית: באיזה node נפלו הכישלונות</h2>"
        f"<p><b>{avg(len(failed))}</b> מתוך {avg(total)} מוצרים נכשלו{per_run}: "
        f"{avg(n_wrong)} קיבלו קוד שגוי, "
        f"ו-{avg(len(failed) - n_wrong)} לא קיבלו קוד בכלל. "
        f"כל מוצר שנכשל נספר ב-node שבו {term('הענף הנכון', 'branch')} יצא מהתהליך. "
        "העבר את העכבר על שם של node כדי לראות מה הוא עושה.</p>"
        + html_table(["node", "קוד שגוי", "לא חזר קוד", "סה\"כ", "אחוז מהכישלונות", ""], rows)
        + "</section>"
    )


def section_outcomes(runs):
    names = list(runs)
    totals = [len(infos) for infos in runs.values()]
    rows = []
    for key, _ in OUTCOMES:
        counts = [sum(1 for i in infos if i["outcome"] == key) for infos in runs.values()]
        if not any(counts):
            continue
        cells = [outcome_term(key)] + [str(c) for c in counts]
        if len(names) > 1:
            cells.append(fmt_count(counts))
        cells.append(fmt_pct(sum(counts), sum(totals)))
        rows.append(cells)
    headers = ["מה חזר"] + [esc(n) for n in names] + (["ממוצע"] if len(names) > 1 else []) + ["אחוז"]
    return (
        "<h2>1. מה חזר מהאיג'נט</h2>"
        "<p>כל מוצר נכנס לשורה אחת. \"נכון\" ו\"נכון חלקית\" הם בדיוק מה שסקריפט האיוולואציה סופר "
        "כנכון. שלוש שורות ה\"שגוי\" מחולקות לפי מה שהאיג'נט אמר על התשובה שלו "
        f"({term('SUCCESS')}, {term('NEEDS_CLARIFICATION')}, {term('מאושר', 'confirmed')}).</p>"
        + html_table(headers, rows)
    )


def section_lost(runs):
    """One row per place of loss; the error types split only in the number columns."""
    n_runs = len(runs)
    labels = {}
    counts = collections.defaultdict(lambda: [0, 0])  # key -> [wrong, no code], all runs
    for infos in runs.values():
        for i in infos:
            if i["outcome"] in FAILED:
                key = lost_sort_key(i)
                labels.setdefault(key, lost_label(i))
                counts[key][0 if i["outcome"] in WRONG else 1] += 1
    n_failed = sum(w + n for w, n in counts.values())
    avg = lambda n: fmt_count([n / n_runs])  # noqa: E731
    rows = []
    for key in sorted(counts):
        wrong, nocode = counts[key]
        rows.append([labels[key], avg(wrong), avg(nocode), avg(wrong + nocode),
                     fmt_pct(wrong + nocode, n_failed)])
    total_wrong = sum(w for w, _ in counts.values())
    rows.append(["<b>סה\"כ</b>", avg(total_wrong), avg(n_failed - total_wrong), avg(n_failed),
                 "100%"])
    note = " המספרים הם ממוצע על ההרצות." if n_runs > 1 else ""
    return (
        f"<h2>2. איפה {term('הענף הנכון', 'branch')} נפל (בפירוט)</h2>"
        "<p>הפירוט של התמונה הראשונית. כל שורה היא מקום אחד שבו הענף של הקוד הנכון יצא "
        "מהתהליך, לפי הסדר שבו השלבים רצים. העמודות מחלקות את המוצרים שנפלו שם לפי סוג "
        f"הכישלון.{note}</p>"
        + html_table(["איפה נפל", "קוד שגוי", "לא חזר קוד", "סה\"כ", "אחוז מכל הכישלונות"], rows)
    )


def section_accepted(runs):
    rows_out = []
    for outcome in ("full_lie", "partial_lie", "marked"):
        rows, _ = grouped_counts(
            runs, lambda i, o=outcome: i["outcome"] == o, accepted_sort_key, accepted_label)
        for label, counts in rows:
            rows_out.append([outcome_term(outcome), label, fmt_count(counts)])
    return (
        "<h2>3. איפה ענף שגוי התקבל (רק כשחזר קוד שגוי)</h2>"
        f"<p>לכל קוד שגוי: מה קרה ל{term('צומת השגוי הראשון', 'first_wrong')} בענף שלו.</p>"
        + html_table(["מה האיג'נט אמר", "איך הענף השגוי התקבל", "כמות"], rows_out, num_from=2)
    )


def section_health(runs):
    all_infos = [i for infos in runs.values() for i in infos]
    n_runs = len(runs)
    avg = lambda n: fmt_count([n / n_runs])  # noqa: E731
    is_correct = lambda i: i["outcome"] in ("exact", "partial")  # noqa: E731
    parts = ["<h2>4. כמה טוב כל שלב עובד (על כל המוצרים)</h2>",
             "<p>כאן נספרים כל המוצרים, לא רק אלה שנכשלו. אלה המספרים שמראים אם שינוי בשלב "
             "מסוים עזר לו.</p>"]

    # Milvus alone
    alone = [i for i in all_infos if i["route"] in MILVUS_ALONE_ROUTES]
    multi = [i for i in all_infos if i["route"] == MILVUS_MULTI_ROUTE]
    rows = [[f"Milvus החליט לבד ({term('milvus_single_leaf')} / {term('milvus_synthetic_leaf')})",
             avg(len(alone)), fmt_pct(sum(map(is_correct, alone)), len(alone))]]
    if multi:
        rows.append([f"Milvus החזיר כמה עלים ({term('milvus_multiple_leaves')})", avg(len(multi)),
                     fmt_pct(sum(map(is_correct, multi)), len(multi))])
    parts.append(f"<h3>{term('milvus_search')}: Milvus בלי LLM</h3>"
                 + html_table(["מקרה", "כמות", "אחוז נכון"], rows))

    # Candidate recall by route
    by_route = collections.defaultdict(list)
    rebuilt = 0
    for i in all_infos:
        if i["correct_in_candidates"] is not None:
            by_route[i["route"]].append(i["correct_in_candidates"])
            rebuilt += i["candidates_rebuilt"]
    rows = [[term(route or "?"), avg(len(v)), fmt_pct(sum(v), len(v))]
            for route, v in sorted(by_route.items(), key=lambda kv: -len(kv[1]))]
    flat = [x for v in by_route.values() for x in v]
    rows.append(["<b>סה\"כ</b>", avg(len(flat)), fmt_pct(sum(flat), len(flat))])
    rebuilt_note = (f" ב-{avg(rebuilt)} מוצרים הרשימה {term('שוחזרה', 'reconstructed')}."
                    if rebuilt else "")
    parts.append(f"<h3>יצירת המועמדים ({term('llm_direct_classify')} או Milvus)</h3>"
                 f"<p>{term('הענף הנכון ברשימה', 'candidate_recall')}, לפי מסלול.{rebuilt_note}</p>"
                 + html_table(["מסלול", "מוצרים", "הענף הנכון ברשימה"], rows))

    # Prefilter
    statuses = collections.Counter(i["prefilter_status"] for i in all_infos
                                   if i["correct_in_candidates"] is not None)
    removed_correct = sum(i["prefilter_removed_correct"] for i in all_infos)
    rows = [[term(s) if s else term("אין שדה (כבוי)", "prefilter_absent"), avg(c)]
            for s, c in statuses.most_common()]
    rows.append([f"הוציא צומת מ{term('הענף הנכון', 'branch')}", avg(removed_correct)])
    parts.append(f"<h3>{term('rules_prefilter')}</h3>"
                 "<p>המצב של ה-prefilter בכל מוצר שהגיע לבדיקת מועמדים.</p>"
                 + html_table(["מצב", "כמות"], rows))

    # Evaluate by level
    path_by_level = collections.defaultdict(collections.Counter)
    rival_by_level = collections.defaultdict(collections.Counter)
    for i in all_infos:
        for level, status in i["path_evals"]:
            path_by_level[level][status] += 1
        for level, status in i["rival_evals"]:
            rival_by_level[level][status] += 1
    levels = sorted(set(path_by_level) | set(rival_by_level), key=lambda x: x or 0)

    def cell(part, whole):
        return f"{avg(part)} ({fmt_pct(part, whole)})" if whole else "-"

    correct_rows, rival_rows = [], []
    for level in levels:
        p, r = path_by_level[level], rival_by_level[level]
        np_, nr = sum(p.values()), sum(r.values())
        if np_:
            correct_rows.append([level_term(level), avg(np_), cell(p["MATCH"], np_),
                                 cell(p["CONTRADICTION"], np_),
                                 cell(p["INSUFFICIENT_INFORMATION"], np_)])
        if nr:
            rival_rows.append([level_term(level), avg(nr), cell(r["MATCH"], nr),
                               cell(r["CONTRADICTION"], nr), cell(r["INSUFFICIENT_INFORMATION"], nr)])

    # A worked reading of the busiest row, so the table explains itself.
    example = ""
    if path_by_level:
        lv = max(path_by_level, key=lambda x: sum(path_by_level[x].values()))
        p = path_by_level[lv]
        n = sum(p.values())
        example = (
            f"<p><b>דוגמה לקריאה:</b> ב{level_term(lv)}, הצומת מהענף הנכון נבדק {avg(n)} פעמים. "
            f"ב-{avg(p['MATCH'])} מהן ({fmt_pct(p['MATCH'], n)}) הוא קיבל MATCH, והבדיקה המשיכה "
            f"למטה. ב-{avg(p['CONTRADICTION'])} ({fmt_pct(p['CONTRADICTION'], n)}) הוא נפסל, "
            f"וב-{avg(p['INSUFFICIENT_INFORMATION'])} ({fmt_pct(p['INSUFFICIENT_INFORMATION'], n)}) "
            "הבדיקה נתקעה עליו.</p>")
    parts.append(
        f"<h3>{term('evaluate_candidates')}: מה קרה בכל {term('רמה', 'level')} בעץ</h3>"
        "<p>evaluate_candidates יורד בעץ רמה אחת בכל איטרציה, ולכן כל רמה היא איטרציה. "
        "שתי הטבלאות עונות על שתי שאלות נפרדות.</p>"
        f"<p><b>א. כשהצומת מהענף הנכון נבדק ברמה הזו, מה הוא קיבל?</b> "
        f"כאן רוצים כמה שיותר MATCH. ({term('צומת נכון', 'correct_node')})</p>"
        + html_table([term("רמה", "level"), "כמה פעמים נבדק",
                      f"קיבל {term('MATCH')}: טוב, ממשיכים למטה",
                      f"קיבל {term('CONTRADICTION')}: נפסל בטעות",
                      f"קיבל {term('INSUFFICIENT')}: נתקע"], correct_rows)
        + example
        + f"<p><b>ב. כשצומת שגוי שמתחרה בו נבדק ברמה הזו, מה הוא קיבל?</b> "
        f"כאן רוצים כמה שפחות MATCH. ({term('צומת מתחרה', 'rival_node')})</p>"
        + html_table([term("רמה", "level"), "כמה פעמים נבדק",
                      f"קיבל {term('MATCH')}: התקבל בטעות",
                      f"קיבל {term('CONTRADICTION')}: נפסל, טוב",
                      f"קיבל {term('INSUFFICIENT')}"], rival_rows))

    # Conflict
    conflicts = [i["conflict"] for i in all_infos if i["conflict"]]
    with_correct = [c for c in conflicts if c["correct_in"]]
    rows = [["היה קונפליקט בין כמה עלים", avg(len(conflicts))],
            ["העלה הנכון היה בין העלים בקונפליקט", avg(len(with_correct))],
            ["מתוכם, העלה הנכון נבחר", avg(sum(c["chosen"] for c in with_correct))]]
    parts.append(f"<h3>{term('resolve_conflicts')}: בחירה בין כמה עלים</h3>"
                 + html_table(["", "כמות"], rows))

    # Trust in what the agent said
    def said(i):
        if i["outcome"] in NO_CODE or i["outcome"] == "bad_expected":
            return None
        if i["status"] == "SUCCESS":
            if i["route"] in MILVUS_ALONE_ROUTES:
                return (0, f"{term('SUCCESS')}, Milvus לבד")
            if i["code_confirmed"]:
                return (1, f"{term('SUCCESS')}, אחרי בדיקת LLM")
            return (2, f"{term('SUCCESS')}, אבל הקוד {term('לא מאושר (סתירה בין השדות)', 'fields_conflict')}")
        if i["code_confirmed"]:
            return (3, f"לא סופי, אבל {term('אב מאושר', 'confirmed_parent')}")
        return (4, f"לא סופי, והקוד {term('לא מאושר', 'unconfirmed')}")
    groups = collections.defaultdict(list)
    for i in all_infos:
        key = said(i)
        if key:
            groups[key].append(is_correct(i))
    rows = [[label, avg(len(v)), fmt_pct(sum(v), len(v))]
            for (_, label), v in sorted(groups.items())]
    parts.append("<h3>כמה אפשר לסמוך על מה שהאיג'נט אומר</h3>"
                 "<p>מוצרים שחזר להם קוד, לפי מה שהאיג'נט אמר על הקוד, ואחוז הנכונים בכל קבוצה.</p>"
                 + html_table(["מה האיג'נט אמר", "כמות", "אחוז נכון"], rows))

    odd = [i for i in all_infos if i["n_products"] not in (0, 1)]
    if odd:
        parts.append(f"<p>ב-{avg(len(odd))} מוצרים {term('hscode_manager')} חילץ יותר ממוצר אחד "
                     "מההודעה. הדוח בודק רק את הראשון.</p>")
    return "".join(parts)


def section_examples(runs):
    multi = len(runs) > 1
    groups = collections.defaultdict(list)
    for run, infos in runs.items():
        for i in infos:
            if i["outcome"] in FAILED:
                groups[lost_sort_key(i)].append((run, i))
    parts = ["<h2>5. דוגמאות: כל המוצרים שנכשלו, לפי השלב שבו נפלו</h2>",
             "<p>לחיצה על שורה פותחת את רשימת המוצרים. \"הנימוק\" הוא מה ש-evaluate_candidates "
             "כתב על הצומת הנכון שנפל.</p>"]
    for key in sorted(groups):
        items = groups[key]
        rows = []
        for run, i in items:
            rows.append(([esc(run)] if multi else []) + [
                esc(i["description"]), f"<code>{esc(i['expected'])}</code>",
                f"<code>{esc(i['predicted'] or '-')}</code>", outcome_term(i["outcome"]),
                f"<code>{esc(i['lost_code'])}</code>", esc(i["lost_reason"])])
        headers = (["הרצה"] if multi else []) + ["תיאור", "קוד נכון", "קוד שחזר", "מה חזר",
                                                 "הצומת שנפל", "הנימוק"]
        parts.append(f"<details><summary>{lost_label(items[0][1])} ({len(items)})</summary>"
                     + html_table(headers, rows, num_from=len(headers)) + "</details>")
    return "".join(parts)


CSS = """
:root { --bg:#ffffff; --fg:#1f2328; --muted:#59636e; --line:#d1d9e0; --head:#f6f8fa;
        --accent:#0969da; --bar:#0969da; --tip-bg:#1f2328; --tip-fg:#ffffff; --box:#f6f8fa; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#0d1117; --fg:#e6edf3; --muted:#9198a1; --line:#3d444d; --head:#151b23;
          --accent:#4493f8; --bar:#4493f8; --tip-bg:#e6edf3; --tip-fg:#0d1117; --box:#151b23; }
}
body { background:var(--bg); color:var(--fg); font-family:system-ui,"Segoe UI",Arial,sans-serif;
       max-width:1100px; margin:0 auto; padding:16px; line-height:1.5; }
h1 { font-size:1.5em; margin-bottom:4px; }
h2 { font-size:1.2em; margin-top:32px; border-bottom:1px solid var(--line); padding-bottom:4px; }
h3 { font-size:1.05em; margin-top:20px; }
p { color:var(--muted); margin:6px 0 10px; }
.overview { background:var(--box); border:1px solid var(--line); border-radius:8px; padding:4px 16px 8px; margin-top:16px; }
.overview h2 { border:none; margin-top:12px; }
table { border-collapse:collapse; width:100%; margin:8px 0 16px; font-size:0.92em; }
th, td { border:1px solid var(--line); padding:5px 8px; text-align:right; vertical-align:top; }
th { background:var(--head); }
td.num { text-align:left; white-space:nowrap; font-variant-numeric:tabular-nums; }
.bar { width:160px; height:10px; background:var(--line); border-radius:5px; overflow:hidden; }
.bar span { display:block; height:100%; background:var(--bar); margin-right:auto; }
code { direction:ltr; unicode-bidi:embed; font-size:0.95em; }
details { margin:6px 0; border:1px solid var(--line); border-radius:6px; padding:4px 10px; }
summary { cursor:pointer; }
.term { border-bottom:1px dotted var(--muted); cursor:help; position:relative; }
.term:hover::after, .term:focus::after {
  content:attr(data-tip); position:absolute; top:100%; right:0; z-index:10; margin-top:4px;
  width:max-content; max-width:320px; white-space:normal; text-align:right; direction:rtl;
  background:var(--tip-bg); color:var(--tip-fg); padding:6px 9px; border-radius:6px;
  font-size:0.85rem; font-weight:normal; line-height:1.45; box-shadow:0 2px 8px rgba(0,0,0,.25); }
"""


def build_stage_report(run_dfs, title="", book=None):
    """HTML page for one or more runs ({run name: results DataFrame or list of row dicts})."""
    tree = Tree(book or load_customs_book())
    runs = {name: analyse_results(df, tree) for name, df in run_dfs.items()}
    n = sum(len(v) for v in runs.values())
    runs_note = f"{len(runs)} הרצות, " if len(runs) > 1 else ""
    return (
        '<!doctype html><html lang="he" dir="rtl"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>Stage report</title><style>{CSS}</style></head><body>"
        f"<h1>איפה המסווג נכשל{(': ' + esc(title)) if title else ''}</h1>"
        f"<p>{runs_note}{n} מוצרים. מונח עם קו מנוקד מתחתיו: העבר עליו את העכבר להסבר.</p>"
        + section_overview(runs) + section_outcomes(runs) + section_lost(runs)
        + section_accepted(runs) + section_health(runs) + section_examples(runs)
        + "</body></html>"
    )


def write_stage_report(run_dfs, path, title="", book=None):
    with open(path, "w", encoding="utf-8") as f:
        f.write(build_stage_report(run_dfs, title=title, book=book))
    return path


def log_report_to_mlflow(path):
    """Attach the report to the active MLflow run, if there is one."""
    try:
        import mlflow
        if mlflow.active_run() is not None:
            mlflow.log_artifact(path)
            return True
    except Exception as e:  # the report must never break an evaluation run
        print(f"Could not log the stage report to MLflow: {e}")
    return False


def main(argv):
    out = None
    if "-o" in argv:
        k = argv.index("-o")
        out = argv[k + 1]
        argv = argv[:k] + argv[k + 2:]
    if not argv:
        print(__doc__)
        return 1
    csv.field_size_limit(2**31 - 1)  # full_result holds the whole agent response
    run_dfs = {}
    for p in argv:
        name = os.path.splitext(os.path.basename(p))[0].replace("classification-results-", "")
        if name in run_dfs:  # same file name from another folder
            name = f"{name} ({len(run_dfs) + 1})"
        with open(p, encoding="utf-8", newline="") as f:
            run_dfs[name] = list(csv.DictReader(f))
    out = out or os.path.join(os.path.dirname(os.path.abspath(argv[0])), "stage-report.html")
    write_stage_report(run_dfs, out)
    print(f"Stage report written to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
