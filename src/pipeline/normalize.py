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

    # ---- Added 2026-08-27 ---------------------------------------------------------------
    # Two different jobs, kept deliberately separate.
    #
    # (a) A LOCALITY is not a city. "Nanakramguda" and "Gachibowli" ARE Hyderabad, "Whitefield"
    #     IS Bangalore, "Hinjewadi" IS Pune. Naming the metro is truthful and it is the only
    #     form the reader (and the bot's location map) can match. Measured on the live corpus,
    #     13.4% of stored jobs -- 5,273, of which 4,674 were delivered -- sat in a location
    #     that matched none of the nine onboarding options and therefore scored the same 0.4
    #     default for every user, whatever city they had chosen.
    "gachibowli": "Hyderabad", "nanakramguda": "Hyderabad", "madhapur": "Hyderabad",
    "kondapur": "Hyderabad", "kukatpally": "Hyderabad", "hitec city": "Hyderabad",
    "hitech city": "Hyderabad", "cyberabad": "Hyderabad", "financial district": "Hyderabad",
    "kokapet": "Hyderabad", "manikonda": "Hyderabad", "begumpet": "Hyderabad",
    "banjara hills": "Hyderabad", "jubilee hills": "Hyderabad", "ameerpet": "Hyderabad",
    "whitefield": "Bangalore", "electronic city": "Bangalore", "marathahalli": "Bangalore",
    "bellandur": "Bangalore", "koramangala": "Bangalore", "hsr layout": "Bangalore",
    "sarjapur": "Bangalore", "hebbal": "Bangalore", "indiranagar": "Bangalore",
    "jp nagar": "Bangalore", "jayanagar": "Bangalore", "yelahanka": "Bangalore",
    "devanahalli": "Bangalore", "bommasandra": "Bangalore", "manyata": "Bangalore",
    "hinjewadi": "Pune", "hinjawadi": "Pune", "kharadi": "Pune", "magarpatta": "Pune",
    "hadapsar": "Pune", "wakad": "Pune", "baner": "Pune", "viman nagar": "Pune",
    "kalyani nagar": "Pune", "pimpri": "Pune", "chinchwad": "Pune", "aundh": "Pune",
    "andheri": "Mumbai", "goregaon": "Mumbai", "powai": "Mumbai", "bandra kurla": "Mumbai",
    "lower parel": "Mumbai", "malad": "Mumbai", "vikhroli": "Mumbai", "airoli": "Mumbai",
    "vashi": "Mumbai", "belapur": "Mumbai", "mahape": "Mumbai", "turbhe": "Mumbai",
    "gurugram": "Gurgaon", "udyog vihar": "Gurgaon", "cyber hub": "Gurgaon",
    "dlf cyber city": "Gurgaon", "golf course road": "Gurgaon", "sohna road": "Gurgaon",
    "greater noida": "Noida", "gautam budh nagar": "Noida", "gautam buddha nagar": "Noida",
    "omr": "Chennai", "sholinganallur": "Chennai", "perungudi": "Chennai",
    "thoraipakkam": "Chennai", "siruseri": "Chennai", "taramani": "Chennai",
    "porur": "Chennai", "guindy": "Chennai", "velachery": "Chennai", "ambattur": "Chennai",
    "sriperumbudur": "Chennai", "oragadam": "Chennai", "tidel park": "Chennai",
    "salt lake": "Kolkata", "rajarhat": "Kolkata", "sector v": "Kolkata",
    "technopark": "Thiruvananthapuram", "infopark": "Kochi", "cybercity kochi": "Kochi",
    #
    # (b) A real CITY that is not a suburb of anything keeps its own name -- it is simply
    #     spelled canonically here so the same place is one value. Mapping Ahmedabad or Kochi
    #     onto a metro would be false: they are 500+ km from one, and the honest fix for them
    #     is an onboarding option, not a synonym. Volumes in the 10-day corpus are in brackets.
    "vizag": "Visakhapatnam", "visakhapatnam": "Visakhapatnam",
    "trivandrum": "Thiruvananthapuram", "thiruvananthapuram": "Thiruvananthapuram",  # 108
    "cochin": "Kochi", "kochi": "Kochi", "ernakulam": "Kochi",                       # 346
    "calicut": "Kozhikode", "kozhikode": "Kozhikode",
    "mohali": "Mohali", "zirakpur": "Mohali", "panchkula": "Chandigarh",             # 230
    "surat": "Surat", "vadodara": "Vadodara", "baroda": "Vadodara",                  # 94 / 91
    "rajkot": "Rajkot", "gandhinagar": "Gandhinagar",                                # 41
    "lucknow": "Lucknow", "kanpur": "Kanpur", "bhopal": "Bhopal", "patna": "Patna",
    "bhubaneswar": "Bhubaneswar", "guwahati": "Guwahati", "raipur": "Raipur",
    "dehradun": "Dehradun", "ludhiana": "Ludhiana", "nashik": "Nashik", "nasik": "Nashik",
    "mysuru": "Mysore", "mysore": "Mysore", "mangaluru": "Mangalore",
    "mangalore": "Mangalore", "hubballi": "Hubli", "hubli": "Hubli",
    "vijayawada": "Vijayawada", "tirupati": "Tirupati", "madurai": "Madurai",
    "salem": "Salem", "trichy": "Tiruchirappalli",
    "tiruchirappalli": "Tiruchirappalli", "udaipur": "Udaipur", "jodhpur": "Jodhpur",
    "kota": "Kota", "ranchi": "Ranchi", "jamshedpur": "Jamshedpur", "hosur": "Hosur",
}

# How many cities a multi-city posting keeps. Unstop lists up to 8; past a handful the display
# is unreadable and the tail entries are rarely the role's real base.
_MAX_CITIES = 6

# What can be LEFT OVER once a trailing "India" is stripped, when the remainder was never a
# place: "Across India" -> "across", "Pan India" -> "pan". Title-casing those produced display
# values like "Across" that mean nothing to a reader and match no user's city.
_INDIA_FILLER = {"", "in", "ind", "india", "across", "all", "all over", "pan", "anywhere",
                 "throughout", "within", "entire", "whole", "any", "various"}

# Indeed writes locations as "TN, IN" / "MH, IN" when it has no city, which title-cased into
# display values like "Tn, In" -- unreadable, and matching nobody's preference. Expanding the
# code to the state NAME is both truthful and useful: the bot's own location map already turns
# "karnataka" into bangalore, "tamil nadu" into chennai, and so on.
_IN_SUFFIX_RE = re.compile(r"[,\s]+in\s*$", re.I)      # a trailing ", IN" means India
_STATE_CODES = {
    "ap": "Andhra Pradesh", "ar": "Arunachal Pradesh", "as": "Assam", "br": "Bihar",
    "cg": "Chhattisgarh", "ct": "Chhattisgarh", "ga": "Goa", "gj": "Gujarat",
    "hr": "Haryana", "hp": "Himachal Pradesh", "jh": "Jharkhand", "ka": "Karnataka",
    "kl": "Kerala", "mp": "Madhya Pradesh", "mh": "Maharashtra", "mn": "Manipur",
    "ml": "Meghalaya", "mz": "Mizoram", "nl": "Nagaland", "od": "Odisha", "or": "Odisha",
    "pb": "Punjab", "rj": "Rajasthan", "sk": "Sikkim", "tn": "Tamil Nadu",
    "tg": "Telangana", "ts": "Telangana", "tr": "Tripura", "up": "Uttar Pradesh",
    "uk": "Uttarakhand", "ut": "Uttarakhand", "wb": "West Bengal", "dl": "Delhi",
    "ch": "Chandigarh", "py": "Puducherry", "jk": "Jammu and Kashmir", "la": "Ladakh",
}


def _legacy_normalize_location(raw) -> str:
    """Canonicalize a location string to a clean display value.
    Known cities > 'Remote' > 'Hybrid' > cleaned raw > 'India'.

    A multi-city posting keeps EVERY city it names, in the order the SOURCE named them:
    "Bangalore, Mumbai" stays "Bangalore, Mumbai". This used to collapse to one city chosen by
    `_CITY_CANON`'s dict order rather than by position in the string, so "Bangalore, Mumbai"
    became "Mumbai" and "Coimbatore, Bangalore" became "Bangalore" -- whichever variant the dict
    happened to list first won. The surviving city was therefore arbitrary with respect to the
    posting, and the discarded ones were unrecoverable: a Bangalore user scored 0.4 on a job
    posted for Bangalore. Multi-city is not an edge case here -- Internshala renders
    "Gurgaon , Delhi", Unstop returns up to 8 in `jobDetail.locations`.
    """
    s = (raw or "").strip()
    if not s:
        return "India"
    low = s.lower()
    remote = bool(_REMOTE_RE.search(low))
    hybrid = bool(_HYBRID_RE.search(low))

    # Collect every known city WITH the offset it appeared at, so the output follows the
    # source's order instead of the dict's. A canonical name is kept once, at its earliest
    # mention ("Navi Mumbai" and "Mumbai" both canonicalize to Mumbai).
    hits = []
    for variant, canon in _CITY_CANON.items():
        m = re.search(rf"\b{re.escape(variant)}\b", low)
        if m:
            hits.append((m.start(), canon))
    cities = []
    for _, canon in sorted(hits, key=lambda h: h[0]):
        if canon not in cities:
            cities.append(canon)

    if cities:
        joined = ", ".join(cities[:_MAX_CITIES])
        return f"{joined} (Hybrid)" if hybrid else joined
    if remote:
        return "Remote"
    if hybrid:
        return "Hybrid"
    # strip trailing ", India" noise; title-case the remainder. The hyphen is in the separator
    # class for "Pan-India", which otherwise kept its country and displayed as "Pan-India".
    cleaned = re.sub(r"[,\s-]+india\b", "", low).strip(" ,-")
    without_in = _IN_SUFFIX_RE.sub("", cleaned).strip(" ,-")
    had_country = without_in != cleaned or cleaned != low.strip()
    cleaned = without_in
    if cleaned in _INDIA_FILLER:
        return "India"
    # Expand a state code ONLY when the string carried an India marker ("TN, IN"). Two-letter
    # tokens are ambiguous on their own -- a bare "TN" is as likely to be Tennessee -- so the
    # country context is what makes this safe.
    if had_country and cleaned in _STATE_CODES:
        return _STATE_CODES[cleaned]
    return cleaned.title()[:60]


def normalize_location(raw) -> str:
    """Backward-compatible display derived from the v1 structured location contract."""
    from src.pipeline.location_contract import parse_location
    return parse_location(raw).display


# ---------------- experience ----------------
#
# CONTRACT: the strings emitted here are read back by the BOT, which parses them into a
# (min_years, max_years) range to score against a user's own experience band. The two services
# therefore share this vocabulary across a repo boundary with nothing but tests holding it
# together -- see tests/unit/pipeline/test_experience_contract.py here, and the mirror test in
# the bot repo. Adding a new output shape means changing both.
#
#   "Entry-level"      -> (0, 1)
#   "Senior-level"     -> (5, 100)
#   "<lo>-<hi> years"  -> (lo, hi)
#   "<n>+ years"       -> (n, 100)      n >= 1 ONLY; see _plus_band
#
CANONICAL_EXPERIENCE_RE = re.compile(r"^(Entry-level|Senior-level|\d+-\d+ years|\d+\+ years)$")

_NULLISH = ("", "null", "none", "n/a", "na", "not specified", "not disclosed", "not mentioned")
# plural-tolerant, but intern(?:ship|s)? still won't fire on "internal"/"international".
# "no experience [required]" is Internshala's fresher marker and shows up verbatim on 29 of the
# 50 cards of a typical jobs page. It was previously special-cased inside the Internshala card
# parser, which meant the identical phrasing from any OTHER source fell through to the free-text
# fallback and was stored as the raw sentence -- a string the bot reads as "any experience".
# The rule belongs here, where every source passes through it.
_ENTRY_RE = re.compile(r"\b(freshers?|entry[\s-]*level|intern(?:ship|s)?|graduates?|"
                       r"trainees?|new[\s-]?grad|campus|no\s+(?:prior\s+|work\s+)?experience)\b", re.I)
_SENIOR_RE = re.compile(r"\b(senior|lead|principal|staff|head|director)\b", re.I)
_RANGE_RE = re.compile(r"(\d+)\s*(?:-|to|–)\s*(\d+)\s*\+?\s*(?:yrs?|years?)?", re.I)
_PLUS_RE = re.compile(r"(\d+)\s*\+\s*(?:yrs?|years?)?", re.I)
_SINGLE_RE = re.compile(r"(\d+)\s*(?:yrs?|years?)", re.I)


def _plus_band(n: int) -> str:
    """Render an open-ended "n or more years" band -- except at ZERO, which is the fresher band.

    "0+ years" literally reads as "zero or more", and that is exactly how the bot's parser takes
    it: (0, 100), i.e. "any experience", which scores a perfect match for every user including an
    8-year senior. Internshala renders a fresher role's chip as "0 year(s)", so this was the
    single most common way a fresher job lost its fresher-ness on the way to the matcher.
    """
    return "Entry-level" if n <= 0 else f"{n}+ years"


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
        if hi <= 0:                      # "0-0 years" is not a range, it's a fresher role
            return "Entry-level"
        return f"{lo}-{hi} years"
    m = _PLUS_RE.search(low)
    if m:
        return _plus_band(int(m.group(1)))
    m = _SINGLE_RE.search(low)
    if m:
        return _plus_band(int(m.group(1)))

    if _SENIOR_RE.search(low):
        return "Senior-level"

    # unparseable free text -> prefer a title-based guess, else a tidy version of the raw
    return guess_experience(title) or s[:40]


# ---------------- employment type ----------------
_JOBTYPE_INTERN_RE = re.compile(r"\bintern(?:ship|s)*\b", re.I)
_JOBTYPE_APPRENTICE_RE = re.compile(r"\bapprentice(?:ship|s)*\b", re.I)
_JOBTYPE_PART_RE = re.compile(r"\bpart\s*-?\s*time\b|\bpt\b", re.I)
# `contractual` (a real production value on Indian boards) could not match \bcontract\b --
# the word boundary fails on the "ual" suffix -- and `temporary` had no rule at all. Both
# fell through to `unknown`, where the bot gate fails open. Mirrored in
# bot/common/jobtype_utils.py; the contract tests pin both halves.
_JOBTYPE_CONTRACT_RE = re.compile(
    r"\b(?:contract(?:ual|or|ors|s)?|c2c|contingent|fixed\s*term|temporary|temp)\b", re.I)
# `on- roll`, with a space after the hyphen, is a real production spelling that `on-?roll`
# could not match.
_JOBTYPE_FULL_RE = re.compile(
    r"\bfull\s*-?\s*time\b|\b(?:ft|permanent|employee|on\s*-?\s*roll|reg)\b", re.I)

# Fixed output order, so the same job always stores the same list regardless of the order the
# source spelled its values in. Read back by the BOT's job-type gate (M1); the vocabulary lives
# in this file + bot/common/jobtype_utils.py, pinned together by the job-type CONTRACT tests
# on both sides (tests/unit/pipeline/test_jobtype_contract.py and the bot's mirror).
CANONICAL_JOB_TYPE_ORDER = ("full_time", "internship", "contract", "part_time", "apprenticeship")


def _classify_jobtype_part(part: str):
    """One token of an employment-type value -> the canonical types it declares.

    A token can declare several ("Contract Full time", "Full-time or Part-time"), and a value
    can be a comma/pipe list of tokens ("fulltime, internship", "Full-Time | Remote"), so every
    matching rule fires per token rather than one winning rule. A token that matches nothing
    (a seniority label, a work mode, "volunteer", "Other") contributes no type; it is only when
    NO token maps that the whole value reads as "unknown" (see canonical_job_types).
    """
    out = []
    if _JOBTYPE_INTERN_RE.search(part):
        out.append("internship")
    if _JOBTYPE_APPRENTICE_RE.search(part):
        out.append("apprenticeship")
    if _JOBTYPE_CONTRACT_RE.search(part):
        out.append("contract")
    if _JOBTYPE_PART_RE.search(part):
        out.append("part_time")
    if _JOBTYPE_FULL_RE.search(part):
        out.append("full_time")
    return out


def canonical_job_types(raw_type, title: str = "") -> list:
    """Employment type -> canonical TYPE SET, for the bot's M1 job-type gate.

    `job_type` (the display string) keeps the raw value, which is unreadable for gating: the
    live corpus spells the same type 41 ways ("Full-time" vs "fulltime" vs "Permanent" vs
    "Full Time Salaried Employee - FT" ...) and some values are not employment types at all
    ("Mid-Senior Level" is seniority, "Hybrid" is a work mode). This function maps any spelling
    to the fixed vocabulary above so the gate can compare like with like.

    Rules (each a deliberate choice, mirrored by the bot):
      - an "intern" in the WORD-BOUNDED title always wins -> ["internship"], matching the
        display default in normalize_job_type;
      - a text value is split on commas/pipes and every token classified (multi-matches kept:
        "fulltime, internship" -> both);
      - a token that maps to nothing contributes nothing; if NOTHING maps the value is
        "unknown" -- the gate must FAIL OPEN on "unknown", never guess;
      - None / blank / a numeric enum code (Keka etc.) -> ["unknown"]. Missing evidence is
        preserved as missing; it is never rewritten into a fact the source did not provide.

    Output is sorted in CANONICAL_JOB_TYPE_ORDER and every member is from that vocabulary.
    """
    if title and _JOBTYPE_INTERN_RE.search(title):
        return ["internship"]
    s = raw_type if isinstance(raw_type, str) else ""
    s = s.strip()
    if not s or s.isdigit():
        return ["unknown"]
    found = []
    for token in re.split(r"[,|/]+", s):
        for t in _classify_jobtype_part(token.strip().lower()):
            if t not in found:
                found.append(t)
    found.sort(key=lambda t: CANONICAL_JOB_TYPE_ORDER.index(t))
    return found or ["unknown"]


def normalize_job_type(raw_type, title: str = ""):
    """Clean an employment-type value to a display-safe STRING.

    Several ATS APIs (notably Keka's `jobType`, and some other Indian HRMS boards) return
    the employment type as a NUMERIC enum code, not text. Blindly stringifying it would
    surface a meaningless "2" to users AND -- before the pipeline guarded it -- a raw int
    here failed JobSchema's strict `str` validation and aborted the whole source run. So:
      - an "intern" in the title always wins (keeps the old to_schema behaviour);
      - a real text value is kept (trimmed);
      - anything else (numeric code, None, blank) stays None.
    job_type is a cosmetic display field; inventing "Full-time" makes an unknown source value
    look authoritative to both the reader and later training data. If a
    per-board code table is ever needed (e.g. Keka 1/2/3 -> Full/Part/Intern) map it here.
    """
    if title and _JOBTYPE_INTERN_RE.search(title):
        return "Internship"
    if isinstance(raw_type, str):
        s = raw_type.strip()
        if s:
            return s[:40]
    return None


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
