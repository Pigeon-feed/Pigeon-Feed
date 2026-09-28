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
    # Added 2026-09-28. Codes follow the vehicle-registration style already used above
    # (TS, OD). A place that names only one of these stays a state place, never a city.
    "bihar": ("IN-BR", "BR"), "jharkhand": ("IN-JH", "JH"), "assam": ("IN-AS", "AS"),
    "goa": ("IN-GA", "GA"), "chhattisgarh": ("IN-CG", "CG"),
    "uttarakhand": ("IN-UK", "UK"), "himachal pradesh": ("IN-HP", "HP"),
    "jammu and kashmir": ("IN-JK", "JK"), "jammu & kashmir": ("IN-JK", "JK"),
    "sikkim": ("IN-SK", "SK"), "tripura": ("IN-TR", "TR"), "manipur": ("IN-MN", "MN"),
    "meghalaya": ("IN-ML", "ML"), "mizoram": ("IN-MZ", "MZ"), "nagaland": ("IN-NL", "NL"),
    "arunachal pradesh": ("IN-AR", "AR"),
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


def _city(label: str, state_code: str) -> tuple[str, str, str, str]:
    city_id = label.lower()
    return (f"IN-{state_code}-{city_id.upper().replace(' ', '-')}", label, city_id, state_code)


# ---- Added 2026-09-28: the extended gazetteer ------------------------------------------------
# Measured on dev, last 24 h: 970 of 5,750 processed jobs had `places: []` and
# `location_resolution: "unresolved"`. The raw text was almost always a real Indian place --
# "Nanakramguda" 78, "Ahmedabad" 62, "Jaipur" 21, "Indore" 20 ... -- that the 16-name table above
# did not know. The feed's legacy vocabularies (categorize._CITY_RE, normalize._CITY_CANON)
# already accepted these names for eligibility and display; only this contract lacked them.
#
# Two kinds of entry, kept apart on purpose:
#   (a) a LOCALITY inside a metro ("Nanakramguda", "Andheri", "Penamaluru") names the metro's
#       own city place, as an alias. It is not a different city.
#   (b) a separate CITY or TOWN keeps its own name and its own state, even when it sits in a
#       metro area: Faridabad is Haryana, Mohali is Punjab, Thane is Thane. The contract has no
#       "metro area" field. The bot folds these into its onboarding metros itself (its
#       LOCATION_MAP turns city_id "faridabad" into delhi and "mohali" into chandigarh), so
#       nothing is lost by stating the truth here. This is the same rule already used for Noida
#       and Gurugram above.
#
# Left out deliberately, so they stay unresolved: names that are two different Indian places
# (Bilaspur CG/HP, Aurangabad MH/BR, Dwarka Delhi/Gujarat, Kolar Karnataka / Kolar Road Bhopal),
# short names that are ordinary words (Pali, Mau, Gaya, Tada), and names that are also well-known
# foreign places (Financial District, Salt Lake, Lalitpur).
#
# These entries are weaker evidence than the table above, so they are only used when the text
# names no foreign country (scalar) or the structured country is India or absent. Otherwise a
# "Salem, Oregon, United States" row would gain an Indian place and become India-eligible.
_METRO_LOCALITIES = {
    "hyderabad": ("nanakramguda", "gachibowli", "madhapur", "kondapur", "kukatpally",
                  "hitec city", "hitech city", "cyberabad", "kokapet", "manikonda",
                  "begumpet", "banjara hills", "jubilee hills", "ameerpet", "secunderabad",
                  "miyapur", "nallagandla", "shamshabad", "ramoji film city", "hyderbad"),
    "bengaluru": ("whitefield", "electronic city", "marathahalli", "bellandur", "koramangala",
                  "hsr layout", "sarjapur", "hebbal", "indiranagar", "jp nagar", "jayanagar",
                  "yelahanka", "devanahalli", "bommasandra", "manyata", "hennur"),
    "pune": ("hinjewadi", "hinjawadi", "kharadi", "magarpatta", "hadapsar", "wakad", "baner",
             "viman nagar", "kalyani nagar", "aundh", "balewadi"),
    "mumbai": ("andheri", "goregaon", "powai", "bandra kurla", "lower parel", "malad",
               "vikhroli", "airoli", "vashi", "belapur", "mahape", "turbhe", "bombay"),
    "gurugram": ("udyog vihar", "cyber hub", "dlf cyber city", "golf course road",
                 "sohna road"),
    "delhi": ("saket", "okhla", "nehru place", "connaught place", "jasola"),
    "chennai": ("ambattur", "sriperumbudur", "oragadam", "sholinganallur", "perungudi",
                "thoraipakkam", "siruseri", "taramani", "porur", "guindy", "velachery",
                "tidel park", "madras"),
    "kolkata": ("rajarhat", "calcutta"),
    "kochi": ("ernakulam", "kakkanad", "infopark", "cochin"),
}
_REGIONAL_CITIES = {
    "GJ": ("Ahmedabad", "Surat", "Vadodara", "Rajkot", "Gandhinagar", "Anand", "Bharuch",
           "Ankleshwar", "Dahej", "Jhagadia", "Halol", "Sanand", "Jamnagar", "Bhavnagar",
           "Bhuj", "Morbi", "Vapi", "Valsad", "Navsari", "Godhra", "Dabhoi", "Borsad",
           "Surendranagar", "Botad", "Dahod", "Mehsana", "Junagadh", "Gandhidham", "Nadiad",
           "Viramgam"),
    "RJ": ("Jaipur", "Jodhpur", "Udaipur", "Ajmer", "Alwar", "Sikar", "Bikaner", "Neemrana",
           "Bhilwara"),
    "MP": ("Indore", "Bhopal", "Jabalpur", "Gwalior", "Ujjain", "Burhanpur", "Sagar", "Raisen",
           "Vidisha", "Pithampur", "Dewas", "Ratlam", "Satna", "Rewa"),
    "UP": ("Lucknow", "Kanpur", "Agra", "Varanasi", "Prayagraj", "Ghaziabad", "Aligarh",
           "Bareilly", "Mathura", "Moradabad", "Gorakhpur", "Meerut", "Jhansi", "Azamgarh",
           "Ghazipur", "Baraut"),
    "HR": ("Faridabad", "Sonipat", "Manesar", "Bawal", "Rewari", "Panchkula", "Ambala",
           "Karnal", "Hisar", "Rohtak", "Panipat", "Bhiwani", "Bahadurgarh"),
    "PB": ("Mohali", "Ludhiana", "Amritsar", "Jalandhar", "Patiala", "Bathinda", "Zirakpur",
           "Kharar", "Rajpura"),
    "CH": ("Chandigarh",),
    "MH": ("Nagpur", "Nashik", "Thane", "Solapur", "Kolhapur", "Sangli", "Miraj", "Amravati",
           "Akola", "Wardha", "Bhandara", "Hingoli", "Nanded", "Parbhani", "Dhule", "Jalgaon",
           "Kalyan", "Dombivli", "Bhiwandi", "Vasai", "Virar", "Panvel", "Ambernath",
           "Badlapur", "Ulhasnagar", "Talegaon", "Chakan", "Kopargaon", "Ahmednagar", "Latur",
           "Satara", "Ratnagiri"),
    "KA": ("Mysuru", "Mangaluru", "Hubballi", "Belagavi", "Tumakuru", "Ballari", "Hosapete",
           "Udupi", "Hassan", "Davanagere", "Shivamogga"),
    "TN": ("Hosur", "Salem", "Madurai", "Tiruchirappalli", "Tirunelveli", "Tiruppur", "Erode",
           "Vellore", "Thanjavur", "Kanchipuram", "Krishnagiri", "Namakkal", "Dharmapuri",
           "Cuddalore", "Nagercoil", "Mayiladuthurai", "Karur"),
    "KL": ("Thiruvananthapuram", "Kozhikode", "Thrissur", "Kollam", "Kannur"),
    "TS": ("Warangal", "Khammam", "Karimnagar", "Nizamabad"),
    "AP": ("Vijayawada", "Visakhapatnam", "Tirupati", "Guntur", "Nellore", "Eluru", "Ongole",
           "Chittoor", "Kurnool", "Kakinada", "Rajahmundry", "Anantapur", "Pydibimavaram"),
    "WB": ("Howrah", "Durgapur", "Asansol", "Siliguri", "Barasat", "Kharagpur"),
    "OD": ("Bhubaneswar", "Cuttack", "Rourkela", "Jharsuguda"),
    "JH": ("Ranchi", "Jamshedpur", "Dhanbad", "Bokaro"),
    "BR": ("Patna", "Muzaffarpur", "Bhagalpur"),
    "CG": ("Raipur", "Bhilai"),
    "UK": ("Dehradun", "Haridwar", "Roorkee", "Mussoorie"),
    "HP": ("Dharamshala", "Shimla", "Baddi"),
    "AS": ("Guwahati", "Sibsagar"),
    "MN": ("Imphal",), "SK": ("Gangtok",), "TR": ("Agartala",), "AR": ("Itanagar",),
    "ML": ("Shillong",), "GA": ("Madgaon", "Panaji"), "PY": ("Puducherry",),
}
# Other spellings of an entry above -> that entry (lower case).
_REGIONAL_SPELLINGS = {
    "baroda": "vadodara", "anklesvar": "ankleshwar", "allahabad": "prayagraj",
    "sonepat": "sonipat", "nasik": "nashik", "mysore": "mysuru", "mangalore": "mangaluru",
    "hubli": "hubballi", "belgaum": "belagavi", "tumkur": "tumakuru", "bellary": "ballari",
    "hospet": "hosapete", "davangere": "davanagere", "shimoga": "shivamogga",
    "trichy": "tiruchirappalli", "tirupur": "tiruppur", "kancheepuram": "kanchipuram",
    "trivandrum": "thiruvananthapuram", "technopark": "thiruvananthapuram",
    "calicut": "kozhikode", "hanamkonda": "warangal", "vizag": "visakhapatnam",
    "tirupathi": "tirupati", "penamaluru": "vijayawada", "kanuru": "vijayawada",
    "talegaon-dabhade": "talegaon", "margao": "madgaon", "pondicherry": "puducherry",
}
_EXTENDED_CITY_NAMES = {}
for _state_code, _labels in _REGIONAL_CITIES.items():
    for _label in _labels:
        _EXTENDED_CITY_NAMES[_label.lower()] = _city(_label, _state_code)
for _alias, _canonical in _REGIONAL_SPELLINGS.items():
    _EXTENDED_CITY_NAMES[_alias] = (_EXTENDED_CITY_NAMES.get(_canonical)
                                    or _CITY_NAMES[_canonical])
for _metro, _localities in _METRO_LOCALITIES.items():
    for _locality in _localities:
        _EXTENDED_CITY_NAMES[_locality] = _CITY_NAMES[_metro]
assert not set(_EXTENDED_CITY_NAMES) & set(_CITY_NAMES)


def _city_hits(text: str, table: dict) -> list[tuple[int, tuple, str]]:
    hits = []
    for alias in sorted(table, key=len, reverse=True):
        m = re.search(rf"\b{re.escape(alias)}\b", text)
        if m:
            hits.append((m.start(), table[alias], alias))
    return hits


# Text that names a work mode or a scope but no physical place: "Work from home", "Remote",
# "Worldwide - Remote". Such a row has nothing left to resolve.
_NO_PLACE_WORDS_RE = re.compile(
    r"\b(remote(?:ly)?|work\s*from\s*home|wfh|fully|worldwide|global(?:ly)?|anywhere|"
    r"in\s+the\s+world|india|only|based|first)\b", re.I)


def _names_no_place(raw: str) -> bool:
    return not re.sub(r"[^a-z]+", "", _NO_PLACE_WORDS_RE.sub(" ", raw.lower()))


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
    tables = (_CITY_NAMES,) if country not in (None, "IN") else (_CITY_NAMES, _EXTENDED_CITY_NAMES)
    for table in tables:
        for alias in sorted(table, key=len, reverse=True):
            if re.search(rf"\b{re.escape(alias)}\b", low):
                pid, label, city_id, state_code = table[alias]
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
    foreign_places = []
    seen_foreign = set()
    for name, code in _COUNTRY_CODES.items():
        if code != "IN" and code not in seen_foreign and re.search(rf"\b{re.escape(name)}\b", low):
            seen_foreign.add(code)
            foreign_places.append(Place(f"COUNTRY-{code}", "country", name.title(),
                                        country_code=code, raw_fragment=name))
    # Naukri writes "Surat(Surat Navsari Road )", "Rohtak(Rohtak Sonipat Main Rd)": the text in
    # brackets is a locality or a road inside the city before it, not a second city. Read the
    # text outside brackets first; read inside only when the outside names nothing.
    outside = re.sub(r"\([^)]*\)", " ", low)
    hits = []
    for text in (outside, low):
        hits = _city_hits(text, _CITY_NAMES)
        if not foreign_places:
            hits += _city_hits(text, _EXTENDED_CITY_NAMES)
        if hits:
            break
    places, seen = [], set()
    for _, (pid, label, city_id, state_code), alias in sorted(hits):
        if pid not in seen:
            seen.add(pid)
            places.append(Place(pid, "city", label, city_id, state_code, "IN", raw,
                                "alias" if alias != label.lower() else "exact"))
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
    elif not places and mode == "remote" and raw and _names_no_place(raw):
        # "Work from home", "Remote", "Worldwide - Remote": the employer named a work mode and
        # no place. The text is fully understood; work_mode and remote_scope carry the answer.
        resolution = "resolved"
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
