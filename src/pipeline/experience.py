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


# Sentence boundaries, for scoping the company-context check below. Bullets and pipes count:
# JDs are full of "• 5+ years Java | About us: serving clients for 20 years".
_SENT_SPLIT = re.compile("[.!?;\n\r•|]")

# Phrases that mean the number belongs to the COMPANY, not to the candidate. Matched within
# the match's own sentence. Kept deliberately narrow -- each one only ever appears in an
# "about us" sentence, so a real requirement cannot trip it.
_COMPANY_CONTEXT_RE = re.compile(
    r"(of excellence|in business|market leader|leader (?:for|in)|in the industry|"
    r"combined experience|track record|legacy|established in|founded|we have been|"
    r"has been a|our (?:history|journey|presence|legacy)|years in the market|"
    r"serving (?:clients|customers|the industry)|experience serving|"
    r"trusted (?:by|for)|proudly serving|in operation|"
    # Measured on live LinkedIn JDs 2026-08-07, after the first version of this guard still let
    # three jobs through at "25+ years":
    #   "With over 25 years AS AN engineering services provider, we believe ..."   (Quest Global)
    #   "For over 25 years, WE'VE scaled with soul, building trusted partnerships"
    # The tell is what FOLLOWS the figure. "N years as a <company noun>" is the company
    # describing itself, while "N years as a Java developer" is a requirement -- so the noun has
    # to be named, not just the "as a".
    r"years?\s+as\s+(?:an?|the)\s+(?:\w+[\s-]+){0,3}"
    r"(?:provider|company|firm|organi[sz]ation|business|partner|agency|consultancy|"
    r"enterprise|brand|institution|group|integrator)|"
    # A first-person company clause hanging off the figure: "For over 25 years, we've ..."
    r"years?\s*,?\s*we\s*(?:'|’)?\s*(?:ve|re|have|are|had|believe|serve|deliver|help)\b|"
    r"we\s+believe|we\s*(?:'|’)?\s*ve\s+(?:been|scaled|grown|built|served|helped))", re.I)


def extract_experience_from_jd(jd_text):
    """Extract experience requirement from job description text.

    Returns a normalized experience string like "3-5 years", "5+ years", or None.
    Handles HTML content (Greenhouse/Ashby/Breezy return HTML) and markdown (jobspy).
    """
    text = strip_html(jd_text) if "<" in (jd_text or "") else (jd_text or "")
    text = _MD_ESCAPE_RE.sub(r"\1", text) if text else text
    if not text:
        return None

    # A COMPANY'S age is not a candidate's requirement, and reading one as the other is worse
    # than reading nothing: an unknown experience makes a job match-all, but "25+ years" makes an
    # entry-level Android role match only veterans, so the people who should see it never do.
    #
    # Found in dev Mongo 2026-08-07 on live LinkedIn rows: "Android Developer", "Business
    # Analyst" and "ISMS Executive" all banded 25+ years, and four BairesDev postings banded
    # 15+ years off "has been a market leader for 15+ years".
    #
    # The existing guard only demanded a qualifier for a BARE "N years"; the "N+ years" form
    # walked straight past it. So the check is on CONTEXT instead: if the words around the match
    # are describing the company, skip that match and keep scanning -- a real requirement later
    # in the same JD still wins.
    # Scoped to the match's own SENTENCE. A fixed character window reached across the full stop
    # and threw away a real requirement: "We are a market leader. Requirements: 4+ years of Java
    # experience." An "about us" claim and the requirement that follows it are different
    # sentences, and that is exactly what separates them.
    def _is_company_boilerplate(text, start, end):
        lo_bound = max(0, start - 250)
        last = None
        for last in _SENT_SPLIT.finditer(text, lo_bound, start):
            pass
        # finditer over a slice still reports ABSOLUTE offsets, so no rebasing is needed.
        lo = last.end() if last else lo_bound
        after = _SENT_SPLIT.search(text, end, end + 250)
        hi = after.start() if after else min(len(text), end + 250)
        return bool(_COMPANY_CONTEXT_RE.search(text[lo:hi]))

    # NOTE on the range guards: `lo` may be ZERO. "0-2 years" / "0-3 years" is the standard
    # way Indian JDs write a fresher/entry role, and the old `0 < lo` rejected exactly that.
    # It did not merely lose the value -- finditer keeps scanning, so an unrelated figure
    # later in the same JD won instead: "Fresher role. 0-2 years preferred. Reporting to a
    # lead with 10+ years experience." returned '10+ years', labelling a fresher role senior.
    # `hi` must still be > 0 (a "0-0 years" range is meaningless).
    for m in _EXP_RE.finditer(text):
        if _is_company_boilerplate(text, m.start(), m.end()):
            continue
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


# Seniority-tier vocabulary. SmartRecruiters and LinkedIn publish the SAME seven labels, so one
# map serves both -- and both need it, because none of these strings survives
# `normalize_experience` on its own: "Associate" and "Executive" match no pattern there and fall
# through to `s[:40]`, so they reach a subscriber as their own "experience band".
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
