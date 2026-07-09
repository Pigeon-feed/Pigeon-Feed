"""
ATS Ingester — pulls jobs DIRECTLY from public ATS job-board JSON APIs
(Greenhouse / Lever / Ashby / SmartRecruiters / Workable), filters to India,
classifies category, and writes structured JobSchema docs straight into the
`jobs` collection (status='processed', bypassing Jina/Groq — fields are already
clean). Maintains a company->ATS registry in the `ats_boards` collection.

This is the T2 "differentiation" supply: startup/product/GCC roles that never
show up in the Google-Alerts RSS feed. Every posting has a stable ATS id, so
dedup is free (job _id = md5(job_url)).

Safety: user delivery (push to the bot) is gated behind Config.ATS_DELIVER, and
the whole scheduled job behind Config.ATS_INGESTER_ENABLED — both default OFF.
"""
import os
import re
import ssl
import json
import time
import hashlib
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor

from src.config import Config, logger
from src.database.db import Database
from src.database.schemas import JobSchema
from src.services.ghost_filter import hard_reject, ghost_tier, dedup_key, dedup_against_db

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
_CTX = ssl.create_default_context()

INDIA_RE = re.compile(
    r"\b(india|bharat|bangalore|bengaluru|hyderabad|pune|navi mumbai|mumbai|new delhi|delhi|"
    r"gurgaon|gurugram|greater noida|noida|chennai|kolkata|ahmedabad|jaipur|indore|kochi|cochin|"
    r"coimbatore|mysore|mysuru|nagpur|thane|chandigarh|mohali|trivandrum|thiruvananthapuram|"
    r"lucknow|kanpur|bhopal|bhubaneswar|visakhapatnam|vizag|surat|vadodara|rajkot|nashik|"
    r"faridabad|ghaziabad|patna|ranchi|guwahati|dehradun|goa|vijayawada|madurai)\b", re.I)
# NOTE: deliberately NO bare "in"/"ind" tokens — they false-match Indiana ("…, IN"),
# Indianapolis, etc. and would pull US jobs into the India feed. "india" already
# covers "Pan India", "Remote - India", "India - Remote".

# ordered so specific categories win over generic "engineer"/"developer"
CATEGORY_RULES = [
    ("cybersecurity and infosec", ["security engineer", "infosec", "cybersecurity", "cyber security",
        "penetration", "appsec", "devsecops", "soc analyst", "threat", "vulnerability", "security analyst",
        "security architect", "iam ", "grc ", "red team", "blue team", "incident response", "malware",
        "cryptograph", "ethical hack", "pentest", "pen test", "security operations"]),
    ("data science and ai", ["data scientist", "data engineer", "machine learning", "ml engineer",
        "applied scientist", "research scientist", "data analyst", "analytics engineer", "nlp",
        "computer vision", "deep learning", "ai engineer", "ai/ml", "ml/ai", "genai", "generative ai",
        " llm", "prompt engineer", "mlops", "ml ops", "ai researcher", "applied ai", "ai scientist",
        "business intelligence", "\bbi\b", "bi engineer", "data platform", "quantitative", "decision scientist",
        "analytics", "big data"]),
    ("cloud, devops and infrastructure", ["devops", "sre", "site reliability", "cloud engineer",
        "cloud architect", "infrastructure", "platform engineer", "platform reliability", "kubernetes",
        "systems engineer", "network engineer", "reliability engineer", "observability", "terraform",
        "cloud native", "aws engineer", "azure engineer", "gcp engineer", "infra engineer"]),
    ("qa and testing", ["qa engineer", "quality assurance", "test engineer", "sdet", "automation test",
        "test automation", "qa automation", " qa ", "tester", "quality engineer", "quality analyst",
        "test analyst", "performance test", "sqa"]),
    ("ui/ux and product design", ["ux ", "ui ", "ux/ui", "ui/ux", "product design", "ux designer",
        "ui designer", "user experience", "interaction design", "visual design", "product designer",
        "ux researcher", "design engineer", "design system"]),
    ("product and project management", ["product manager", "program manager", "project manager",
        "product owner", "scrum master", "technical program", "associate product", "apm", "product analyst",
        "delivery manager", "agile coach", "technical product"]),
    ("it support and administration", ["it support", "help desk", "helpdesk", "system administrator",
        "sysadmin", "it admin", "desktop support", "technical support engineer", "it technician",
        "it operations", "it executive", "it engineer", "network admin", "service desk", "noc "]),
    ("software engineering and development", ["software engineer", "software developer", "sde", "swe",
        "backend", "back end", "frontend", "front end", "full stack", "fullstack", "full-stack",
        "android", "ios ", "mobile engineer", "web developer", "api engineer",
        "software architect", "solution architect", "solutions engineer", "developer advocate",
        "application developer", "integration engineer", "automation engineer", "embedded", "firmware",
        "blockchain", "solidity", "web3", "golang", "rust developer", "python developer", "java developer",
        ".net", "node.js", "react developer", "salesforce developer", "sap ", "erp ", "game developer",
        "unity developer", "member of technical staff", "\bmts\b", "platform developer"]),
]

# Clearly NON-tech roles -> drop even if a broad tech word appears (e.g. "Sales Engineer").
NON_TECH_RE = re.compile(
    r"\b(sales|business development|\bbd\b|marketing|\bseo\b|content writer|copywriter|social media|"
    r"human resource|\bhr\b|recruit(er|ment|ing)|talent acquisition|finance|account(ant|ing|s)|auditor|"
    r"\btax\b|legal|lawyer|paralegal|compliance|nurse|doctor|physician|pharmacist|teacher|tutor|faculty|"
    r"professor|lecturer|driver|delivery boy|warehouse|chef|cook|waiter|receptionist|front desk|telecaller|"
    r"call cent(er|re)|\bbpo\b|field sales|retail|cashier|housekeeping|electrician|plumber|civil engineer|"
    r"mechanical engineer|electrical engineer|chemical engineer|production engineer|site engineer|"
    r"sales engineer|service engineer|interior design|jewellery|real estate|insurance|"
    r"relationship manager|branch manager|store manager|barista|beautician|counsell?or|dietitian)\b", re.I)

# Any of these = a tech/IT signal; keep (default to software) even if not in a specific bucket.
BROAD_TECH_RE = re.compile(
    r"(engineer|developer|software|programmer|coding|technical|\bit\b|\bict\b|sysadmin|devops|\bsre\b|"
    r"backend|back.end|frontend|front.end|full.?stack|\bapi\b|database|\bsql\b|\bqa\b|\bsdet\b|automation|"
    r"\bml\b|machine learning|\bai\b|data scien|data engineer|analytics|cloud|kubernetes|docker|cyber|"
    r"infosec|security|platform|architect|blockchain|web3|firmware|embedded|salesforce|\bsap\b|\berp\b|\bux\b|\bui\b)",
    re.I)

FRESHER = ["intern", "graduate", "new grad", "new-grad", "entry", "junior", "associate", "fresher",
    "campus", "apprentice", "trainee", "early career", "early-career", "university", "0-1", "0-2"]
SENIOR = ["senior", "staff ", "principal", "lead ", "manager", "head of", "director", " vp ",
    "architect", "sr.", "sr "]

# Recruiter/staffing shells to skip (company-name substrings). India ATS boards are
# heavy with these; they pad pipelines and rarely lead to real hires (see RESEARCH.md).
BLOCKLIST_NAME = ["consulting", "consultancy", "staffing", "recruitment", "recruiters", "manpower",
    "hr services", "hr solutions", "talent solutions", "outsourcing", "placement", "workforce",
    "resourcing", "global services", "squircle", "t-systems", "altisource", "necsws", "randstad",
    "adecco", "teamlease", "quess", "aptask", "collabera", "mindlance",
    # job aggregators / reposters (not real employers — would duplicate feed + reposts):
    "jobgether", "remoterocketship", "crossover", "turing.com", "wellfound", "jobright"]

# Public job-list repos to seed slugs from — the ONLY enumeration path for Lever
# (Common Crawl can't see it: robots.txt-blocked). Slugs are regexed out of the text.
OSS_SEED_URLS = [
    "https://raw.githubusercontent.com/SimplifyJobs/Summer2026-Internships/dev/README.md",
    "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/README.md",
    "https://raw.githubusercontent.com/speedyapply/2027-SWE-College-Jobs/main/README.md",
    "https://raw.githubusercontent.com/speedyapply/2027-SWE-College-Jobs/main/NEW_GRAD_INTL.md",
    "https://raw.githubusercontent.com/vanshb03/Summer2026-Internships/dev/README.md",
]
_OSS_RE = {
    "gh": re.compile(r"(?:boards|job-boards)\.greenhouse\.io/(?:embed/job_board\?for=)?([a-z0-9][a-z0-9\-]{1,40})", re.I),
    "gh_api": re.compile(r"boards-api\.greenhouse\.io/v1/boards/([a-z0-9][a-z0-9\-]{1,40})", re.I),
    "lv": re.compile(r"jobs\.lever\.co/([a-z0-9][a-z0-9\-]{1,40})", re.I),
    "as": re.compile(r"jobs\.ashbyhq\.com/([a-z0-9][a-z0-9\-]{1,40})", re.I),
}

JUNK = {"", "embed", "jobs", "careers", "job", "api", "v1", "o", "apply", "static", "assets", "board",
    "boards", "posting", "postings", "search", "widget", "account", "accounts", "companies", "v3"}


# ------------------------- low-level HTTP -------------------------
def _get_text(url, timeout=20):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
            return r.read().decode("utf-8", "replace") if r.status == 200 else None
    except Exception:
        return None

def _get_json(url, timeout=20, retries=1):
    for attempt in range(retries + 1):
        t = _get_text(url, timeout)
        if t is not None:
            try:
                return json.loads(t)
            except Exception:
                return None
        if attempt < retries:
            time.sleep(1.5 * (attempt + 1))  # transient error / rate-limit backoff
    return None

def _post_json(url, payload, headers, timeout=15):
    try:
        data = json.dumps(payload).encode("utf-8")
        h = {"Content-Type": "application/json", "User-Agent": UA}
        h.update(headers or {})
        req = urllib.request.Request(url, data=data, headers=h, method="POST")
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return None


# ------------------------- per-ATS fetchers -------------------------
# each returns (company_name, [ {title, location, url, job_type} ]) or None if the board doesn't exist
def fetch_greenhouse(slug):
    d = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=false")
    if not isinstance(d, dict) or "jobs" not in d:
        return None
    meta = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}")
    name = (meta or {}).get("name") or _slug_to_name(slug)
    jobs = [{"title": j.get("title", ""), "location": (j.get("location") or {}).get("name", "") or "",
             "url": j.get("absolute_url", ""), "job_type": None,
             "published": _epoch_or_iso(j.get("updated_at"))} for j in d["jobs"]]
    return name, jobs

def fetch_lever(slug):
    d = _get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    if not isinstance(d, list):
        return None
    jobs = [{"title": j.get("text", ""), "location": (j.get("categories") or {}).get("location", "") or "",
             "url": j.get("hostedUrl", ""), "job_type": (j.get("categories") or {}).get("commitment"),
             "published": _epoch_or_iso(j.get("createdAt"))} for j in d]
    return _slug_to_name(slug), jobs

def fetch_ashby(slug):
    d = _get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=false")
    if not isinstance(d, dict) or "jobs" not in d:
        return None
    jobs = [{"title": j.get("title", ""), "location": j.get("location", "") or "",
             "url": j.get("jobUrl") or j.get("applicationUrl") or "",
             "job_type": j.get("employmentType"), "published": j.get("publishedDate")} for j in d["jobs"]]
    return _slug_to_name(slug), jobs

def fetch_smartrecruiters(slug):
    d = _get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100")
    if not isinstance(d, dict) or "content" not in d:
        return None
    jobs = []
    for j in d["content"]:
        loc = j.get("location") or {}
        loc_str = ", ".join(x for x in [loc.get("city"), loc.get("region"), loc.get("country")] if x)
        jobs.append({"title": j.get("name", ""), "location": loc_str,
                     "url": f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}" if j.get("id") else "",
                     "job_type": (j.get("typeOfEmployment") or {}).get("label"),
                     "published": j.get("releasedDate")})
    return _slug_to_name(slug), jobs

def fetch_workable(slug):
    d = _get_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true")
    if not isinstance(d, dict) or "jobs" not in d:
        return None
    name = d.get("name") or _slug_to_name(slug)
    jobs = [{"title": j.get("title", ""),
             "location": ", ".join(x for x in [j.get("city"), j.get("country")] if x),
             "url": j.get("url") or j.get("application_url") or "",
             "job_type": j.get("employment_type"), "published": j.get("published_on")} for j in d["jobs"]]
    return name, jobs

def _bz_part(v):
    if isinstance(v, dict):
        return str(v.get("name") or "")
    return str(v) if v else ""

def fetch_breezy(slug):
    d = _get_json(f"https://{slug}.breezy.hr/json")
    if not isinstance(d, list):
        return None
    jobs = []
    for j in d:
        loc = j.get("location") or {}
        if isinstance(loc, dict):
            loc_str = ", ".join(p for p in [_bz_part(loc.get("city")), _bz_part(loc.get("state")),
                                            _bz_part(loc.get("country"))] if p)
        else:
            loc_str = str(loc)
        jt = j.get("type")
        jobs.append({"title": j.get("name", ""), "location": loc_str,
                     "url": j.get("url") or f"https://{slug}.breezy.hr/p/{j.get('_id', '')}",
                     "job_type": jt.get("name") if isinstance(jt, dict) else jt,
                     "published": j.get("published_date")})
    return _slug_to_name(slug), jobs

_KEKA_GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

def fetch_keka(slug):
    """Keka (Indian HRMS, small/mid India cos). 2-step: careers page has a portal
    GUID -> the embedjobs API returns rich jobs (publishedOn ISO, jobLocations w/ country)."""
    html = _get_text(f"https://{slug}.keka.com/careers/", timeout=15)
    if not html:
        return None
    m = _KEKA_GUID.search(html)
    if not m:
        return None
    d = _get_json(f"https://{slug}.keka.com/careers/api/embedjobs/default/active/{m.group(0)}")
    raw = d if isinstance(d, list) else ((d or {}).get("data") or (d or {}).get("jobs") or [])
    if not raw:
        return None
    jobs = []
    for j in raw:
        locs = [x for x in (j.get("jobLocations") or []) if isinstance(x, dict)]
        loc_str = ", ".join(filter(None, [locs[0].get("city"), locs[0].get("state"),
                                          locs[0].get("countryName")])) if locs else ""
        jobs.append({"title": j.get("title", ""), "location": loc_str,
                     "url": f"https://{slug}.keka.com/careers/jobdetails/{j.get('id')}",
                     "job_type": j.get("jobType"), "published": j.get("publishedOn")})
    return _slug_to_name(slug), jobs

def _post_json_body(url, payload, timeout=15):
    try:
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                     headers={"User-Agent": UA, "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
            return json.loads(r.read().decode("utf-8", "replace")) if r.status == 200 else None
    except Exception:
        return None

def _zoho_date(v):
    for fmt in ("%d/%m/%Y", "%m/%d/%Y"):   # tenant locale varies; India tends DD/MM
        try:
            return datetime.strptime(str(v), fmt).replace(tzinfo=timezone.utc)
        except Exception:
            pass
    return None

def fetch_zoho(slug):
    """Zoho Recruit (huge among Indian SMBs) — public career API, no auth."""
    d = _get_json(f"https://{slug}.zohorecruit.com/recruit/v2/public/Job_Openings"
                  f"?pagename=Careers&source=CareerSite&extra_fields=%5B%22Date_Opened%22%5D")
    raw = (d or {}).get("data") if isinstance(d, dict) else None
    if not raw:
        return None
    jobs = []
    for j in raw:
        loc = ", ".join(filter(None, [j.get("City"), j.get("State"), j.get("Country")]))
        jobs.append({"title": j.get("Posting_Title") or j.get("Job_Opening_Name", ""), "location": loc,
                     "url": j.get("$url") or f"https://{slug}.zohorecruit.com/jobs/Careers",
                     "job_type": j.get("Job_Type"), "published": _zoho_date(j.get("Date_Opened"))})
    return _slug_to_name(slug), jobs

def fetch_greythr(slug):
    """greytHR Recruit (Indian HRMS) — public POST career API. India-native, so no
    location names (they're IDs) -> label India; the API's created_at is a real date."""
    d = _post_json_body(f"https://{slug}.greythr.com/hire/api/career/published_jobs/", {})
    raw = (d or {}).get("data") if isinstance(d, dict) else None
    if not raw:
        return None
    jobs = [{"title": j.get("title", ""), "location": "India",
             "url": f"https://{slug}.greythr.com/hire/jobs/{j.get('slug') or j.get('id')}",
             "job_type": j.get("job_type"), "published": _epoch_or_iso(j.get("created_at"))} for j in raw]
    return _slug_to_name(slug), jobs

def fetch_zappyhire(slug):
    """Zappyhire (small Ernakulam ATS, India). Public jobsearch API."""
    d = _get_json(f"https://{slug}.zappyhire-multitenant-be-prod.zappyhire.com/api/jobs/jobsearch/?page=1&page_size=50")
    hits = ((d or {}).get("results") or {}).get("hits") if isinstance(d, dict) else None
    if not hits:
        return None
    jobs = []
    for h in hits:
        src = h.get("_source") or {}
        sort = h.get("sort") or []
        pub = None
        if sort and isinstance(sort[0], (int, float)):
            try:
                pub = datetime.fromtimestamp(sort[0] / 1000, tz=timezone.utc)
            except Exception:
                pub = None
        jobs.append({"title": src.get("title", ""), "location": src.get("location") or "India",
                     "url": f"https://recruitcareers.zappyhire.com/{slug}?job={src.get('job')}",
                     "job_type": src.get("job_type"), "published": pub})
    return _slug_to_name(slug), jobs

FETCHERS = {"gh": fetch_greenhouse, "lv": fetch_lever, "as": fetch_ashby, "sr": fetch_smartrecruiters,
            "wk": fetch_workable, "bz": fetch_breezy, "ke": fetch_keka, "zr": fetch_zoho, "gt": fetch_greythr,
            "zp": fetch_zappyhire}
ATS_NAME = {"gh": "greenhouse", "lv": "lever", "as": "ashby", "sr": "smartrecruiters", "wk": "workable",
            "bz": "breezy", "ke": "keka", "zr": "zoho", "gt": "greythr", "zp": "zappyhire"}
ATS_SOURCE = {"gh": "greenhouse.io", "lv": "lever.co", "as": "ashbyhq.com", "sr": "smartrecruiters.com",
              "wk": "workable.com", "bz": "breezy.hr", "ke": "keka.com", "zr": "zohorecruit.com",
              "gt": "greythr.com", "zp": "zappyhire.com"}
CC_HOSTS = {"gh": ["boards.greenhouse.io", "job-boards.greenhouse.io"], "lv": ["jobs.lever.co"],
            "as": ["jobs.ashbyhq.com"], "sr": ["jobs.smartrecruiters.com"], "wk": ["apply.workable.com"]}
# Subdomain-based ATS ({company}.host) — enumerated separately (see refresh_registry)
CC_SUBDOMAIN_HOSTS = {"bz": "breezy.hr", "ke": "keka.com", "zr": "zohorecruit.com", "gt": "greythr.com",
                      "zp": "zappyhire-multitenant-be-prod.zappyhire.com"}


# ------------------------- helpers -------------------------
def _slug_to_name(slug):
    return re.sub(r"[-_]+", " ", slug).strip().title()

def _epoch_or_iso(v):
    """Parse a real posted date from epoch-ms OR an ISO string. Returns None if
    unparseable (caller decides fallback) — NEVER silently stamp now() here, or
    the freshness gate + ghost-age signal break."""
    if not v:
        return None
    try:
        if isinstance(v, (int, float)) or str(v).isdigit():
            return datetime.fromtimestamp(int(v) / 1000, tz=timezone.utc)
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None

def is_india(loc):
    return bool(INDIA_RE.search(loc or ""))

_CAT_CACHE = {}
CATEGORIES = [c for c, _ in CATEGORY_RULES]

def classify_category(title, extra="", source_scoped=False):
    """Bucket a job into one of the 8 tech categories, or None to DROP (non-tech).
    Robust to emerging/unknown roles: an unrecognized title with any tech signal is
    KEPT (defaulted to software) rather than dropped — only clearly non-tech drops.
      title        : job title
      extra        : department/description text to strengthen the signal
      source_scoped: True when the SOURCE already scoped to tech (e.g. Unstop's IT
                     category, JobSpy tech search) -> trust it, don't drop unknowns.
    """
    t = " " + (title or "").lower() + " "
    for cat, kws in CATEGORY_RULES:           # 1) specific tech bucket wins (checked first)
        if any(k in t for k in kws):
            return cat
    blob = t + " " + (extra or "").lower()
    if NON_TECH_RE.search(blob):              # 2) clearly non-tech -> drop
        return None
    if BROAD_TECH_RE.search(blob) or source_scoped:  # 3) tech signal / tech-scoped source -> keep
        return "software engineering and development"
    return _llm_category(title, extra)        # 4) truly ambiguous -> optional LLM (else None)


def _llm_category(title, extra=""):
    """Optional Groq classifier for titles the rules can't place (novel roles / edge
    cases). Gated by CATEGORY_LLM (default OFF to spare Groq quota); cached per title."""
    if not getattr(Config, "CATEGORY_LLM", False) or not title:
        return None
    key = title.strip().lower()[:120]
    if key in _CAT_CACHE:
        return _CAT_CACHE[key]
    result = None
    try:
        from openai import OpenAI
        gk = Config.get_current_groq_key()
        if gk:
            client = OpenAI(base_url="https://api.groq.com/openai/v1", api_key=gk)
            opts = "; ".join(CATEGORIES)
            r = client.chat.completions.create(
                model="llama-3.1-8b-instant", temperature=0.0, max_tokens=20,
                messages=[{"role": "user", "content":
                    f"Classify this job into EXACTLY one of these categories, or reply 'none' if it is "
                    f"NOT a software/IT/tech role. Categories: {opts}. "
                    f"Job title: {title}. {('Context: ' + extra[:200]) if extra else ''} "
                    f"Reply with only the category text or 'none'."}])
            ans = (r.choices[0].message.content or "").strip().lower()
            result = next((c for c in CATEGORIES if c in ans or ans in c), None)
    except Exception:
        result = None
    _CAT_CACHE[key] = result
    return result

def guess_experience(title):
    t = (title or "").lower()
    if any(k in t for k in FRESHER):
        return "Entry-level"
    if any(k in t for k in SENIOR):
        return "Senior-level"
    m = re.search(r"(\d+)\s*\+?\s*(?:-\s*\d+)?\s*years", t)
    if m:
        return f"{m.group(1)}+ years"
    return None  # unspecified -> scorer treats as match-all

def _job_id(url):
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()


# ------------------------- Common Crawl enumeration -------------------------
def _cc_latest():
    d = _get_json("https://index.commoncrawl.org/collinfo.json", timeout=30)
    return d[0].get("id") if isinstance(d, list) and d else None

def _cc_slugs(base, host, cap):
    # UNION of recency-filtered + all-time queries — maximizes distinct coverage
    # (the `from` filter helps some hosts, zeros others; union gets the best of both).
    out, seen = [], set()
    for params in ({"from": "20250101"}, {}):
        p = {"url": f"{host}/*", "output": "json", "fl": "url", "limit": "150000"}
        p.update(params)
        txt = _get_text(f"{base}?{urllib.parse.urlencode(p)}", timeout=150)
        if not txt:
            continue
        for line in txt.splitlines():
            try:
                u = json.loads(line).get("url", "")
            except Exception:
                continue
            seg = urllib.parse.urlparse(u).path.strip("/").split("/")[0].lower()
            if seg and seg not in JUNK and seg not in seen and "." not in seg and "?" not in seg:
                seen.add(seg); out.append(seg)
                if len(out) >= cap:
                    return out
    return out

def _cc_subdomains(base, host, cap):
    """Enumerate distinct {sub}.host subdomains from Common Crawl (for subdomain-based
    ATS like Breezy: {company}.breezy.hr)."""
    import json as _json
    q = urllib.parse.urlencode({"url": host, "matchType": "domain", "output": "json",
                                "fl": "url", "limit": "120000", "from": "20250101"})
    txt = _get_text(f"{base}?{q}", timeout=150)
    out, seen = [], set()
    sub_re = re.compile(rf"([a-z0-9][a-z0-9-]*)\.{re.escape(host)}$")
    for line in (txt or "").splitlines():
        try:
            h = urllib.parse.urlparse(_json.loads(line).get("url", "")).netloc.lower()
        except Exception:
            continue
        m = sub_re.match(h)
        if m:
            sub = m.group(1)
            if sub not in ("www", "app", "api", "static", "cdn") and sub not in seen:
                seen.add(sub); out.append(sub)
                if len(out) >= cap:
                    break
    return out

def _oss_seed_slugs():
    """Regex ATS board slugs out of public job-list repos. Primary source for
    Lever (Common Crawl can't index it) + supplements Greenhouse/Ashby."""
    seeds = {"gh": set(), "lv": set(), "as": set()}
    for url in OSS_SEED_URLS:
        txt = _get_text(url, timeout=30)
        if not txt:
            continue
        for s in _OSS_RE["gh"].findall(txt) + _OSS_RE["gh_api"].findall(txt):
            if s.lower() not in JUNK:
                seeds["gh"].add(s.lower())
        for s in _OSS_RE["lv"].findall(txt):
            if s.lower() not in JUNK:
                seeds["lv"].add(s.lower())
        for s in _OSS_RE["as"].findall(txt):
            if s.lower() not in JUNK:
                seeds["as"].add(s.lower())
    return seeds

def _is_blocked(company_name):
    n = (company_name or "").lower()
    return any(b in n for b in BLOCKLIST_NAME)


# ------------------------- registry (ats_boards collection) -------------------------
def _boards_col():
    return Database().db["ats_boards"]

def refresh_registry(per_host_cap=None, max_workers=24):
    """Enumerate board slugs (Common Crawl for GH/Ashby/SmartRec/Workable + OSS
    repos for Lever), probe them, and upsert resolved boards (WITH company names,
    India counts, and a recruiter-shell `is_blocked` flag) into `ats_boards`.
    Expensive — meant to run on a slow cadence (see run_ats_registry_refresh)."""
    cap = per_host_cap if per_host_cap is not None else getattr(Config, "ATS_ENUM_CAP", 2500)
    candidates = {ats: set() for ats in FETCHERS}

    # 1) Common Crawl (Lever is robots-blocked -> yields 0; that's why OSS below)
    base = _cc_latest()
    if base:
        cc_base = f"https://index.commoncrawl.org/{base}-index"
        logger.info("ATS registry: Common Crawl enumeration", extra={"service": "ATSIngester",
                    "collection": base, "cap": cap})
        for ats, hosts in CC_HOSTS.items():
            for host in hosts:
                for s in _cc_slugs(cc_base, host, cap):
                    candidates[ats].add(s)
        for ats, host in CC_SUBDOMAIN_HOSTS.items():   # Breezy etc. (subdomain-based)
            for s in _cc_subdomains(cc_base, host, cap):
                candidates[ats].add(s)
    # 2) OSS job-list repos — the enumeration path for Lever + supplements GH/Ashby
    oss = _oss_seed_slugs()
    for ats in ("gh", "lv", "as"):
        candidates[ats].update(oss.get(ats, set()))
    logger.info("ATS registry: OSS seed", extra={"service": "ATSIngester",
                "lever": len(oss.get("lv", [])), "gh": len(oss.get("gh", [])), "as": len(oss.get("as", []))})

    tasks = [(ats, slug) for ats, slugs in candidates.items() for slug in slugs]
    logger.info("ATS registry: probing candidates", extra={"service": "ATSIngester", "candidates": len(tasks)})

    def probe(t):
        ats, slug = t
        try:
            res = FETCHERS[ats](slug)
        except Exception:
            res = None
        if not res:
            return None
        name, jobs = res
        india = [j for j in jobs if is_india(j["location"])]
        return {"_id": f"{ats}:{slug}", "ats": ATS_NAME[ats], "slug": slug, "company_name": name,
                "board_url": _board_url(ats, slug), "total_count": len(jobs), "india_count": len(india),
                "has_india": len(india) > 0, "is_blocked": _is_blocked(name), "is_active": True,
                "last_checked_at": datetime.now(timezone.utc)}

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        rows = [r for r in ex.map(probe, tasks) if r]

    col = _boards_col()
    from pymongo import UpdateOne
    ops = [UpdateOne({"_id": r["_id"]},
                     {"$set": {k: r[k] for k in r if k != "_id"},
                      "$setOnInsert": {"added_at": datetime.now(timezone.utc)}}, upsert=True) for r in rows]
    upserted = 0
    if ops:
        res = col.bulk_write(ops, ordered=False)
        upserted = res.upserted_count
    india_boards = sum(1 for r in rows if r["has_india"] and not r["is_blocked"])
    logger.info("ATS registry refreshed", extra={"service": "ATSIngester", "resolved": len(rows),
                "india_boards": india_boards, "new_boards": upserted, "event_category": "job_lifecycle"})
    return {"resolved": len(rows), "india_boards": india_boards, "new": upserted,
            "blocked": sum(1 for r in rows if r["is_blocked"])}

def _board_url(ats, slug):
    return {"gh": f"https://boards.greenhouse.io/{slug}", "lv": f"https://jobs.lever.co/{slug}",
            "as": f"https://jobs.ashbyhq.com/{slug}", "sr": f"https://jobs.smartrecruiters.com/{slug}",
            "wk": f"https://apply.workable.com/{slug}", "bz": f"https://{slug}.breezy.hr",
            "ke": f"https://{slug}.keka.com/careers", "zr": f"https://{slug}.zohorecruit.com/jobs/Careers",
            "gt": f"https://{slug}.greythr.com/hire/jobs/",
            "zp": f"https://recruitcareers.zappyhire.com/{slug}"}.get(ats, "")


# ------------------------- ingest -------------------------
def ingest(deliver=False, max_boards=None, max_deliver=200):
    """Fetch India jobs from active India-yielding boards, classify, dedup into
    `jobs` (status=processed). Optionally push net-new to the bot (gated)."""
    db = Database()
    boards = list(_boards_col().find({"is_active": True, "has_india": True, "is_blocked": {"$ne": True}}))
    if max_boards:
        boards = boards[:max_boards]
    logger.info("ATS ingest starting", extra={"service": "ATSIngester", "boards": len(boards), "deliver": deliver})

    ats_by_name = {v: k for k, v in ATS_NAME.items()}
    new_schemas, delivered = [], 0
    now = datetime.now(timezone.utc)
    dropped = {"scam": 0, "ghost": 0}

    for b in boards:
        ats = ats_by_name.get(b["ats"])
        if not ats:
            continue
        try:
            res = FETCHERS[ats](b["slug"])
        except Exception:
            res = None
        if not res:
            continue
        company, jobs = res
        for j in jobs:
            if not j["url"] or not is_india(j["location"]):
                continue
            cat = classify_category(j["title"])
            if not cat:                     # non-tech -> skip (quality gate)
                continue
            if hard_reject(j["title"]):     # scam rail
                dropped["scam"] += 1; continue
            pub = j.get("published")   # real date or None (never fake now())
            tier, _s, _r = ghost_tier(j["title"], pub, now)
            if tier == "likely_ghost":
                dropped["ghost"] += 1; continue
            schema = JobSchema(
                _id=_job_id(j["url"]), title=j["title"].strip()[:200], company=company,
                location=j["location"].strip()[:120],
                job_type=("Internship" if "intern" in j["title"].lower() else (j.get("job_type") or "Full-time")),
                job_url=j["url"], source_url=b["board_url"], source=ATS_SOURCE[ats], category=cat,
                published_time=pub, experience_required=guess_experience(j["title"]),
                job_summary=f"{cat.title()} role at {company} ({j['location']}). Direct from company careers page.",
                status="processed", updated_at=now,
                dedup_key=dedup_key(j["title"], company), ghost_tier=tier,
            )
            new_schemas.append(schema)

    # fuzzy dedup (collapse cross-posted / near-dup roles vs batch + DB), then insert
    new_schemas = dedup_against_db(new_schemas, db.jobs)
    inserted = db.add_jobs(new_schemas)
    logger.info("ATS ingest wrote jobs", extra={"service": "ATSIngester", "candidates": len(new_schemas),
                "net_new": inserted, "dropped_scam": dropped["scam"], "dropped_ghost": dropped["ghost"],
                "event_category": "job_lifecycle"})

    # delivery is gated + capped; only push jobs that were actually net-new this run
    if deliver and inserted:
        net_new_ids = _which_are_new(new_schemas)
        for schema in new_schemas:
            if delivered >= max_deliver:
                break
            if schema.id not in net_new_ids:
                continue
            if _push_to_bot(schema):
                delivered += 1
            time.sleep(0.2)
        logger.info("ATS ingest delivered", extra={"service": "ATSIngester", "delivered": delivered})

    return {"candidates": len(new_schemas), "net_new": inserted, "delivered": delivered}

def _which_are_new(schemas):
    """Return the set of ids that are present in DB as ATS-sourced (i.e., we own them)."""
    ids = [s.id for s in schemas]
    found = Database().jobs.find({"_id": {"$in": ids}, "source": {"$in": list(ATS_SOURCE.values())}}, {"_id": 1})
    return {d["_id"] for d in found}

def is_fresh(schema, max_age_hours=None):
    """Freshness gate: only deliver jobs posted within the window. Jobs are still
    STORED for dedup/corpus — this only controls whether we NOTIFY users, so a
    months-old job discovered net-new on a deep board scan never gets pushed."""
    max_age = max_age_hours if max_age_hours is not None else getattr(Config, "MAX_DELIVER_AGE_HOURS", 72)
    pt = getattr(schema, "published_time", None)
    if not pt:
        return False                      # unknown date -> don't spam users (be conservative)
    if pt.tzinfo is None:
        pt = pt.replace(tzinfo=timezone.utc)
    age_h = (datetime.now(timezone.utc) - pt).total_seconds() / 3600.0
    return 0 <= age_h <= max_age

def _push_to_bot(schema):
    if not Config.BOT_SERVICE_URL:
        return False
    if not is_fresh(schema):              # <-- freshness gate: never notify about stale jobs
        return False
    payload = {"id": schema.id, "title": schema.title, "job_url": schema.job_url, "company": schema.company,
               "category": schema.category, "location": schema.location, "job_type": schema.job_type,
               "experience_required": schema.experience_required, "salary_range": schema.salary_range,
               "job_summary": schema.job_summary, "tech_stack_must_have": schema.tech_stack_must_have,
               "tech_stack_good_to_have": schema.tech_stack_good_to_have}
    status = _post_json(f"{Config.BOT_SERVICE_URL}/api/v1/job-alert", payload,
                        {"Authorization": f"Bearer {Config.WORKER_API_KEY}"})
    return status == 200


# ------------------------- scheduler entrypoint -------------------------
def run_ats_registry_refresh():
    """SLOW cadence (e.g., every 2 weeks): rebuild the company->ATS registry from
    Common Crawl + OSS repos. Boards change slowly, so this is deliberately rare."""
    if not getattr(Config, "ATS_INGESTER_ENABLED", False):
        return
    refresh_registry()

def run_ats_ingest():
    """FAST cadence (e.g., every 6h): fetch fresh jobs from known India boards.
    Bootstraps the registry once if it's still empty. Delivery gated by ATS_DELIVER."""
    if not getattr(Config, "ATS_INGESTER_ENABLED", False):
        return
    if _boards_col().estimated_document_count() == 0:
        refresh_registry()
    ingest(deliver=getattr(Config, "ATS_DELIVER", False))


if __name__ == "__main__":
    # Standalone controlled run: refresh registry + ingest, NO delivery by default.
    print("Refreshing ATS registry (Common Crawl + OSS repos)...")
    print(refresh_registry())
    print("Ingesting India tech jobs (deliver=False)...")
    print(ingest(deliver=False))
