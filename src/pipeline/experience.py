"""Experience extraction from job description text.

Pure functions, no network, no DB. Used by ATS/Workday source fetchers to pull
experience requirements from the JD content that their APIs already return.

Regex-based: catches "3+ years", "5-8 years of experience", "minimum 3 years",
"at least 5 years", "2 to 4 years", "7 – 10 years", etc.  No LLM needed.
"""
import re


# HTML entity map for decoding Greenhouse/Ashby/Breezy content
_HTML_ENTITIES = {"&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"',
                  "&#39;": "'", "&nbsp;": " ", "&rsquo;": "'", "&lsquo;": "'",
                  "&rdquo;": '"', "&ldquo;": '"', "&mdash;": "-", "&ndash;": "-"}


def strip_html(html):
    """Strip HTML tags and decode entities to plain text."""
    if not html:
        return ""
    s = html
    for ent, ch in _HTML_ENTITIES.items():
        s = s.replace(ent, ch)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


# Regex for extracting experience from free-text JD content.
# Matches: "3+ years", "5-8 years of experience", "minimum 3 years",
# "at least 5 years", "2 to 4 years", "7 – 10 years", etc.
# Group layout (10 groups, 5 alternatives):
#   alt 1 (g0,g1): qualified range  "at least/minimum/required X-Y years"
#   alt 2 (g2):    qualified plus    "at least/minimum/required X+ years"
#   alt 3 (g3):    qualified bare    "at least/minimum/required X years" (no +)
#   alt 4 (g4,g5): bare range        "X-Y years"
#   alt 5 (g6):    bare plus          "X+ years"
_QUAL = (r"(?:at\s+least|minimum|min\.?|requir(?:ed|es)?|prefer(?:red|ably)?|must\s+have|"
         r"with|having|over|above|experience\s+(?:of\s+)?)")
_EXP_RE = re.compile(
    # alt 1: qualified range  "at least 3-5 years"
    _QUAL + r"\s*(\d{1,2})\s*[\+\-–to]+\s*(\d{1,2})\s*(?:years?|yrs?)"
    r"|"
    # alt 2: qualified plus  "minimum 5+ years"
    + _QUAL + r"\s*(\d{1,2})\s*\+\s*(?:years?|yrs?)"
    r"|"
    # alt 3: qualified bare  "minimum 5 years" / "at least 3 years" / "min 5yrs"
    # NOTE: the unit (yrs/years) is allowed with NO space after the number, because JDs
    # routinely write "Min 5yrs" / "5years" with no gap -> without this the parser returns None.
    + _QUAL + r"\s*(\d{1,2})\s*(?:years?|yrs?)"
    r"|"
    # alt 4: bare range  "3-5 years"
    r"(\d{1,2})\s*[\-–to]+\s*(\d{1,2})\s*(?:years?|yrs?)"
    r"|"
    # alt 5: bare plus  "5+ years"
    r"(\d{1,2})\s*\+\s*(?:years?|yrs?)",
    re.I
)


def extract_experience_from_jd(jd_text):
    """Extract experience requirement from job description text.

    Returns a normalized experience string like "3-5 years", "5+ years", or None.
    Handles HTML content (Greenhouse/Ashby/Breezy return HTML).
    """
    text = strip_html(jd_text) if "<" in (jd_text or "") else (jd_text or "")
    if not text:
        return None

    # NOTE on the range guards: `lo` may be ZERO. "0-2 years" / "0-3 years" is the standard
    # way Indian JDs write a fresher/entry role, and the old `0 < lo` rejected exactly that.
    # It did not merely lose the value -- finditer keeps scanning, so an unrelated figure
    # later in the same JD won instead: "Fresher role. 0-2 years preferred. Reporting to a
    # lead with 10+ years experience." returned '10+ years', labelling a fresher role senior.
    # `hi` must still be > 0 (a "0-0 years" range is meaningless).
    for m in _EXP_RE.finditer(text):
        g = m.groups()
        if g[0] and g[1]:          # alt 1: qualified range "at least 3-5 years"
            lo, hi = int(g[0]), int(g[1])
            if lo > hi:
                lo, hi = hi, lo
            if 0 <= lo <= 30 and 0 < hi <= 40:
                return f"{lo}-{hi} years"
        elif g[2]:                  # alt 2: qualified plus "minimum 5+ years"
            n = int(g[2])
            if 0 < n <= 30:
                return f"{n}+ years"
        elif g[3]:                  # alt 3: qualified bare "minimum 5 years"
            n = int(g[3])
            if 0 < n <= 30:
                return f"{n}+ years"
        elif g[4] and g[5]:        # alt 4: bare range "3-5 years" (and "0-2 years")
            lo, hi = int(g[4]), int(g[5])
            if lo > hi:
                lo, hi = hi, lo
            if 0 <= lo <= 30 and 0 < hi <= 40:
                return f"{lo}-{hi} years"
        elif g[6]:                  # alt 5: bare plus "5+ years"
            n = int(g[6])
            if 0 < n <= 30:
                return f"{n}+ years"
    return None


# SmartRecruiters experienceLevel → normalize_experience compatible string
_SR_EXP_MAP = {
    "internship": "Entry-level",
    "entry level": "Entry-level",
    "associate": "Entry-level",
    "mid-senior level": None,   # will try to extract from JD text
    "director": "Senior-level",
    "executive": "Senior-level",
    "not applicable": None,
}


def smartrecruiters_exp(level_label, jd_text=None):
    """Map SmartRecruiters experienceLevel to a canonical string.

    For mid-senior or unmapped levels, falls back to extracting from JD text.
    """
    if level_label:
        mapped = _SR_EXP_MAP.get(level_label.lower().strip())
        if mapped:
            return mapped
    if jd_text:
        return extract_experience_from_jd(jd_text)
    return None
