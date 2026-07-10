"""
Ghost / scam / dupe filter — shared by the ATS and JobSpy ingesters.

Three jobs (see RESEARCH.md §4):
  1. hard_reject()  — outright scams (fee/deposit/WhatsApp-only/MLM...). DROP.
  2. ghost_tier()   — weighted composite -> likely_real / caution / likely_ghost.
                      Drop likely_ghost; tag the rest so the bot can deprioritise.
  3. dedup_key() + dedup_against_db() — fuzzy dedup so the same role reposted across
     cities / boards (Indeed cross-posts, aggregators) collapses to one.

Pure functions; callers pass what they have (title, description, published_time,
is_staffing). No network here.
"""
import re
import hashlib
from datetime import datetime, timezone, timedelta


def parse_relative_date(text, now=None):
    """Parse platform 'posted X ago' / 'Posted 3 Days Ago' strings into a real UTC
    datetime, so the freshness gate works for sources that don't give ISO dates.
    Returns None if unparseable (caller decides). NEVER returns now() as a guess."""
    now = now or datetime.now(timezone.utc)
    t = (text or "").strip().lower()
    if not t:
        return None
    if "just now" in t or "few seconds" in t or "few minutes" in t or re.search(r"\bminute", t):
        return now
    if "today" in t or "just posted" in t:
        return now
    if "yesterday" in t:
        return now - timedelta(days=1)
    if re.search(r"\b(an?|few)\s+hours?\b", t) or (re.search(r"\bhours?\s+ago\b", t) and not re.search(r"\d", t)):
        return now - timedelta(hours=3)    # "a few hours ago" -> recent
    m = re.search(r"(\d+)\s*\+?\s*(hour|day|week|month|year)", t)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        return now - timedelta(hours=n) if unit == "hour" else now - timedelta(days=n * {"day": 1, "week": 7, "month": 30, "year": 365}[unit])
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


# ---------------- 2. ghost tier (weighted composite) ----------------
_EVERGREEN_RE = re.compile(
    r"(always\s*hiring|building\s*a?\s*pipeline|future\s*opening|immediate\s*joiner|"
    r"walk[\s-]*in\s*(?:daily|drive|interview)|multiple\s*positions|bulk\s*hiring|mass\s*hiring)", re.I)
_CATEGORY_RISK_RE = re.compile(
    r"(data\s*entry|form\s*filling|copy\s*paste|ad\s*posting|captcha|back\s*office\s*executive)", re.I)
_SENIOR_YEARS_RE = re.compile(r"\b(1[0-9]|[5-9])\s*\+?\s*years\b", re.I)   # 5–19 yrs
_FRESHER_TITLE_RE = re.compile(r"\b(intern|fresher|entry[\s-]*level|graduate|junior|trainee)\b", re.I)


def ghost_tier(title, published_time, now, description="", is_staffing=False):
    """Return (tier, score, reasons). Higher score = more ghost-like."""
    t = title or ""
    blob = f"{title or ''} {description or ''}"
    score, reasons = 0, []

    if published_time is not None and now is not None:
        try:
            age = (now - published_time).days
            if age > 90:   score += 3; reasons.append("age>90d")
            elif age > 60: score += 2; reasons.append("age>60d")
            elif age > 30: score += 1; reasons.append("age>30d")
        except Exception:
            pass
    if _EVERGREEN_RE.search(blob):       score += 2; reasons.append("evergreen")
    if _CATEGORY_RISK_RE.search(t):      score += 3; reasons.append("category-risk")
    if is_staffing:                      score += 2; reasons.append("staffing-poster")
    if _FRESHER_TITLE_RE.search(t) and _SENIOR_YEARS_RE.search(blob):
        score += 2; reasons.append("fresher-title-senior-reqs")

    tier = "likely_ghost" if score >= 4 else ("caution" if score >= 2 else "likely_real")
    return tier, score, reasons


# ---------------- 3. fuzzy dedup ----------------
_REQID_RE  = re.compile(r"[\(\[]?\b(?:req|requisition|job|id|ref|jr|r|posting)[\s#:_\-]*\d{2,}[\)\]]?", re.I)
_CITY_RE   = re.compile(
    r"\b(bangalore|bengaluru|hyderabad|pune|mumbai|navi\s*mumbai|new\s*delhi|delhi|gurgaon|gurugram|"
    r"noida|chennai|kolkata|ahmedabad|jaipur|indore|kochi|coimbatore|remote|onsite|on[\s-]*site|"
    r"hybrid|india|in|ka|mh|ts|ap|tn|dl|hr|up|wb)\b", re.I)
_SENIOR_RE = re.compile(r"\b(senior|sr|junior|jr|lead|staff|principal|associate|iii|ii|iv|l[1-6]|"
                        r"i{1,3})\b", re.I)
_YEARS_RE  = re.compile(r"\b\d+\s*\+?\s*(?:-\s*\d+\s*)?years?\b", re.I)


def dedup_key(title, company):
    """Normalize away city / seniority / req-id / years so the same role across
    postings maps to one key. Keyed by company + normalized title."""
    t = (title or "").lower()
    for rx in (_REQID_RE, _YEARS_RE, _CITY_RE, _SENIOR_RE):
        t = rx.sub(" ", t)
    t = re.sub(r"[^a-z0-9 ]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    c = re.sub(r"[^a-z0-9]", "", (company or "").lower())
    return hashlib.md5(f"{c}|{t}".encode("utf-8")).hexdigest()


def dedup_against_db(schemas, jobs_collection):
    """schemas must each have .dedup_key set. Collapse within-batch by key, then
    drop any whose key already exists in the DB.

    Returns (survivors, repost_keys): survivors = the genuinely-new schemas to write;
    repost_keys = the set of dedup_keys that ALREADY existed in the DB (this ingest is a
    repost of them) -> the caller bumps their repost_count (Phase 2 age-laundering signal).
    """
    within = {}
    for s in schemas:
        k = getattr(s, "dedup_key", None)
        if k and k not in within:
            within[k] = s
        elif not k:
            within[id(s)] = s  # no key -> keep as-is
    keys = [k for k in within if isinstance(k, str)]
    existing = set()
    for i in range(0, len(keys), 500):
        for d in jobs_collection.find({"dedup_key": {"$in": keys[i:i + 500]}}, {"dedup_key": 1}):
            existing.add(d.get("dedup_key"))
    survivors = [s for k, s in within.items() if not (isinstance(k, str) and k in existing)]
    return survivors, existing
