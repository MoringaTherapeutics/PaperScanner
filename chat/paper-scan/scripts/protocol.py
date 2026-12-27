"""Protocol scoring. Claude judges each step; this file checks the evidence and does the arithmetic."""
import json
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

RUBRIC = json.loads((Path(__file__).resolve().parent.parent / "protocol_rubric.json").read_text(encoding="utf-8"))
STEPS = {s["id"]: s for s in RUBRIC["steps"]}
LEVELS = {p["level"]: p for p in RUBRIC["pitfall_intensity"]}
MIN_QUOTE = 12


def _round(x):
    return x.quantize(Decimal("0.1"), ROUND_HALF_UP)


def steps_score(credits):
    """{step_id: full|partial|none|na} -> 0 to 10, weighted; 'na' steps leave the total."""
    used = {i: c for i, c in credits.items() if c != "na"}
    possible = sum(STEPS[i]["weight"] for i in used)
    earned = sum(Decimal(str(RUBRIC["credit"][c])) * STEPS[i]["weight"] for i, c in used.items())
    return _round(10 * earned / possible)


def strength(score, level):
    return _round(Decimal(str(score)) * Decimal(str(LEVELS[level]["multiplier"])))


def check(p, doc_norm, normalize):
    """Return (problems, score row, step rows). Any problem means nothing is saved."""
    if not isinstance(p, dict):
        return ["protocol section is missing"], None, None
    bad, credits, steps = [], {}, []
    for s in p.get("steps") or []:
        i, c = s.get("id"), s.get("credit")
        quote, note = (s.get("quote") or "").strip(), (s.get("note") or "").strip()
        if i not in STEPS or i in credits:
            bad.append(f"step {i}: unknown or repeated")
            continue
        if c not in ("full", "partial", "none", "na"):
            bad.append(f"step {i}: credit must be full, partial, none or na")
            continue
        if c in ("full", "partial"):
            if len(quote) < MIN_QUOTE:
                bad.append(f"step {i}: {c} credit needs a quote from the paper")
            elif normalize(quote) not in doc_norm:
                bad.append(f"step {i}: quote not found in the paper")
        elif not note:
            bad.append(f"step {i}: say in 'note' why the credit is {c}")
        if c == "na" and not STEPS[i].get("na_allowed"):
            bad.append(f"step {i}: always applies, cannot be na")
        credits[i] = c
        steps.append({"step_id": i, "credit": c, "quote": quote or None, "note": note or None})
    if set(STEPS) - set(credits):
        bad.append(f"steps not scored: {sorted(set(STEPS) - set(credits))}")
    level, pitfalls = p.get("pitfall_intensity"), (p.get("pitfalls") or "").strip()
    if level not in LEVELS or isinstance(level, bool):
        bad.append("pitfall_intensity must be 0, 1, 2 or 3")
    elif (level == 0) == bool(pitfalls):
        bad.append("intensity 0 means no pitfalls listed; 1 to 3 need them listed")
    elif credits.get(25) == "none" and level < 3:
        bad.append("basis not stated (step 25 none) is a severe pitfall: intensity must be 3")
    text = {k: (p.get(k) or "").strip() for k in ("techniques_used", "protocol_details", "study_architecture", "steps_rationale")}
    bad += [f"{k} is empty" for k, v in text.items() if not v]
    for k, allowed in (("protocol_title", RUBRIC["titles"]), ("protocol_endpoints", RUBRIC["endpoints"])):
        vals = p.get(k)
        if not isinstance(vals, list) or not vals or [v for v in vals if v not in allowed]:
            bad.append(f"{k} must be a list taken from protocol_rubric.json")
        else:
            text[k] = "; ".join(vals)
    if bad:
        return bad, None, None
    score = steps_score(credits)
    final = strength(score, level)
    return [], {
        **text, "steps_score": float(score), "pitfall_intensity": level, "protocol_strength": float(final),
        "pitfalls": pitfalls or "None seen", "rubric_version": RUBRIC["version"],
        "score_rationale": f"{final}: steps score {score} x {LEVELS[level]['multiplier']} for pitfall intensity {level}. "
                           f"Steps: {text['steps_rationale']}"}, steps
