"""
Scam + dedup helpers — shared by the ingest pipeline.

  1. hard_reject()  — outright scams (fee/deposit/WhatsApp-only/MLM...). The ONLY hard drop.
  2. dedup_key()    — fuzzy key (company + normalized title + location) so the same role
                      cross-posted across boards collapses; different locations stay separate.

Ghost heuristics (age/evergreen/category/staffing/role-mismatch) were removed as unreliable
(see .plan/specs/2026-07-13-quality-filtering-framework.md §9.5): repost/age-laundering is now
the gap-aware seen_jobs ledger (db.dedup_and_ledger), source-trust is quality_tier, and the
per-user quality bar is the bot's source_bar. Pure functions; no network here.
"""
import re
import hashlib
from datetime import datetime, timezone, timedelta


def parse_relative_date(text, now=None):
    """Parse platform 'posted X ago' / 'Posted 3 Days Ago' strings into a real UTC
    datetime, so the freshness gate works for sources that don't give ISO dates.
    Returns None if unparseable (caller decides). NEVER returns now() as a guess.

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
        return None
    if "just now" in t or "few seconds" in t or "few minutes" in t:
        return now
    # "45 minutes ago" used to collapse to exactly now, discarding up to 59 minutes. Read the
    # number when there is one; a bare "minutes ago" still means "essentially just now".
    m = re.search(r"(\d+)\s*(?:minutes?|mins?)\b", t)
    if m:
        try:
            return now - timedelta(minutes=int(m.group(1)))
        except (OverflowError, ValueError):
            return None
    if re.search(r"\bminute", t):
        return now
    if "today" in t or "just posted" in t:
        return now
    if "yesterday" in t:
        return now - timedelta(days=1)
    # Singular "an hour ago" is ONE hour -- it used to fall into the "few hours" bucket and
    # get aged by 3h. Checked before the "few" branch; "a few hours" can't match "a hour".
    if re.search(r"\ban?\s+hour\b", t):
        return now - timedelta(hours=1)
    if re.search(r"\bfew\s+hours?\b", t) or (re.search(r"\bhours?\s+ago\b", t) and not re.search(r"\d", t)):
        return now - timedelta(hours=3)    # "a few hours ago" -> recent
    m = re.search(r"(\d+)\s*\+?\s*(hour|day|week|month|year)", t)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        try:
            if unit == "hour":
                return now - timedelta(hours=n)
            return now - timedelta(days=n * {"day": 1, "week": 7, "month": 30, "year": 365}[unit])
        except (OverflowError, ValueError, KeyError):
            return None   # nonsense magnitude -> unknown date, same as an unparseable string
    return None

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
# Applied to the TITLE only (dedup_key keys location separately), so it must not contain
# tokens that are ordinary English words. The two-letter state codes it used to carry
# -- in|ka|mh|ts|ap|tn|dl|hr|up|wb -- were written for LOCATION matching and never reach a
# location here, but they did strip real words out of titles and FALSE-MERGE distinct roles:
#   "Manager, Supply Chain UP"  ==  "Manager, Supply Chain"
#   "Scale Up Engineer"         ==  "Scale Engineer"
#   "Engineer In Test"          ==  "Engineer Test"
# A false merge means the second posting is dropped as a repost, i.e. silent recall loss.
# Full city/state NAMES stay -- "Engineer - Bangalore" should still collapse onto "Engineer",
# because the city is carried by the location component of the key.
_CITY_RE   = re.compile(
    r"\b(bangalore|bengaluru|hyderabad|pune|mumbai|navi\s*mumbai|new\s*delhi|delhi|gurgaon|gurugram|"
    r"noida|chennai|kolkata|ahmedabad|jaipur|indore|kochi|coimbatore|remote|onsite|on[\s-]*site|"
    r"hybrid|india)\b", re.I)
_SENIOR_RE = re.compile(r"\b(senior|sr|junior|jr|lead|staff|principal|associate|iii|ii|iv|l[1-6]|"
                        r"i{1,3})\b", re.I)
_YEARS_RE  = re.compile(r"\b\d+\s*\+?\s*(?:-\s*\d+\s*)?years?\b", re.I)


def dedup_key(title, company, location=""):
    """Normalize away city / seniority / req-id / years so the same role across postings maps
    to one key. Keyed by company + normalized title + normalized location — so the same role
    in DIFFERENT cities stays separate (delivered per location, framework §9.4) while cross-
    posts of the same (company, role, location) collapse. The gap-aware collapse + ATS-preference
    live in db.dedup_and_ledger.

    A multi-city location is treated as an unordered SET: normalize_location now preserves every
    city a posting names, and the source's array order is not stable (Unstop returns
    `jobDetail.locations` in no particular order), so "Bangalore, Mumbai" and "Mumbai, Bangalore"
    must land on the same key or the same posting would dedup against itself across runs."""
    t = (title or "").lower()
    for rx in (_REQID_RE, _YEARS_RE, _CITY_RE, _SENIOR_RE):
        t = rx.sub(" ", t)
    t = re.sub(r"[^a-z0-9 ]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    c = re.sub(r"[^a-z0-9]", "", (company or "").lower())
    parts = sorted(p.strip() for p in str(location or "").lower().split(",") if p.strip())
    loc = re.sub(r"[^a-z0-9]", "", "".join(parts))
    return hashlib.md5(f"{c}|{t}|{loc}".encode("utf-8")).hexdigest()
