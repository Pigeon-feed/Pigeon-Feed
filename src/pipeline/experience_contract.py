"""Canonical, auditable experience facts shared by gating and presentation."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Optional

from src.pipeline import experience as legacy


NUMERIC_PROVENANCE = {"jd_numeric", "structured_numeric"}
_PROVENANCE_ALIASES = {
    "jd": "jd_numeric",
    "structured": "structured_numeric",
    "jd_numeric": "jd_numeric",
    "structured_numeric": "structured_numeric",
    "board_label": "board_label",
    "derived_context": "derived_context",
    "title": "title",
    "unknown": "unknown",
}
_ZERO_RE = re.compile(
    r"(?i)\b(?:no\s+(?:prior\s+)?experience(?:\s+required)?|freshers?\s+(?:are\s+)?welcome|"
    r"zero\s+years?|0\s*(?:years?|yrs?)?)\b"
)
_PREFERRED_RE = re.compile(r"(?i)\b(?:preferred|preferably|desirable|ideally|nice to have)\b")
_REQUIRED_RE = re.compile(
    r"(?i)\b(?:required|requires?|requirements?|minimum|min\.?|at least|must have|should have|"
    r"not less than|more than|needs?|experience\s*[:\-]|yoe\s*[:\-])\b"
)
_HARD_MAX_RE = re.compile(
    r"(?i)\b(?:up\s+to|maximum(?:\s+of)?|max\.?|no\s+more\s+than|only)\s*"
    r"(?P<n>\d{1,2}(?:\.\d)?)\s*(?P<u>years?|yrs?|months?|mos?)\b"
)
_TRAILING_PREFERENCE_RE = re.compile(
    r"(?i)(?P<n>\d{1,2}(?:\.\d)?)\s*(?P<u>years?|yrs?|months?|mos?)\s*"
    r"(?:of\s+experience\s*)?(?:is\s+)?(?:preferred|preferable|desirable|ideal)\b"
)


@dataclass(frozen=True)
class ExperienceFacts:
    raw: Optional[str]
    minimum: Optional[float]
    maximum: Optional[float]
    semantic: str
    provenance: str
    explicit_zero: bool
    conflict: bool
    maximum_hard: bool
    display: Optional[str]
    normalized: Optional[str]


def canonical_provenance(value: object) -> str:
    return _PROVENANCE_ALIASES.get(str(value or "").strip().lower(), "unknown")


def _number(value: object) -> Optional[float]:
    return legacy._figure(value)


def _bounds(match) -> tuple[Optional[float], Optional[float]]:
    groups = match.groupdict()
    unit = groups.get("u")
    if groups.get("lo") is not None and groups.get("hi") is not None:
        low, high = _number(groups["lo"]), _number(groups["hi"])
        if low is None or high is None:
            return None, None
        low, high = legacy._to_years(low, unit), legacy._to_years(high, unit)
        return (low, high) if low <= high else (high, low)
    value = _number(groups.get("n"))
    if value is None:
        return None, None
    return legacy._to_years(value, unit), None


def _fmt_number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(round(value, 2)).rstrip("0").rstrip(".")


def _display_for(match, low: float, high: Optional[float]) -> str:
    groups = match.groupdict()
    unit = str(groups.get("u") or "years").lower()
    is_month = unit.startswith(("month", "mo"))
    if is_month:
        lo_native = _number(groups.get("lo") if groups.get("lo") is not None else groups.get("n"))
        hi_native = _number(groups.get("hi")) if groups.get("hi") is not None else None
        if hi_native is not None:
            return f"{_fmt_number(lo_native)}-{_fmt_number(hi_native)} months"
        return f"{_fmt_number(lo_native)} months"
    if high is not None:
        return f"{_fmt_number(low)}-{_fmt_number(high)} years"
    return f"{_fmt_number(low)}+ years"


def _jd_candidates(jd_text: object) -> tuple[list[dict], bool]:
    src = str(jd_text or "")
    text = legacy.strip_html(src) if ("<" in src or "&" in src) else src
    text = legacy._MD_ESCAPE_RE.sub(r"\1", text) if text else text
    if not text:
        return [], False
    explicit_zero = bool(_ZERO_RE.search(text))
    raw_matches = []
    for _name, self_qualified, regex in legacy._SHAPE_RES:
        for match in regex.finditer(text):
            raw_matches.append((match, self_qualified))
    raw_matches.sort(key=lambda item: (item[0].start(), -(item[0].end() - item[0].start())))
    picked, last_end = [], -1
    for match, self_qualified in raw_matches:
        if match.start() < last_end:
            continue
        picked.append((match, self_qualified))
        last_end = match.end()

    candidates = []
    for match, self_qualified in picked:
        low, high = _bounds(match)
        if low is None or low < 0 or low > 30 or (high is not None and high > 40):
            continue
        sentence = legacy._sentence_around(text, match.start(), match.end())
        if legacy._is_company_boilerplate(sentence):
            continue
        cue = bool(legacy._REQ_CUE_RE.search(sentence))
        if not self_qualified and not cue and legacy._reads_as_a_duration(match, sentence):
            continue
        semantic = ("preferred" if _PREFERRED_RE.search(sentence) else
                    "required" if self_qualified or _REQUIRED_RE.search(sentence) else "unknown")
        candidates.append({
            "raw": " ".join(match.group(0).split()),
            "minimum": low,
            "maximum": high,
            "semantic": semantic,
            "display": _display_for(match, low, high),
            "alternative": bool(re.search(r"(?i)\bor\b", sentence)),
        })
    occupied = [(item[0].start(), item[0].end()) for item in picked]
    for match in _TRAILING_PREFERENCE_RE.finditer(text):
        if any(match.start() < end and match.end() > start for start, end in occupied):
            continue
        value = _number(match.group("n"))
        if value is None:
            continue
        low = legacy._to_years(value, match.group("u"))
        candidates.append({
            "raw": " ".join(match.group(0).split()), "minimum": low, "maximum": None,
            "semantic": "preferred", "display": _display_for(match, low, None),
            "alternative": bool(re.search(r"(?i)\bor\b",
                                           legacy._sentence_around(text, match.start(), match.end()))),
        })
    return candidates, explicit_zero


def _direct_numeric(value: object) -> Optional[dict]:
    text = " ".join(str(value or "").strip().split())
    if not text:
        return None
    candidates, zero = _jd_candidates("Experience: " + text)
    if candidates:
        item = candidates[0]
        item["raw"] = text
        return item
    if zero:
        return {"raw": text, "minimum": 0.0, "maximum": None, "semantic": "required",
                "display": "No experience required", "alternative": False}
    return None


def _select(candidates: list[dict]) -> Optional[dict]:
    if not candidates:
        return None
    required = [item for item in candidates if item["semantic"] == "required"]
    pool = required or [item for item in candidates if item["semantic"] == "preferred"] or candidates
    alternatives = [item for item in pool if item["alternative"]]
    ordinary = [item for item in pool if not item["alternative"]]
    chosen_alt = min(alternatives, key=lambda item: item["minimum"]) if alternatives else None
    if ordinary:
        chosen = max(ordinary, key=lambda item: item["minimum"])
        if chosen_alt and chosen_alt["minimum"] > chosen["minimum"]:
            chosen = chosen_alt
        return chosen
    return chosen_alt or pool[0]


def build_experience_facts(*, jd_text: object = None, source_value: object = None,
                           source_raw: object = None, source_provenance: object = None,
                           title: object = None) -> ExperienceFacts:
    """Resolve grounded JD/structured facts without turning labels into numeric claims."""
    provenance = canonical_provenance(source_provenance)
    jd_candidates, explicit_zero = _jd_candidates(jd_text)
    jd_choice = _select(jd_candidates)
    source_choice = (_direct_numeric(source_raw if source_raw is not None else source_value)
                     if provenance in NUMERIC_PROVENANCE else None)

    choices = []
    if jd_choice:
        choices.append((jd_choice, "jd_numeric"))
    if source_choice:
        choices.append((source_choice, provenance))
    conflict = False
    if len(choices) > 1:
        mins = {round(float(item[0]["minimum"]), 6) for item in choices}
        conflict = len(mins) > 1
    choice, chosen_provenance = (max(choices, key=lambda item: item[0]["minimum"])
                                 if choices else (None, provenance))

    raw_text = str(source_raw if source_raw is not None else source_value or "").strip() or None
    if choice:
        raw_text = choice["raw"]
        minimum, maximum = choice["minimum"], choice["maximum"]
        semantic, display = choice["semantic"], choice["display"]
    else:
        minimum = maximum = None
        semantic, display = "unknown", None

    detail_text = legacy.strip_html(str(jd_text or ""))
    hard_match = _HARD_MAX_RE.search(detail_text)
    maximum_hard = False
    if hard_match:
        hard = legacy._to_years(float(hard_match.group("n")), hard_match.group("u"))
        minimum, maximum = 0.0, hard
        maximum_hard = True
        semantic = "required"
        raw_text = " ".join(hard_match.group(0).split())
        display = (f"Up to {_fmt_number(float(hard_match.group('n')))} "
                   f"{'months' if hard_match.group('u').lower().startswith(('month', 'mo')) else 'years'}")
        chosen_provenance = "jd_numeric"

    positive_minimum = minimum is not None and minimum > 0
    conflict = conflict or bool(explicit_zero and positive_minimum)
    if explicit_zero and minimum is None:
        minimum = 0.0
        display = "No experience required"
        raw_text = raw_text or "No experience required"
        if chosen_provenance == "unknown" and jd_text:
            chosen_provenance = "jd_numeric"
        semantic = "required"

    normalized = None
    if minimum is not None:
        if maximum is not None:
            normalized = f"{_fmt_number(minimum)}-{_fmt_number(maximum)} years"
        elif minimum == 0:
            normalized = "Entry-level"
        else:
            normalized = f"{_fmt_number(minimum)}+ years"
    elif source_value:
        # Keep a weak label available for ranking, never as a grounded numeric claim.
        normalized = str(source_value)[:40]

    if chosen_provenance not in NUMERIC_PROVENANCE:
        display = None
    if conflict:
        display = None
    return ExperienceFacts(
        raw=raw_text,
        minimum=minimum,
        maximum=maximum,
        semantic=semantic,
        provenance=chosen_provenance,
        explicit_zero=explicit_zero,
        conflict=conflict,
        maximum_hard=maximum_hard,
        display=display,
        normalized=normalized,
    )
