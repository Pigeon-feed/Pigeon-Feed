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
# ---------------------------------------------------------------------------
# The SHAPES an experience requirement is written in.
# ---------------------------------------------------------------------------
# Rewritten 2026-08-27 from a survey of 1,329 full job descriptions. One regex per shape rather
# than one giant alternation, because the alternation addressed its groups by INDEX and every
# addition renumbered them -- and because the survey found nine distinct shapes that had no
# alternative at all.
#
# The load-bearing rule, unchanged: **a bare "N years" never matches.** Every shape below needs
# a qualifier, a plus, a range, an explicit label or a trailing "and above". That is what stops
# "serving clients for 20 years" being read as a requirement, and it is why none of the
# additions here widens the boilerplate surface.

# A figure. Decimals because Naukri and the Indian boards write "2-2.9 yrs" and "4.5-6.5 yrs";
# words because JDs write "two years", "Four plus years", "six months".
_WORD_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
             "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15,
             "eighteen": 18, "twenty": 20}
_NUM = (r"(?:\d{1,2}(?:\.\d)?|" + "|".join(_WORD_NUM) + r")")
# The unit, captured so months can be converted. "Yr"/"Yrs"/"Mos" all appear; the hyphen is for
# the adjective form "10-year experience" / "6-month internship".
_UNIT = r"(?P<u>years?|yrs?|months?|mos?)\b"
_GAP = r"\s*[-–\s]*"                       # between the figure and its unit
_SEP = r"\s*(?:[-–—/]|to|and)\s*"          # inside a range

# Words that mark the figure as a REQUIREMENT rather than a duration or a company's age.
# `atleast` and `minimum of` were both missing and both are everywhere on Indian postings.
_QUAL = (r"(?:at[\s-]*least|atleast|minimum(?:\s+of)?|min\.?(?:\s+of)?|"
         r"requir(?:ed|es|ement)?(?:\s+of)?|prefer(?:red|ably)?|must\s+have|"
         r"should\s+have|more\s+than|not\s+less\s+than|"
         r"with|having|over|above|"
         # The LABEL form: "Experience: 5 Years", "Exp - 3 yrs", "YoE : 4". Punctuation had to
         # be allowed -- `experience\s+(?:of\s+)?` could not cross a colon, so every
         # "Experience: 5 Years" in the corpus was invisible.
         r"experience\s*[:\-–—]?\s*(?:of\s+)?|exp\.?\s*[:\-–—]\s*|yoe\s*[:\-–—]?\s*)")

# A trailing qualifier instead of a leading one.
_QUAL_AFTER = r"(?:\((?:required|preferred|mandatory)\)|and\s+above|or\s+more|and\s+more|\bplus\b)"

# (name, pattern, self_qualified). Order does not matter -- every shape is tried and the results
# are merged by position, so the longest match at a given place wins.
#
# `self_qualified` is the load-bearing flag. A shape that CONTAINS its own qualifier ("minimum
# 5 years", "5 years of experience", "3 years (Required)") is evidence on its own. A BARE shape
# ("3-5 years", "5+ years") is not: measured 2026-08-27, bare shapes matched "a 3-6 month
# go-live period", "decisions that hold up within 12 to 18 months" and "design for where our
# scale is headed in the next 1-2 years". So a bare shape additionally needs its SENTENCE to
# carry a requirement cue. This is the same rule that has always kept a bare "N years" out; it
# simply now covers ranges and plus-forms too, which matters much more once months are read.
_SHAPES = [
    # "at least 3-5 years", "Experience: 2 to 4 yrs", "minimum of 6-8 months"
    ("qual_range", True, _QUAL + r"\s*(?P<lo>" + _NUM + r")" + _SEP + r"(?P<hi>" + _NUM + r")"
                   r"\s*\+?" + _GAP + _UNIT),
    # "minimum 5+ years", "atleast 3+ yrs"
    ("qual_plus", True, _QUAL + r"\s*(?P<n>" + _NUM + r")\s*(?:\+|plus)" + _GAP + _UNIT),
    # "minimum 5 years", "Experience: 5 Years", "Min 5yrs", "more than 3 years", "two years'
    # experience". The unit may sit right against the number -- JDs write "5years" and "0Yr".
    ("qual_bare", True, _QUAL + r"\s*(?P<n>" + _NUM + r")" + _GAP + _UNIT),
    # "3-5 years", "6-10+ years", "2-2.9 yrs", "3 – 4 months". The trailing plus matters:
    # without it "6-10+ years" fell to the plus shape and read as "10+ years", four years high.
    ("range", False, r"(?P<lo>" + _NUM + r")" + _SEP + r"(?P<hi>" + _NUM + r")\s*\+?" + _GAP + _UNIT),
    # "5+ years", "6+ months", "Four plus years"
    ("plus", False, r"(?P<n>" + _NUM + r")\s*(?:\+|plus)" + _GAP + _UNIT),
    # "3 years (Required)" -- Indeed's own structured block -- and "5 years and above".
    ("qual_after", True, r"(?P<n>" + _NUM + r")" + _GAP + _UNIT + r"\s*" + _QUAL_AFTER),
    # "Years of experience: 5" -- the figure follows the label.
    ("label_after", True, r"(?P<u>years?|yrs?)\s+of\s+experience\s*[:\-–—]\s*(?P<n>\d{1,2}(?:\.\d)?)"),
    # "4.5 years of experience", "two years of experience in QA", "10-year experience".
    # The phrase "N <unit> [of] experience" IS the qualifier -- it is the commonest way English
    # states a requirement and it had no shape of its own, so "two years of experience in QA"
    # and "4.5 years of experience required" both read as nothing. Safe because the sentence
    # still has to survive the company-boilerplate guard, which now knows the shapes that carry
    # a company's age ("25 years of experience creating and growing SaaS businesses").
    ("unit_of_exp", True, r"(?P<n>" + _NUM + r")" + _GAP + _UNIT +
                    r"\s*['’]?s?\s+(?:of\s+)?(?:relevant\s+|hands[\s-]on\s+|professional\s+|"
                    r"total\s+|overall\s+|proven\s+|prior\s+|work\s+|industry\s+|IT\s+)?"
                    r"experience"),
    # "0Yrs - 1Yrs", "3 yrs to 5 yrs" -- the unit is repeated on both ends of the range.
    ("range_2unit", False, r"(?P<lo>" + _NUM + r")" + _GAP + r"(?:years?|yrs?|months?|mos?)" +
                    _SEP + r"(?P<hi>" + _NUM + r")\s*\+?" + _GAP + _UNIT),
]
_SHAPE_RES = [(name, sq, re.compile(p, re.I)) for name, sq, p in _SHAPES]

# Kept for anything that still imports it (and for the tests that pin the bare-"N years" rule).
_EXP_RE = _SHAPE_RES[3][2]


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


# ---------------------------------------------------------------------------
# Telling a REQUIREMENT from the company's own age. (2026-08-27 audit)
# ---------------------------------------------------------------------------
# `_COMPANY_CONTEXT_RE` above was written from the phrasings visible in one LinkedIn sample and
# it wants the word "we" next to the figure. Re-measured against 1,356 job descriptions
# re-fetched from the live boards, the sentences that actually leak are these:
#
#   "For over 25 years, more than 100,000 organizations ... have relied on Commvault"
#   "For 30+ years, our clients have trusted our autonomous teams to build solutions"
#   "backed by over 30 years of leadership and credibility"
#   "With over 25 years of experience creating and growing SaaS businesses"
#
# and they produced 46 live jobs stored at 25+ years, including "Intern Engineer Software
# Testing" at 25+ and "Trainee Content Engineer" at 30+.
#
# The reliable tell is the SUBJECT of the sentence, not the verb. A bare noun list is far too
# loose -- "customer support experience", "technical leadership role" and "industry best
# practices" are all requirement language, and a guard reading `customers?|leadership|industry`
# threw away real requirements. A possessive, a first-person verb, or a headcount is what marks
# the company as the subject.
_COMPANY_SUBJ_RE = re.compile(
    r"\bour\s+(clients?|customers?|teams?|company|organi[sz]ations?|partners?|people|"
    r"journey|history|legacy|presence|founders?|mission)\b|"
    # Deliberately NO bare "we ...". Most hiring sentences are first person -- "We are looking
    # for someone with 5+ years of Python" -- so `we` on its own marks nothing. The narrow,
    # correct form (a first-person clause hanging directly off the FIGURE, "For over 25 years,
    # we've scaled with soul") is already in _COMPANY_CONTEXT_RE above.
    r"\bthe company\b|\bthis company\b|"
    r"\b(?:more than|over|nearly)\s+[\d,]{3,}\b|"
    r"\b(heritage|credibility|ecosystem|headquarter\w*|fortune \d+|trusted by|relied on|"
    r"proudly serving|market leader)\b|"
    r"\b(creating|growing|building|serving|delivering|powering|helping)\s+(?:\w+\s+){0,3}"
    r"(businesses|companies|organi[sz]ations|clients|customers|brands)\b", re.I)
_COMPANY_FRAME_RE = re.compile(
    r"\b(for|with|over|spanning|across|backed by|powered by|celebrating|since)\s+"
    r"(?:more than\s+|over\s+|nearly\s+)?\d{1,2}\+?\s*(?:years?|yrs?)", re.I)

# "N years of experience" sitting right on the figure is requirement language, and it out-ranks
# the company frame. Without this, "What We're Looking For 4+ years of experience in Technical
# Support" reads as boilerplate: "For 4+ years" matches the frame and "We're" the subject.
# Up to four free words between the unit and "experience". A fixed adjective list was tried
# first and it was far too narrow: real postings write "6+ years of PRODUCT MANAGEMENT
# experience", "12+ years of OVERALL ENGINEERING experience", "8-10+ years of HANDS-ON
# experience in AI/ML". Each of those failed the list, the rescue did not fire, and a stray
# "in business" elsewhere in the same sentence then condemned a genuine requirement.
_REQ_ADJACENT_RE = re.compile(
    r"\d{1,2}(?:\.\d)?\s*\+?\s*(?:[-–to]+\s*\d{1,2}(?:\.\d)?)?\s*\+?\s*(?:years?|yrs?|months?)"
    # `experience` only. `expertise` was tried and had to come out: "Established in 2001, we
    # bring 20+ years of EXPERTISE" is the company talking about itself, and the rescue firing
    # there out-ranks the `established in` clause that correctly condemns it.
    r"\s*['’]?s?\s+(?:of\s+)?(?:[\w/&+-]+\s+){0,4}(?:experience|exp\b)", re.I)
# ...unless the experience being described is the COMPANY'S.
_COMPANY_ACTIVITY_RE = re.compile(
    r"(creating|growing|building|serving|delivering|powering|helping)\s+(?:\w+\s+){0,3}"
    r"(businesses|companies|organi[sz]ations|clients|customers|brands)|"
    # NOT `in business`. It reads as company-speak but appears in ordinary requirement prose:
    # "You are obsessed with users but grounded IN BUSINESS and data. You have 6+ years of
    # experience in product management." Blocking the rescue there condemned a real 6+ years.
    # The founder's _COMPANY_CONTEXT_RE still carries it, so "we have been in business for 20
    # years" -- which has no "N years of experience" for the rescue to fire on -- is unaffected.
    r"(of excellence|market leader)", re.I)

# A sentence that is talking about the CANDIDATE rather than about anything else in the page.
_REQ_CUE_RE = re.compile(
    # NOTE the plurals. The whole expression is one `\b(...)\b`, so the trailing boundary
    # applies to every alternative -- `qualification` could not match "Qualifications:", which
    # is how the line is actually written, and `requirement` could not match "Requirements:".
    # Same trap the `engineer(ing)?` block in categorize.py was written for.
    r"\b(experience|exp\.?|required|require|requirements?|minimum|min\.?|at least|must have|"
    r"should have|looking for|qualifications?|candidates?|you have|hands[- ]on|proficien\w*|"
    r"expertise|background in|skills?|responsibilit\w*|"
    # `prefer` matters: "0-2 years preferred" is the standard Indian fresher line, and without
    # it the cue filter kept only the OTHER sentence in "Fresher role. 0-2 years preferred.
    # Reporting to a lead with 10+ years experience." -- labelling a fresher role senior.
    r"prefer(?:red|ably)?|desirable|ideally|nice to have|fresher)\b", re.I)

# Above this, a figure is the company's age rather than a requirement. India postings do not
# ask for 20+ years; 161 live rows carried a minimum that high and the ones that were checked
# were all boilerplate. Applied only when a lower plausible figure exists in the same document
# -- when the high figure is all there is, it is still returned, because a genuine "20+ years"
# posting does exist and dropping it would be its own error.
_PLAUSIBLE_MAX = 20


def _sentence_around(text, start, end):
    """The match's own sentence. Bullets and pipes count as boundaries -- JDs are full of
    '• 5+ years Java | About us: serving clients for 20 years'."""
    lo_bound = max(0, start - 250)
    last = None
    for last in _SENT_SPLIT.finditer(text, lo_bound, start):
        pass
    # finditer over a slice still reports ABSOLUTE offsets, so no rebasing is needed.
    lo = last.end() if last else lo_bound
    after = _SENT_SPLIT.search(text, end, end + 250)
    hi = after.start() if after else min(len(text), end + 250)
    return text[lo:hi]


def _is_company_boilerplate(sent):
    # "N years of experience" on the figure is requirement language and out-ranks the company
    # frame -- unless the sentence names the company as its SUBJECT, which is what separates
    # "12+ years of combined experience as a software developer" (the candidate's) from "our
    # team has 50 years of combined experience" (the company's).
    if (_REQ_ADJACENT_RE.search(sent)
            and not _COMPANY_ACTIVITY_RE.search(sent)
            and not _COMPANY_SUBJ_RE.search(sent)):
        return False
    if _COMPANY_CONTEXT_RE.search(sent):
        return True
    return bool(_COMPANY_FRAME_RE.search(sent) and _COMPANY_SUBJ_RE.search(sent))


import math


def _figure(tok):
    """One captured figure -> a float, whether it is '5', '4.5' or 'four'."""
    t = (tok or "").strip().lower()
    if t in _WORD_NUM:
        return float(_WORD_NUM[t])
    try:
        return float(t)
    except ValueError:
        return None


def _to_years(value, unit):
    """Convert a figure to YEARS. Months are a real requirement unit on this corpus -- 75
    occurrences across 1,329 descriptions, and they are the natural unit for the internships
    and fresher roles this feed exists to carry ("6+ months of experience")."""
    if unit and unit.lower().startswith(("month", "mo")):
        return value / 12.0
    return value


# A figure can be a span of TIME rather than a length of experience: a project length, a notice
# period, a roadmap horizon. Measured 2026-08-27 on 1,329 descriptions, these are the sentences
# that a bare shape wrongly matched once months were read:
#
#   "With a 3-6 month go-live period, HighRadius drives value creation at 1300+ enterprises"
#   "Architectural decisions hold up without fundamental rework within 12 to 18 months"
#   "Design for where our scale is headed in the next 1-2 years and work backwards"
#
# So a BARE shape (no qualifier of its own) is discarded when it reads as a duration and its
# sentence carries no requirement cue. Months are always treated this way -- a duration in
# months is far more often a project or an internship length than a requirement -- while a bare
# YEAR range only needs the cue when a duration word is standing next to it. That keeps the
# long-standing behaviour for "3 - 5 years" on its own line, which is how half the boards write
# the requirement.
# Each word has to sit next to a TIME expression. A bare `next` matched "next-generation
# defence product" and condemned "Product Manager (4-8 years)"; a bare `last`/`past` would do
# the same to "last mile" and "past performance".
_DURATION_CTX_RE = re.compile(
    r"\bwithin\s+(?:the\s+)?(?:next\s+)?\d|"
    r"\b(?:next|last|past|coming|previous|first|initial)\s+(?:\d|few\s|couple\s)|"
    r"\b(?:over|during|across|for)\s+the\s+(?:next|last|past|coming)\b|"
    r"\b(?:go[\s-]?live|notice)\s+period\b|\bnotice\s+period\b|"
    r"\b(?:project|contract|engagement|internship|training|probation|programme|program)\s+"
    r"(?:duration|period|length|term)\b|"
    r"\b(?:duration|tenure|timeline|roadmap|horizon|turnaround)\s*[:\-–]|"
    r"\bfor\s+a\s+(?:term|period|duration)\b|\bago\b", re.I)


def _reads_as_a_duration(m, sent):
    unit = (m.groupdict().get("u") or "").lower()
    if unit.startswith(("month", "mo")):
        return True
    return bool(_DURATION_CTX_RE.search(sent))


# "15 years of education" counts SCHOOL years (10+2+3), not work. It is a standard line in
# Indian BPO postings. Measured 2026-10-03 on 30 live postings of one Oracle board: 2 state it,
# and both were read as "15+ years" -- one of them an Assistant Manager role whose real
# requirement, two sentences later, is 6 years. The tell is the word right after the unit, so
# "5+ years of experience in education technology" is unaffected.
_EDUCATION_AFTER_RE = re.compile(
    r"\s*(?:of\s+)?(?:(?:formal|full[\s-]?time|regular)\s+)?(?:education|schooling)\b"
    r"(?!\s+experience)", re.I)


def _match_value(m):
    """(min_years, rendered) for one shape match, or None if it is out of bounds.

    `lo` may be ZERO -- "0-2 years" is the standard way an Indian JD writes a fresher role, and
    an earlier `0 < lo` rejected exactly that. `hi` must still be > 0.

    Sub-year values round OUTWARD, not to zero: "6 months of experience" is a real requirement
    and rendering it "0+ years" would make the job match-all. It becomes Entry-level, which is
    what the band means and what `normalize_experience` would produce for it anyway.
    """
    g = m.groupdict()
    unit = g.get("u")
    if g.get("lo") is not None and g.get("hi") is not None:
        lo, hi = _figure(g["lo"]), _figure(g["hi"])
        if lo is None or hi is None:
            return None
        lo, hi = _to_years(lo, unit), _to_years(hi, unit)
        if lo > hi:
            lo, hi = hi, lo
        lo_i, hi_i = int(math.floor(lo)), int(math.ceil(hi))
        if hi_i <= 0:
            return None
        if not (0 <= lo_i <= 30 and 0 < hi_i <= 40):
            return None
        if lo_i == hi_i:                     # "4.5-4.9 yrs" collapsed to a point
            return lo_i, (f"{lo_i}+ years" if lo_i else "Entry-level")
        return lo_i, f"{lo_i}-{hi_i} years"
    n = _figure(g.get("n"))
    if n is None:
        return None
    n = _to_years(n, unit)
    if n <= 0 or n > 30:
        return None
    if n < 1:                                # under a year: 6 months, 3 months
        return 0, "Entry-level"
    return int(math.floor(n)), f"{int(math.floor(n))}+ years"


def extract_experience_from_jd(jd_text):
    """Extract the experience requirement from job description text.

    Returns a normalized experience string like "3-5 years", "5+ years", or None.
    Handles HTML content (Greenhouse/Ashby/Breezy return HTML) and markdown (jobspy).

    It RANKS the candidates rather than taking the first that parses. Measured 2026-08-27 on
    1,356 re-fetched descriptions: 203 of them state two or more different year figures, and
    taking the first put the value above the document's lowest requirement 178 times -- because
    the company's own age is usually written before the requirements are.
    """
    # Trigger on "&" as well as "<". Measured 2026-08-27: 824 of 1,329 real descriptions are
    # HTML-ESCAPED and carry no raw "<" at all -- Greenhouse stores "&lt;p&gt;" -- so strip_html
    # was skipped on 62% of the corpus. The entities this module's docstring says it decodes
    # ("3 &#8211; 5 years", "&#43;") were therefore never decoded on the documents that actually
    # carry them, and a label stayed separated from its figure by "&lt;/strong&gt;".
    src = jd_text or ""
    text = strip_html(src) if ("<" in src or "&" in src) else src
    text = _MD_ESCAPE_RE.sub(r"\1", text) if text else text
    if not text:
        return None

    # A COMPANY'S age is not a candidate's requirement, and reading one as the other is worse
    # than reading nothing: an unknown experience makes a job match-all, but "25+ years" makes an
    # entry-level Android role match only veterans, so the people who should see it never do.
    #
    # Every match is collected with the sentence it sits in, then ranked. Collecting rather than
    # returning on the first hit is what lets the boilerplate ceiling work: the company's age is
    # usually written BEFORE the requirements are, so "first match wins" systematically prefers
    # it.
    # Every shape is tried, then the matches are merged by position: where two shapes cover the
    # same place the LONGER one wins, because it read more of the statement ("at least 3-5
    # years" over the "3-5 years" inside it, "6-10+ years" over the "10+ years" inside it).
    raw = []
    for _name, self_qualified, rx in _SHAPE_RES:
        for m in rx.finditer(text):
            raw.append((m, self_qualified))
    raw.sort(key=lambda x: (x[0].start(), -(x[0].end() - x[0].start())))
    picked, last_end = [], -1
    for m, sq in raw:
        if m.start() < last_end:
            continue
        picked.append((m, sq))
        last_end = m.end()

    cands = []
    for m, self_qualified in picked:
        v = _match_value(m)
        if not v:
            continue
        if _EDUCATION_AFTER_RE.match(text, m.end()):
            continue
        sent = _sentence_around(text, m.start(), m.end())
        if _is_company_boilerplate(sent):
            continue
        cue = bool(_REQ_CUE_RE.search(sent))
        if not self_qualified and not cue and _reads_as_a_duration(m, sent):
            continue
        cands.append((v[0], v[1], cue))
    if not cands:
        return None

    # 1) a sentence that talks about the candidate out-ranks one that does not
    pool = [c for c in cands if c[2]] or cands
    # 2) an implausible figure is the company's age, IF something plausible is left
    pool = [c for c in pool if c[0] <= _PLAUSIBLE_MAX] or pool
    # 3) among equals, the first in document order -- that is the primary requirement
    return pool[0][1]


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
    """Map a board's coarse seniority label to a canonical string -- AFTER trying the JD.

    **The JD is read first, and this is the whole point of the function.** It used to be the
    other way round: the label won and the description was only consulted when the label mapped
    to nothing. SmartRecruiters posts a great many senior roles under the label "Associate",
    which maps to "Entry-level", which the bot parses as 0-1 years. Measured 2026-08-27 against
    the live boards, 24 of 161 re-checked SmartRecruiters jobs were stored Entry-level while
    their own description asked for 4 to 12 years:

        "Staff Data Engineer"                      JD: "minimum of 6+ years"     stored Entry-level
        "Deputy IT Product Owner - SAP P2S"        JD: "Min 10 years"            stored Entry-level
        "SAP S/4 HANA - M2S Functional Consultant" JD: "7 to 12 Yrs"             stored Entry-level
        "Sr. Software Quality Automation Engineer" JD: "7+ years"                stored Entry-level

    Every one of those was offered to freshers as a perfect experience match. A label is one of
    seven buckets chosen by whoever posted the job; the description is the requirement itself,
    so the description wins whenever it states a number.
    """
    if jd_text:
        from_jd = extract_experience_from_jd(jd_text)
        if from_jd:
            return from_jd
    if level_label:
        return _SR_EXP_MAP.get(level_label.lower().strip())
    return None
