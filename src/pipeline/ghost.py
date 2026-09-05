"""
Scam + dedup helpers — shared by the ingest pipeline.

  1. hard_reject()  — outright scams (fee/deposit/WhatsApp-only/MLM...). The ONLY hard drop.
  2. dedup_key()    — company + normalized title, so the same posting cross-posted across
                      boards collapses. Different titles are different jobs.

Ghost heuristics (age/evergreen/category/staffing/role-mismatch) were removed as unreliable
(see .plan/specs/2026-07-13-quality-filtering-framework.md §9.5): repost/age-laundering is now
the gap-aware seen_jobs ledger (db.dedup_and_ledger), source-trust is quality_tier, and the
per-user quality bar is the bot's source_bar. Pure functions; no network here.
"""
import re
import hashlib
from datetime import datetime, timezone, timedelta

from src.pipeline import precision


# Boards FLOOR a relative hour: "4 hours ago" is shown from 4h00m right up to 4h59m. Measured
# on LinkedIn over 5 days of production, 2,458 rows scraped while still under an hour old: the
# displayed minute value runs the full 0-59 range (384 rows in 0-9, 236 in 40-49, and plenty in
# 50-59) before the card flips to "1 hour ago". A board that ROUNDED would never show a value
# above 29.
#
# Landing on the bare hour therefore claimed every such job was up to 59 minutes NEWER than it
# was, always in the same direction. Half an hour is the middle of the interval the board
# actually named: it removes the bias and halves the worst case to +/-30 min.
#
# Only the HOUR unit. "3 days ago" is NOT shifted: a half-day offset can move the value onto the
# previous CALENDAR DAY, and a day-precision row is rendered as a date -- so the shift that helps
# here would print the wrong day there.
_HOUR_MIDPOINT = timedelta(minutes=30)


def parse_relative_date(text, now=None):
    """Parse platform 'posted X ago' / 'Posted 3 Days Ago' strings into a real UTC
    datetime, so the freshness gate works for sources that don't give ISO dates.
    Returns None if unparseable (caller decides). NEVER returns now() as a guess.

    Use `parse_relative_date_precise` when you also need to know how much of the answer is
    real: "3 days ago" is answered with TODAY's time of day, so it looks exact and is not.
    """
    return parse_relative_date_precise(text, now)[0]


def parse_relative_date_precise(text, now=None):
    """As `parse_relative_date` -> (datetime_or_None, precision_or_None).

    The precision is the point. This function answers "3 days ago" with `now - 3 days`, which
    carries the CURRENT time of day -- a date wearing a timestamp -- and LinkedIn, Workday and
    Internshala all reach it. Returning the matched unit's resolution alongside the value is
    what stops that being rendered to a user as a wall clock. See src/pipeline/precision.py.

    "today" is the sharpest case: it used to answer `now`, which reads as "posted this second".
    It means the DAY, and is tagged as such.

    TOTAL BY CONTRACT: this must never raise. Callers (adapters/workday.py,
    adapters/naukri.py, sources/niche.py) invoke it inside per-job loops that are NOT
    individually guarded, and in Workday's case inside a ThreadPoolExecutor whose
    `list(ex.map(...))` re-raises -- so one throw there discards EVERY board's jobs AND
    skips record_board_results(), losing the whole run's polling state. An absurd count
    ("Posted 999999999 Days Ago") used to raise OverflowError out of timedelta; it is now
    treated as unparseable (None), which is what the caller already handles."""
    now = now or datetime.now(timezone.utc)
    t = str(text or "").strip().lower()
    if not t:
        return None, None
    if "just now" in t or "few seconds" in t or "few minutes" in t:
        return now, precision.EXACT
    # "45 minutes ago" used to collapse to exactly now, discarding up to 59 minutes. Read the
    # number when there is one; a bare "minutes ago" still means "essentially just now".
    m = re.search(r"(\d+)\s*(?:minutes?|mins?)\b", t)
    if m:
        try:
            return now - timedelta(minutes=int(m.group(1))), precision.EXACT
        except (OverflowError, ValueError):
            return None, None
    if re.search(r"\bminute", t):
        return now, precision.EXACT
    if "today" in t or "just posted" in t:
        return now, precision.DAY
    if "yesterday" in t:
        return now - timedelta(days=1), precision.DAY
    # Singular "an hour ago" is ONE hour -- it used to fall into the "few hours" bucket and
    # get aged by 3h. Checked before the "few" branch; "a few hours" can't match "a hour".
    if re.search(r"\ban?\s+hour\b", t):
        return now - timedelta(hours=1) - _HOUR_MIDPOINT, precision.HOUR
    if re.search(r"\bfew\s+hours?\b", t) or (re.search(r"\bhours?\s+ago\b", t) and not re.search(r"\d", t)):
        return now - timedelta(hours=3), precision.HOUR   # "a few hours ago" -> recent
    m = re.search(r"(\d+)\s*\+?\s*(hour|day|week|month|year)", t)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        try:
            if unit == "hour":
                return now - timedelta(hours=n) - _HOUR_MIDPOINT, precision.HOUR
            return now - timedelta(days=n * {"day": 1, "week": 7, "month": 30, "year": 365}[unit]), precision.DAY
        except (OverflowError, ValueError, KeyError):
            return None, None   # nonsense magnitude -> unknown date, same as an unparseable string
    return None, None

# ---------------- 1. hard-reject rail (scam by definition) ----------------
_HARD_REJECT_RE = re.compile(
    r"(registration\s*fee|security\s*deposit|refundable\s*(?:rs|inr|₹|amount|deposit)|"
    r"training\s*(?:fee|charge|amount)|uniform\s*(?:fee|charge)|medical\s*(?:test\s*)?(?:fee|charge)|"
    r"salary\s*(?:will\s*be\s*)?transfer|onboarding\s*(?:fee|charge|amount)|"
    r"pay\s*(?:rs\.?|inr|₹)\s*\d|"
    r"whatsapp\s*(?:only|now|us|your\s*resume)|selected\s*without\s*interview|no\s*interview\s*required|"
    r"pay\s*(?:for\s*)?(?:mentorship|training|certification|placement)|"
    r"earn\s*(?:rs\.?|₹|money|upto)\s*\d|"
    r"\bmlm\b|multi[\s-]*level\s*marketing|sell\s*to\s*(?:your\s*)?(?:friends|family)|"
    r"work\s*from\s*home\s*typing|part[\s-]*time\s*(?:typing|data\s*entry)\s*job)",
    re.I)

def hard_reject(text):
    return bool(_HARD_REJECT_RE.search(text or ""))


# ---------------- 2. fuzzy dedup ----------------
_REQID_RE  = re.compile(r"[\(\[]?\b(?:req|requisition|job|id|ref|jr|r|posting)[\s#:_\-]*\d{2,}[\)\]]?", re.I)
# Applied to the TITLE only, so it must not contain tokens that are ordinary English words.
# The two-letter state codes it used to carry -- in|ka|mh|ts|ap|tn|dl|hr|up|wb -- were written
# for LOCATION matching and never reach a location here, but they did strip real words out of
# titles and FALSE-MERGE distinct roles:
#   "Manager, Supply Chain UP"  ==  "Manager, Supply Chain"
#   "Scale Up Engineer"         ==  "Scale Engineer"
#   "Engineer In Test"          ==  "Engineer Test"
# A false merge means the second posting is dropped as a repost, i.e. silent recall loss.
#
# What it DOES strip is a city appended to the title, because that is how several boards render
# one multi-city posting: "Central Category Manager - Pune" and "Central Category Manager" are
# the same job, and "Software Engineer, iOS Core Product - Pune, India" is the same job as the
# Ahmedabad and Mumbai copies of itself. Measured: 9 of the 109 merges on the live corpus.
_CITY_RE   = re.compile(
    r"\b(bangalore|bengaluru|hyderabad|pune|mumbai|navi\s*mumbai|new\s*delhi|delhi|gurgaon|gurugram|"
    r"noida|chennai|kolkata|ahmedabad|jaipur|indore|kochi|coimbatore|remote|onsite|on[\s-]*site|"
    r"hybrid|india)\b", re.I)

# `_SENIOR_RE` and `_YEARS_RE` were DELETED on 2026-08-14, not left unused.
#
# They stripped seniority and year ranges out of the title before hashing, which merged "Senior
# Java Developer" with "Junior Java Developer" and dropped the junior posting as a repost. The
# rule now is simply that different titles are different jobs, so there is nothing to strip --
# and leaving the compiled patterns sitting here would invite exactly that mistake again.


def dedup_key(title, company, location="", experience=None):
    """The SAME job posted on more than one board -> one key. Company + title, and nothing else.

    WHAT THIS ANSWERS, AND WHAT IT DOES NOT
    ---------------------------------------
    Exactly one question: "have we already seen this posting somewhere else?" It is not a
    relevance judgement. Anything in the key that is not needed to answer that question is a
    way for the same job to get two keys, or for two different jobs to share one.

    WHY ONLY TITLE + COMPANY
    ------------------------
    They are the only two fields every board reliably carries. Including a field that one board
    omits SPLITS the same job into two keys, which is the exact failure this exists to prevent:

      * `location` was in the key until 2026-08-14. Measured over the 6,833 live production
        jobs, removing it collapses 80 further duplicate groups -- including a job whose own
        title says "Remote" listed separately under Hyderabad, Chandigarh and Bangalore, and the
        same requisition carried by Indeed at state level ("Maharashtra") and by Naukri at city
        level ("Mumbai"). Those were reaching users two and three times.
      * `experience` is present on Greenhouse and absent on LinkedIn for the same requisition,
        so keying on it guarantees a duplicate whenever a job appears on both.

    WHY SENIORITY IS NO LONGER TOUCHED
    ----------------------------------
    The title used to have `senior|junior|lead|staff|II|III|L2...` stripped out before hashing,
    which merged "Senior Java Developer" with "Junior Java Developer" -- different jobs for
    different people -- and the junior posting was dropped as a repost and never delivered.

    Keeping the words IS the fix. Different titles are different keys, with no special handling,
    no canonical map and no ranking of one form over another. "Senior Lead" and "Lead Senior"
    are two keys and the user receives both; only an EXACT title repeat at the same company is
    a duplicate.

    WHAT IS STILL NORMALIZED
    ------------------------
    Formatting noise and provable board artifacts only -- never meaning:

      * case, punctuation and whitespace, so "Module Lead (Java)" == "Module Lead - Java";
      * requisition ids, which are per-board by definition ("Backend Engineer REQ-1234");
      * a CITY appended to the title, which is how several boards render a multi-city posting
        ("Central Category Manager - Pune", "Software Engineer, iOS Core Product - Pune, India").

    Verified against all 6,833 production jobs: 11 keys cover more than one raw title, and NONE
    of them differ in seniority. Every one is a city suffix or punctuation.

    THE TIME COMPONENT is in `db.dedup_and_ledger`, not here: a key seen again within
    `LEDGER_GAP_DAYS` (21) is a repost and dropped; seen again after that it is a new hiring
    cycle and delivered as fresh.

    `location` and `experience` are accepted and DELIBERATELY IGNORED. Keeping them in the
    signature means the call sites still read honestly about what they hold, and makes this a
    one-line change if the decision is ever revisited.
    """
    t = (title or "").lower()
    for rx in (_REQID_RE, _CITY_RE):
        t = rx.sub(" ", t)
    t = re.sub(r"[^a-z0-9 ]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    c = re.sub(r"[^a-z0-9]", "", (company or "").lower())
    return hashlib.md5(f"{c}|{t}".encode("utf-8")).hexdigest()
