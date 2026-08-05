"""Experience extraction from job description text.

Pure functions, no network, no DB. Used by ATS/Workday source fetchers to pull
experience requirements from the JD content that their APIs already return.

Regex-based: catches "3+ years", "5-8 years of experience", "minimum 3 years",
"at least 5 years", "2 to 4 years", "7 – 10 years", etc.  No LLM needed.
"""
import html as _htmllib
import re


# Unicode dashes/spaces decode to real characters once entities are unescaped, so fold them
# to plain ASCII -- the range regex matches on "-" and on ordinary spaces.
_PUNCT_FOLD = {ord(c): "-" for c in "‐‑‒–—―−"}
_PUNCT_FOLD.update({ord(c): " " for c in "   "})


def strip_html(html):
    """Strip HTML tags and decode entities to plain text.

    Uses the stdlib decoder rather than a hand-written entity map. The old map held 12
    NAMED entities and no numeric ones, so the common numeric spellings of the very
    characters this module's regexes depend on survived undecoded and killed the match:
    "3 &#8211; 5 years" (en-dash, decimal), "&#x2013;" (hex), "&#45;" (hyphen) and
    "&#43;" (plus) all yielded None where the named "&ndash;" form parsed fine.
    html.unescape covers every named, decimal and hex entity, so the map cannot fall behind
    whatever an ATS emits. En/em dashes are then folded to "-" because the range regex
    matches on "-" and the literal dash characters.
    """
    if not html:
        return ""
    s = _htmllib.unescape(html)
    s = s.translate(_PUNCT_FOLD)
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
    r"(\d{1,2})\s*\+\s*(?:years?|yrs?)"
    r"|"
    # alt 6: the qualifier comes AFTER the number. Indeed renders its own structured block as
    #   "Experience:  * WordPress: 3 years (Required)"
    # and every alternative above expects the qualifier first, so the whole block was invisible.
    # Requiring the bracketed word keeps this tight -- a bare "3 years" still matches nothing,
    # which is what stops company boilerplate ("serving clients for 20 years") being read as a
    # requirement.
    r"(\d{1,2})\s*(?:years?|yrs?)\s*\((?:required|preferred|mandatory)\)",
    re.I
)


# Markdown escapes a hyphen as "\-", and the escape lands right between the two numbers of a
# range, so "3\-5 years" matches nothing. python-jobspy converts every Indeed description to
# markdown, which made this the single largest cause of missing experience: measured 2026-08-05,
# 450 of the 1,136 Indeed jobs with no experience DID state it in an escaped form. Backslashes
# before punctuation carry no meaning in plain text, so dropping them is always safe.
_MD_ESCAPE_RE = re.compile(r"\\([^A-Za-z0-9\s])")


def extract_experience_from_jd(jd_text):
    """Extract experience requirement from job description text.

    Returns a normalized experience string like "3-5 years", "5+ years", or None.
    Handles HTML content (Greenhouse/Ashby/Breezy return HTML) and markdown (jobspy).
    """
    text = strip_html(jd_text) if "<" in (jd_text or "") else (jd_text or "")
    text = _MD_ESCAPE_RE.sub(r"\1", text) if text else text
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
        elif g[7]:                  # alt 6: trailing qualifier "3 years (Required)"
            n = int(g[7])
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
