"""Uniform field normalization (Phase 2 2a.2) — clean location + experience for ALL
sources at ingest.

Today only RSS jobs are LLM-cleaned; the structured sources (ATS/JobSpy/Naukri/...)
carry RAW source fields, which is why they read "unclean/ambiguous" (a location might
be "Bengaluru, India", "Remote - Anywhere", or junk; experience is often missing or
free-form). These rule-based normalizers give the display + the bot's location/exp
matching a consistent, clean value. Groq is reserved for the messy remainder (L1
borderline tier) — not called here.

Pure functions, no network.
"""
import re

from src.pipeline.categorize import guess_experience

# ---------------- location ----------------
_REMOTE_RE = re.compile(r"\b(remote|work\s*from\s*home|wfh|anywhere|fully\s*remote)\b", re.I)
_HYBRID_RE = re.compile(r"\bhybrid\b", re.I)

# variant -> canonical Indian city (order matters: multi-word keys before their suffix)
_CITY_CANON = {
    "new delhi": "Delhi", "delhi ncr": "Delhi", "ncr": "Delhi", "delhi": "Delhi",
    "navi mumbai": "Mumbai", "bombay": "Mumbai", "mumbai": "Mumbai",
    "bengaluru": "Bangalore", "bangalore": "Bangalore",
    "gurugram": "Gurgaon", "gurgaon": "Gurgaon",
    "secunderabad": "Hyderabad", "hyderabad": "Hyderabad",
    "madras": "Chennai", "chennai": "Chennai",
    "calcutta": "Kolkata", "kolkata": "Kolkata",
    "cochin": "Kochi", "kochi": "Kochi",
    "trivandrum": "Thiruvananthapuram", "thiruvananthapuram": "Thiruvananthapuram",
    "vizag": "Visakhapatnam", "visakhapatnam": "Visakhapatnam",
    "pune": "Pune", "noida": "Noida", "ahmedabad": "Ahmedabad", "coimbatore": "Coimbatore",
    "jaipur": "Jaipur", "indore": "Indore", "chandigarh": "Chandigarh", "nagpur": "Nagpur",
}


def normalize_location(raw) -> str:
    """Canonicalize a location string to a clean display value.
    Known city > 'Remote' > 'Hybrid' > cleaned raw > 'India'."""
    s = (raw or "").strip()
    if not s:
        return "India"
    low = s.lower()
    remote = bool(_REMOTE_RE.search(low))
    hybrid = bool(_HYBRID_RE.search(low))

    city = None
    for variant, canon in _CITY_CANON.items():
        if re.search(rf"\b{re.escape(variant)}\b", low):
            city = canon
            break

    if city:
        return f"{city} (Hybrid)" if hybrid else city
    if remote:
        return "Remote"
    if hybrid:
        return "Hybrid"
    # strip trailing ", India" noise; title-case the remainder
    cleaned = re.sub(r"[,\s]+india\b", "", low).strip(" ,-")
    if not cleaned or cleaned in ("in", "ind"):
        return "India"
    return cleaned.title()[:60]


# ---------------- experience ----------------
_NULLISH = ("", "null", "none", "n/a", "na", "not specified", "not disclosed", "not mentioned")
# plural-tolerant, but intern(?:ship|s)? still won't fire on "internal"/"international"
_ENTRY_RE = re.compile(r"\b(freshers?|entry[\s-]*level|intern(?:ship|s)?|graduates?|"
                       r"trainees?|new[\s-]?grad|campus)\b", re.I)
_SENIOR_RE = re.compile(r"\b(senior|lead|principal|staff|head|director)\b", re.I)
_RANGE_RE = re.compile(r"(\d+)\s*(?:-|to|–)\s*(\d+)\s*\+?\s*(?:yrs?|years?)?", re.I)
_PLUS_RE = re.compile(r"(\d+)\s*\+\s*(?:yrs?|years?)?", re.I)
_SINGLE_RE = re.compile(r"(\d+)\s*(?:yrs?|years?)", re.I)


def normalize_experience(raw_exp, title: str = "") -> str:
    """Clean an experience string to a canonical band; fall back to title inference."""
    s = (raw_exp or "").strip()
    if s.lower() in _NULLISH:
        return guess_experience(title)  # may be None

    low = s.lower()
    if _ENTRY_RE.search(low):
        return "Entry-level"

    m = _RANGE_RE.search(low)
    if m:
        lo, hi = int(m.group(1)), int(m.group(2))
        if hi < lo:
            lo, hi = hi, lo
        return f"{lo}-{hi} years"
    m = _PLUS_RE.search(low)
    if m:
        return f"{int(m.group(1))}+ years"
    m = _SINGLE_RE.search(low)
    if m:
        return f"{int(m.group(1))}+ years"

    if _SENIOR_RE.search(low):
        return "Senior-level"

    # unparseable free text -> prefer a title-based guess, else a tidy version of the raw
    return guess_experience(title) or s[:40]


# ---------------- employment type ----------------
_JOBTYPE_INTERN_RE = re.compile(r"\bintern(?:ship|s)?\b", re.I)


def normalize_job_type(raw_type, title: str = "") -> str:
    """Clean an employment-type value to a display-safe STRING.

    Several ATS APIs (notably Keka's `jobType`, and some other Indian HRMS boards) return
    the employment type as a NUMERIC enum code, not text. Blindly stringifying it would
    surface a meaningless "2" to users AND -- before the pipeline guarded it -- a raw int
    here failed JobSchema's strict `str` validation and aborted the whole source run. So:
      - an "intern" in the title always wins (keeps the old to_schema behaviour);
      - a real text value is kept (trimmed);
      - anything else (numeric code, None, blank) falls back to the "Full-time" default.
    job_type is a cosmetic display field, so the default is the safe, honest choice; if a
    per-board code table is ever needed (e.g. Keka 1/2/3 -> Full/Part/Intern) map it here.
    """
    if title and _JOBTYPE_INTERN_RE.search(title):
        return "Internship"
    if isinstance(raw_type, str):
        s = raw_type.strip()
        if s:
            return s[:40]
    return "Full-time"


def experience_band(exp_str) -> str:
    """Bucket a (normalized) experience string into a BOUNDED band — for metric labels +
    per-experience log counts. One of: entry / junior / mid / senior / unknown."""
    s = (exp_str or "").strip().lower()
    if s in _NULLISH:
        return "unknown"
    if _ENTRY_RE.search(s) or "0-1" in s or "0-2" in s:
        return "entry"
    if _SENIOR_RE.search(s):
        return "senior"
    m = re.search(r"(\d+)", s)
    if m:
        y = int(m.group(1))
        if y <= 1:
            return "entry"
        if y <= 3:
            return "junior"
        if y <= 6:
            return "mid"
        return "senior"
    return "unknown"
