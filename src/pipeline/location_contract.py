"""Lossless job-location evidence and the only feed-side India verdict.

The legacy pipeline reduced geography to one display string and then asked a Boolean question.
This module deliberately keeps three answers (eligible/ineligible/unknown), physical places,
work mode, remote scope and provenance separate.  Legacy helpers delegate here; adapters may
provide richer structured evidence without joining it into a string first.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
from typing import Iterable, Optional

CONTRACT_VERSION = "job-location/v1"

_OPAQUE_RE = re.compile(r"^\s*\d+\s+locations?\s*$", re.I)
_REMOTE_RE = re.compile(r"\b(remote|work\s*from\s*home|wfh|fully\s*remote)\b", re.I)
_HYBRID_RE = re.compile(r"\bhybrid\b", re.I)
_GLOBAL_RE = re.compile(
    r"\b(worldwide|global(?:ly)?|anywhere(?:\s+in\s+the\s+world)?|"
    r"no\s+location\s+restrictions?)\b", re.I,
)
_INDIA_REMOTE_RE = re.compile(r"\bremote\s*[-,/]?\s*(?:india|in)\b", re.I)
_FOREIGN_REMOTE_RE = re.compile(
    r"\bremote\s*[-,/]?\s*(?:us|usa|united states|uk|canada|europe|emea|apac)\b", re.I,
)
_DETAIL_LOCATION_PATTERNS = (
    re.compile(r"(?im)^\s*(?:job\s+)?location\s*[:\-]\s*([^\n.;|]{2,80})"),
    re.compile(r"(?i)\bthis\s+(?:role|position)\s+is\s+(?:based|located)\s+in\s+([^\n.;|]{2,80})"),
    re.compile(r"(?i)\b(?:role|position)\s+(?:based|located)\s+in\s+([^\n.;|]{2,80})"),
)
_COUNTRY_CODES = {
    "india": "IN", "in": "IN", "bharat": "IN",
    "united states": "US", "usa": "US", "us": "US",
    "united kingdom": "GB", "uk": "GB", "canada": "CA", "singapore": "SG",
    "australia": "AU", "germany": "DE", "france": "FR", "japan": "JP",
    "united arab emirates": "AE", "uae": "AE",
}
_STATE_NAMES = {
    "andhra pradesh": ("IN-AP", "AP"), "karnataka": ("IN-KA", "KA"),
    "kerala": ("IN-KL", "KL"), "maharashtra": ("IN-MH", "MH"),
    "tamil nadu": ("IN-TN", "TN"), "telangana": ("IN-TS", "TS"),
    "telengana": ("IN-TS", "TS"), "delhi": ("IN-DL", "DL"),
    "uttar pradesh": ("IN-UP", "UP"), "haryana": ("IN-HR", "HR"),
    "west bengal": ("IN-WB", "WB"), "gujarat": ("IN-GJ", "GJ"),
    "rajasthan": ("IN-RJ", "RJ"), "madhya pradesh": ("IN-MP", "MP"),
    "punjab": ("IN-PB", "PB"), "odisha": ("IN-OD", "OD"),
}
_CITY_NAMES = {
    "bengaluru": ("IN-KA-BENGALURU", "Bengaluru", "bengaluru", "KA"),
    "bangalore": ("IN-KA-BENGALURU", "Bengaluru", "bengaluru", "KA"),
    "banglore": ("IN-KA-BENGALURU", "Bengaluru", "bengaluru", "KA"),
    "hyderabad": ("IN-TS-HYDERABAD", "Hyderabad", "hyderabad", "TS"),
    "mumbai": ("IN-MH-MUMBAI", "Mumbai", "mumbai", "MH"),
    "pune": ("IN-MH-PUNE", "Pune", "pune", "MH"),
    "chennai": ("IN-TN-CHENNAI", "Chennai", "chennai", "TN"),
    "coimbatore": ("IN-TN-COIMBATORE", "Coimbatore", "coimbatore", "TN"),
    "delhi": ("IN-DL-DELHI", "Delhi", "delhi", "DL"),
    "new delhi": ("IN-DL-DELHI", "Delhi", "delhi", "DL"),
    "noida": ("IN-UP-NOIDA", "Noida", "noida", "UP"),
    "gurgaon": ("IN-HR-GURUGRAM", "Gurugram", "gurugram", "HR"),
    "gurugram": ("IN-HR-GURUGRAM", "Gurugram", "gurugram", "HR"),
    "gurgoan": ("IN-HR-GURUGRAM", "Gurugram", "gurugram", "HR"),
    "kolkata": ("IN-WB-KOLKATA", "Kolkata", "kolkata", "WB"),
    "kochi": ("IN-KL-KOCHI", "Kochi", "kochi", "KL"),
}


@dataclass(frozen=True)
class Place:
    place_id: str
    kind: str
    display_name: str
    city_id: Optional[str] = None
    state_code: Optional[str] = None
    country_code: Optional[str] = None
    raw_fragment: Optional[str] = None
    resolution: str = "exact"


@dataclass(frozen=True)
class LocationFacts:
    raw_location: Optional[str]
    places: tuple[Place, ...] = field(default_factory=tuple)
    work_mode: str = "unknown"
    remote_scope: Optional[str] = None
    allowed_country_codes: tuple[str, ...] = field(default_factory=tuple)
    location_scope: str = "unknown"
    india_eligibility: str = "unknown"
    india_eligibility_reason: str = "missing_evidence"
    location_resolution: str = "unresolved"
    location_source: str = "missing"
    display: str = ""
    location_contract_version: str = CONTRACT_VERSION

    def payload(self) -> dict:
        result = asdict(self)
        result["places"] = [asdict(p) for p in self.places]
        result["allowed_country_codes"] = list(self.allowed_country_codes)
        result["location"] = result.pop("display")
        return result


def _flatten_structured(items: Optional[Iterable]) -> list[dict]:
    out = []
    for item in items or ():
        if isinstance(item, str):
            if item.strip():
                out.append({"name": item.strip()})
        elif isinstance(item, dict):
            out.append(item)
    return out


def _structured_place(item: dict) -> Optional[Place]:
    country_raw = str(item.get("country_code") or item.get("countryCode") or
                      item.get("country") or item.get("countryName") or "").strip()
    country = _COUNTRY_CODES.get(country_raw.lower(), country_raw.upper() if len(country_raw) == 2 else None)
    city = str(item.get("city") or "").strip()
    state = str(item.get("state") or item.get("region") or "").strip()
    name = str(item.get("name") or item.get("display_name") or "").strip()
    raw = str(item.get("raw_fragment") or name or ", ".join(x for x in (city, state, country_raw) if x)).strip()
    low = raw.lower()
    for alias in sorted(_CITY_NAMES, key=len, reverse=True):
        if re.search(rf"\b{re.escape(alias)}\b", low):
            pid, label, city_id, state_code = _CITY_NAMES[alias]
            return Place(pid, "city", label, city_id, state_code, country or "IN", raw,
                         "alias" if alias != label.lower() else "exact")
    for alias in sorted(_STATE_NAMES, key=len, reverse=True):
        if re.search(rf"\b{re.escape(alias)}\b", low):
            pid, state_code = _STATE_NAMES[alias]
            return Place(pid, "state", alias.title(), None, state_code, country or "IN", raw,
                         "alias" if alias == "telengana" else "exact")
    if country:
        return Place(f"COUNTRY-{country}", "country", country_raw or country,
                     country_code=country, raw_fragment=raw or None)
    if raw:
        return Place("UNRESOLVED", "unknown", raw, raw_fragment=raw,
                     resolution="unresolved")
    return None


def _scalar_places(raw: str) -> list[Place]:
    # Preserve mixed-country openings instead of treating the first foreign token as a veto.
    # Structured country evidence still scopes an individual structured place before aliases.
    # For scalar text, known Indian places and explicit foreign countries are independent
    # evidence: ``Bangalore, Singapore`` must retain both and remain India-eligible.
    low = raw.lower()
    hits = []
    for alias in sorted(_CITY_NAMES, key=len, reverse=True):
        m = re.search(rf"\b{re.escape(alias)}\b", low)
        if m:
            hits.append((m.start(), _CITY_NAMES[alias], alias))
    places, seen = [], set()
    for _, (pid, label, city_id, state_code), alias in sorted(hits):
        if pid not in seen:
            seen.add(pid)
            places.append(Place(pid, "city", label, city_id, state_code, "IN", raw,
                                "alias" if alias != label.lower() else "exact"))
    foreign_places = []
    seen_foreign = set()
    for name, code in _COUNTRY_CODES.items():
        if code != "IN" and code not in seen_foreign and re.search(rf"\b{re.escape(name)}\b", low):
            seen_foreign.add(code)
            foreign_places.append(Place(f"COUNTRY-{code}", "country", name.title(),
                                        country_code=code, raw_fragment=name))
    if places:
        return places + foreign_places
    for alias in sorted(_STATE_NAMES, key=len, reverse=True):
        if re.search(rf"\b{re.escape(alias)}\b", low):
            pid, state_code = _STATE_NAMES[alias]
            return [Place(pid, "state", alias.title(), state_code=state_code,
                          country_code="IN", raw_fragment=raw,
                          resolution="alias" if alias == "telengana" else "exact")]
    if re.search(r"\b(india|bharat|pan[\s-]*india)\b", low):
        return [Place("COUNTRY-IN", "country", "India", country_code="IN", raw_fragment=raw)] + foreign_places
    return foreign_places


def _anchored_detail_location(detail_text: object) -> Optional[str]:
    """Extract only an explicit job-location statement from already-fetched detail text.

    This intentionally does not search for arbitrary city names: an employer office list or
    travel requirement is not evidence that the opening is based there.
    """
    raw = str(detail_text or "")[:8000]
    if not raw.strip():
        return None
    try:
        from bs4 import BeautifulSoup
        text = BeautifulSoup(raw, "html.parser").get_text("\n")
    except Exception:
        text = re.sub(r"<[^>]+>", " ", raw)
    text = text.replace("\xa0", " ")
    if re.search(r"(?i)\bremote\s+(?:within|in)\s+india\b", text):
        return "Remote - India"
    for pattern in _DETAIL_LOCATION_PATTERNS:
        match = pattern.search(text)
        if match:
            return " ".join(match.group(1).split())[:120]
    return None


def parse_location(raw_location=None, *, structured_places=None, work_mode=None,
                   remote_scope=None, allowed_country_codes=None, india_context=False,
                   location_source=None, detail_text=None) -> LocationFacts:
    raw = str(raw_location).strip() if raw_location is not None and str(raw_location).strip() else None
    text = raw or ""
    detail_location = _anchored_detail_location(detail_text)
    mode = str(work_mode or "").strip().lower()
    if mode not in {"onsite", "hybrid", "remote"}:
        mode_text = " ".join(value for value in (text, detail_location or "") if value)
        mode = ("hybrid" if _HYBRID_RE.search(mode_text) else
                "remote" if _REMOTE_RE.search(mode_text) else "unknown")
    scope = str(remote_scope or "").strip().lower() or None
    if mode == "remote" and not scope:
        if _GLOBAL_RE.search(text):
            scope = "global"
        elif _INDIA_REMOTE_RE.search(text):
            scope = "india"
        elif _FOREIGN_REMOTE_RE.search(text):
            scope = "restricted"
        else:
            scope = "india" if india_context else "unknown"
    if mode == "remote" and detail_location and _INDIA_REMOTE_RE.search(detail_location):
        scope = "india"
    allowed = tuple(sorted({str(c).upper() for c in (allowed_country_codes or ()) if c}))

    structured = _flatten_structured(structured_places)
    places = [p for p in (_structured_place(item) for item in structured) if p]
    if not places and raw and not _OPAQUE_RE.match(raw):
        places = _scalar_places(raw)
    resolved_before_detail = any(p.resolution != "unresolved" for p in places)
    if detail_location and not resolved_before_detail:
        detail_places = _scalar_places(detail_location)
        known = {p.place_id for p in places}
        places.extend(p for p in detail_places if p.place_id not in known)
        if mode == "remote" and "india" in detail_location.lower() and not scope:
            scope = "india"

    country_codes = {p.country_code for p in places if p.country_code}
    has_india = "IN" in country_codes
    has_foreign = any(c != "IN" for c in country_codes)
    unresolved = any(p.resolution == "unresolved" for p in places)

    if has_india:
        eligibility, reason = "eligible", "india_place" if any(p.kind != "country" for p in places) else "india_country"
    elif scope == "global":
        eligibility, reason = "eligible", "global_remote"
    elif scope == "india" or (mode == "remote" and "IN" in allowed):
        eligibility, reason = "eligible", "india_country"
    elif scope == "restricted" and allowed and "IN" not in allowed:
        eligibility, reason = "ineligible", "foreign_only"
    elif has_foreign and not unresolved:
        eligibility, reason = "ineligible", "foreign_only"
    elif india_context:
        eligibility, reason = "eligible", "native_board_context"
    elif raw and _OPAQUE_RE.match(raw):
        eligibility, reason = "unknown", "opaque_summary"
    elif not raw and not structured:
        eligibility, reason = "unknown", "missing_evidence"
    else:
        # Retain the old broad India place vocabulary only as a catalog fallback. It no longer
        # owns admission or display; this v1 object does.
        from src.pipeline.categorize import _legacy_is_foreign, _legacy_is_india
        if _legacy_is_india(text):
            eligibility, reason = "eligible", "india_place"
        elif _legacy_is_foreign(text):
            eligibility, reason = "ineligible", "foreign_only"
        else:
            eligibility, reason = "unknown", "conflicting_evidence" if unresolved else "missing_evidence"

    resolved_places = [p for p in places if p.resolution != "unresolved"]
    if unresolved and resolved_places:
        resolution = "partial"
    elif unresolved or not resolved_places:
        resolution = "unresolved"
    else:
        resolution = "resolved"

    if len(places) > 1:
        location_scope = "multi_place"
    elif places and places[0].kind == "state":
        location_scope = "statewide"
    elif places and places[0].kind == "country":
        location_scope = "countrywide"
    elif places:
        location_scope = "specific"
    elif scope == "global":
        location_scope = "global"
    else:
        location_scope = "unknown"

    labels = []
    for place in places:
        if place.display_name not in labels and place.resolution != "unresolved":
            labels.append(place.display_name)
    if structured or (detail_location and not resolved_before_detail):
        display = ", ".join(labels[:6])
        if len(labels) > 6:
            display += f" +{len(labels) - 6} more"
        if mode == "hybrid" and display:
            display += " (Hybrid)"
        elif mode == "remote":
            display = "Remote" if not display else f"{display} (Remote)"
    elif raw:
        # Preserve the established reader-facing spellings while the new structured facts become
        # authoritative. The legacy renderer is no longer allowed to decide eligibility.
        from src.pipeline.normalize import _legacy_normalize_location
        display = _legacy_normalize_location(raw)
    elif eligibility == "eligible" and reason == "native_board_context":
        display = "India · location not specified"
    else:
        display = ""

    return LocationFacts(
        raw_location=raw, places=tuple(places), work_mode=mode, remote_scope=scope,
        allowed_country_codes=allowed, location_scope=location_scope,
        india_eligibility=eligibility, india_eligibility_reason=reason,
        location_resolution=resolution,
        location_source=("job_description" if detail_location and not resolved_before_detail
                         else location_source or ("listing" if raw or structured else "missing")),
        display=display,
    )
