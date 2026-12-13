"""Ten-year career forecast from the active Horary KP Grid and Vimshottari DBA rows.

This module deliberately has no Natal or Transit dependencies. It reuses the
existing SutraJyotish planet-score and DBA decision functions without changing
those baseline engines.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional

from engine.prediction_engine import get_planet_events, get_planet_score
from engine.dasa_decision_engine import evaluate_dba, evaluate_event_dba

DATE_FORMATS = (
    "%d-%m-%Y %H:%M",
    "%d-%m-%Y %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d %H:%M:%S",
)


def _parse_datetime(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except (TypeError, ValueError):
            pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        # The current application stores Horary DBA dates as naive UTC values.
        # Preserve wall-clock fields if a timezone-aware ISO value is supplied.
        return parsed.replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _score(kp_grid: list, planet: str) -> Dict[str, Any]:
    info = get_planet_score(kp_grid, planet) or {}
    try:
        score = float(info.get("score", 0) or 0)
    except (TypeError, ValueError):
        score = 0.0
    return {
        "planet": planet,
        "score": score,
        "positive": float(info.get("positive", 0) or 0),
        "negative": float(info.get("negative", 0) or 0),
        "strength": str(info.get("strength", "NEUTRAL") or "NEUTRAL").upper(),
    }


def _classify_period(kp_grid: list, maha: str, bhukti: str, antara: str) -> Dict[str, Any]:
    strengths = [_score(kp_grid, p) for p in (maha, bhukti, antara)]
    scores = [x["score"] for x in strengths]
    decision = evaluate_dba(*scores)
    dba_status = str(decision.get("status", "MIXED")).upper()

    events = [get_planet_events(kp_grid, p) for p in (maha, bhukti, antara)]
    event_result = evaluate_event_dba(*events)
    event = str(event_result.get("event", "NONE")).upper()
    confidence = str(event_result.get("confidence", "LOW")).upper()

    # Preserve the application's established classifications and temporary
    # favourable rule. All-BAD is explicitly adverse; all other combinations
    # not covered by the legacy DBA rules remain MIXED rather than being guessed.
    if dba_status == "MAJOR_RISE":
        status = "POSITIVE"
        explanation = "Maha, Bhukti and Pratyantar all classify GOOD: a favourable period with potential for career or status improvement."
    elif dba_status == "NO_STATUS_RISE":
        status = "TEMPORARY_FAVOURABLE"
        event = "TEMPORARY_FAVOURABLE_EVENT"
        confidence = "MEDIUM"
        explanation = "Maha is BAD while Bhukti and Pratyantar are GOOD: temporary benefit may occur, without a lasting status-rise indication."
    elif dba_status == "STATUS_RETAINED":
        status = "MIXED"
        explanation = "Maha is GOOD while Bhukti and Pratyantar are BAD: status retention may coexist with financial or professional pressure."
    elif dba_status == "NO_IMPROVEMENT":
        status = "MIXED"
        explanation = "Maha and Bhukti are BAD while Pratyantar is GOOD: temporary support may occur, without a clear major rise."
    elif dba_status == "STAGNANT":
        status = "MIXED"
        explanation = "Maha and Pratyantar are GOOD but Bhukti is BAD: some relief is possible, without clear major advancement."
    elif dba_status == "INVESTMENT_PHASE":
        status = "MIXED"
        explanation = "Maha and Bhukti are GOOD but Pratyantar is BAD: expenditure, investment or expansion may dominate."
    elif all(score <= -120 for score in scores):
        status = "NEGATIVE"
        explanation = "All three DBA levels classify BAD: the period is adverse under the existing career scoring rules."
    else:
        status = "MIXED"
        explanation = "The combined DBA result is mixed or not explicitly classified by the existing DBA rules."

    # Event evidence can lower confidence, but cannot upgrade the score-based status.
    if status == "POSITIVE" and confidence == "LOW":
        confidence = "MEDIUM"
    elif status == "NEGATIVE" and confidence == "LOW":
        confidence = "MEDIUM"

    return {
        "maha": maha, "bhukti": bhukti, "antara": antara,
        "status": status, "dba_status": dba_status,
        "event": event, "confidence": confidence,
        "income": decision.get("income", "MIXED"),
        "dba_timeline": decision.get("timeline", ""),
        "dba_score": sum(scores), "planet_scores": strengths,
        "planet_strengths": [x["strength"] for x in strengths],
        "explanation": explanation,
    }


def build_horary_ten_year_forecast(
    kp_grid: list,
    vimshottari_rows: Iterable[dict],
    start_date: Optional[datetime] = None,
    years: int = 10,
) -> Dict[str, Any]:
    """Return all DBA periods and calendar-year summaries for a 10-year horizon.

    The horizon is clipped to [start_date, start_date + years]. Rows are retained
    regardless of whether they are positive, mixed, or negative. Coverage gaps
    are reported and never filled with synthetic periods.
    """
    if not isinstance(kp_grid, list) or not kp_grid:
        raise ValueError("A non-empty active Horary KP Grid is required.")
    try:
        years = int(years)
    except (TypeError, ValueError):
        years = 10
    years = max(1, min(years, 10))

    horizon_start = (start_date or datetime.utcnow()).replace(tzinfo=None)
    horizon_end = horizon_start + timedelta(days=365.2425 * years)
    periods: List[Dict[str, Any]] = []

    for source in (vimshottari_rows or []):
        if not isinstance(source, dict):
            continue
        start = _parse_datetime(source.get("start"))
        end = _parse_datetime(source.get("end"))
        if not start or not end or end <= start:
            continue
        if end <= horizon_start or start >= horizon_end:
            continue

        maha = str(source.get("maha", "") or "").strip()
        bhukti = str(source.get("antar", source.get("bhukti", "")) or "").strip()
        antara = str(source.get("pratyantar", source.get("antara", "")) or "").strip()
        if not (maha and bhukti and antara):
            continue

        clipped_start = max(start, horizon_start)
        clipped_end = min(end, horizon_end)
        result = _classify_period(kp_grid, maha, bhukti, antara)
        result.update({
            "start": clipped_start.strftime("%d-%m-%Y %H:%M"),
            "end": clipped_end.strftime("%d-%m-%Y %H:%M"),
            "start_iso": clipped_start.isoformat(sep=" "),
            "end_iso": clipped_end.isoformat(sep=" "),
            "source_start": start.strftime("%d-%m-%Y %H:%M"),
            "source_end": end.strftime("%d-%m-%Y %H:%M"),
        })
        periods.append(result)

    periods.sort(key=lambda p: p["start_iso"])

    annual = []
    for year_index in range(years):
        year_start = horizon_start + timedelta(days=365.2425 * year_index)
        year_end = min(horizon_start + timedelta(days=365.2425 * (year_index + 1)), horizon_end)
        overlapping = []
        for period in periods:
            p_start = _parse_datetime(period["start_iso"])
            p_end = _parse_datetime(period["end_iso"])
            if p_start and p_end and p_start < year_end and p_end > year_start:
                overlapping.append(period)
        counts = {key: sum(1 for p in overlapping if p["status"] == key)
                  for key in ("POSITIVE", "TEMPORARY_FAVOURABLE", "MIXED", "NEGATIVE")}
        covered_year_seconds = 0.0
        for period in overlapping:
            p_start = max(_parse_datetime(period["start_iso"]), year_start)
            p_end = min(_parse_datetime(period["end_iso"]), year_end)
            if p_end > p_start:
                covered_year_seconds += (p_end - p_start).total_seconds()
        year_seconds = (year_end - year_start).total_seconds()
        year_coverage = min(100.0, (covered_year_seconds / year_seconds * 100.0)) if year_seconds else 0.0
        if not overlapping:
            outlook = "NOT CLASSIFIED — NO SAVED DBA COVERAGE"
            evidence = "NONE"
            note = "No saved Horary Vimshottari DBA rows cover this year; no dated forecast is assigned."
        elif counts["POSITIVE"] and counts["NEGATIVE"]:
            outlook, evidence = "MIXED — POSITIVE AND ADVERSE PERIODS", "MULTIPLE PERIODS"
            note = "Both supportive and adverse DBA periods occur; review each dated period below."
        elif counts["POSITIVE"] and (counts["MIXED"] or counts["NEGATIVE"] or counts["TEMPORARY_FAVOURABLE"]):
            outlook, evidence = "MIXED WITH SUPPORTIVE WINDOWS", "MULTIPLE PERIODS"
            note = "Supportive windows exist, but the year also contains mixed, temporary or adverse periods."
        elif counts["POSITIVE"]:
            outlook, evidence = "SUPPORTIVE DBA WINDOWS", "STRONG DBA ALIGNMENT"
            note = "All listed periods are classified as major positive under the existing DBA score rules."
        elif counts["NEGATIVE"] and not (counts["MIXED"] or counts["TEMPORARY_FAVOURABLE"]):
            outlook, evidence = "CHALLENGING DBA WINDOWS", "ADVERSE DBA ALIGNMENT"
            note = "All listed periods are adverse under the existing DBA score rules."
        elif counts["TEMPORARY_FAVOURABLE"]:
            outlook, evidence = "TEMPORARY SUPPORT — NO ASSURED STATUS RISE", "LIMITED DBA ALIGNMENT"
            note = "Temporary favourable windows are present; they should not be read as lasting status rise."
        else:
            outlook, evidence = "MIXED / UNRESOLVED", "MIXED DBA ALIGNMENT"
            note = "The available DBA combinations do not establish a clear major rise or sustained adverse result."
        if overlapping and year_coverage < 99.0:
            outlook = "PARTIAL COVERAGE — " + outlook
            note += " Saved DBA rows cover only part of this forecast year; uncovered dates remain unclassified."
        annual.append({
            "year_number": year_index + 1,
            "coverage_percent": round(year_coverage, 1),
            "start": year_start.strftime("%d-%m-%Y"),
            "end": year_end.strftime("%d-%m-%Y"),
            "outlook": outlook,
            "evidence_strength": evidence,
            "note": note,
            "period_counts": counts,
            "period_count": len(overlapping),
            "periods": overlapping,
        })

    covered_seconds = sum(
        max(0.0, (_parse_datetime(p["end_iso"]) - _parse_datetime(p["start_iso"])).total_seconds())
        for p in periods
    )
    horizon_seconds = (horizon_end - horizon_start).total_seconds()
    coverage_ratio = min(1.0, covered_seconds / horizon_seconds) if horizon_seconds else 0.0

    return {
        "horizon_years": years,
        "horizon_start": horizon_start.strftime("%d-%m-%Y %H:%M"),
        "horizon_end": horizon_end.strftime("%d-%m-%Y %H:%M"),
        "coverage_percent": round(coverage_ratio * 100, 1),
        "coverage_complete": coverage_ratio >= 0.999,
        "period_count": len(periods),
        "periods": periods,
        "annual_outlook": annual,
        "source": "ACTIVE_HORARY_KP_GRID_AND_VIMSHOTTARI_DBA_ONLY",
        "limitations": [
            "No Natal chart or Transit calculations are used.",
            "Annual outlook is a summary of saved Horary DBA periods, not a probability of success.",
            "Years without saved DBA coverage are explicitly left unclassified.",
        ],
    }
