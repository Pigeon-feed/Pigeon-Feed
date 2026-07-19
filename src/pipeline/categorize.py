"""Job categorization + India / experience / staffing intelligence.

Fail-safe toward KEEPING tech: a specific bucket wins, then a clearly non-tech title
drops, then any tech signal (or a tech-scoped source) keeps (default software) so
emerging/unknown roles survive, then an optional Groq LLM handles the ambiguous tail
(off by default). Also owns is_india (location filter), guess_experience, and
_is_blocked (recruiter/staffing-shell blocklist). Used by the pipeline, the source
adapters (is_india), and the ATS/Workday registry probes (is_india + _is_blocked).
"""
import re
import unicodedata
from src.config import Config


# ---------------------------------------------------------------------------
# is_india(loc) — location gate for ATS / Workday adapters
# ---------------------------------------------------------------------------
# Multi-pattern approach covering all Indian cities (Tier 1-3), alternate names,
# state names, tech parks/SEZs, neighborhoods, and India keywords.
#
# Design:
#   1. Fast path: "india"/"bharat" keyword (covers majority of matches)
#   2. Comprehensive city matching with word boundaries
#   3. State / UT full names
#   4. Tech park / SEZ names (India-specific)
#   5. Neighborhoods of major IT cities
#   6. \b boundaries prevent "Indiana" matching "india"
#
# What passes  -> job stays in India feed
# What fails   -> job dropped from India feed
# Standalone "Remote" from global boards: FAIL here, handled at ranking layer
# ---------------------------------------------------------------------------

def _strip_accents(s):
    """Remove diacritics: Montréal -> Montreal, São Paulo -> Sao Paulo."""
    return "".join(c for c in unicodedata.normalize("NFD", s)
                   if unicodedata.category(c) != "Mn")

def _loc_variants(loc):
    """Yield the raw location, lowercased, and accent-stripped lowercase."""
    low = (loc or "").strip().lower()
    if not low:
        return []
    return [low, _strip_accents(low).lower()]


# 1. Explicit India keywords (fast path — catches ~60% of matches)
_INDIA_KEYWORD_RE = re.compile(
    r"\b(india|bharat|pan[\s-]*india)\b", re.I
)

# 2. Indian cities — Tier 1 + Tier 2 + alternate names + abbreviations.
#    Longer variants listed FIRST so regex alternation matches them before
#    shorter substrings (e.g. "new delhi" before "delhi").
_CITY_RE = re.compile(
    r"\b("
    # -- Tier 1: official + legacy + airport codes + abbreviations -----------
    r"navi mumbai|new bombay|"
    r"new delhi|delhi ncr|"
    r"chhatrapati sambhaji nagar|"
    r"thiruvananthapuram|trivandrum|"
    r"visakhapatnam|vizag|"
    r"bengaluru|bangalore|"
    r"secunderabad|sec[\s-]bad|cyberabad|"
    r"hyderabad|"
    r"mumbai|bombay|"
    r"chennai|madras|"
    r"ahmedabad|"
    r"kolkata|calcutta|"
    r"pune|poona|puna|"
    r"varanasi|benares|kashi|"
    r"prayagraj|allahabad|"
    r"vadodara|baroda|"
    r"coimbatore|kovai|"
    r"vijayawada|bezawada|"
    r"lucknow|kanpur|cawnpore|"
    r"nagpur|indore|bhopal|surat|jaipur|patna|ranchi|"
    r"ghaziabad|faridabad|ludhiana|nashik|nasik|rajkot|meerut|"
    r"srinagar|amritsar|agra|madurai|raipur|dhanbad|"
    # NOTE: bare 2-3 letter airport codes (blr/hyd/del/amd/mas/pat/mer/...) were removed —
    # as \b-bounded tokens they false-match non-India strings ("Del Mar, CA", "Del Rio, TX",
    # "AMD", "Pat, France", "Boulogne-sur-Mer"). ATS location fields use full city names, so
    # the recall cost is ~nil; keeping this a HARD, precise gate (no US/foreign leakage).
    # -- Tier 2: common in job postings ------------------------------------
    r"mysore|mysuru|"
    r"hubli|hubballi|dharwad|"
    r"mangalore|mangaluru|"
    r"belgaum|belagavi|"
    r"gulbarga|kalaburagi|"
    r"kochi|cochin|"
    r"kozhikode|calicut|"
    r"thrissur|trichur|"
    r"kollam|quilon|"
    r"warangal|hanamkonda|"
    r"tiruchirappalli|trichy|"
    r"thanjavur|tanjore|"
    r"jamshedpur|tatanagar|"
    r"bhubaneswar|cuttack|"
    r"guwahati|dehradun|haridwar|"
    r"goa|panaji|"
    r"noida|greater noida|gurgaon|gurugram|"
    r"thane|mohali|chandigarh|howrah|"
    r"tirupati|tirupathi|guntur|nellore|kurnool|kakinada|"
    r"rajahmundry|anantapur|kadapa|"
    r"sonipat|sonepat|rohtak|panipat|panchkula|ambala|karnal|hisar|"
    r"gorakhpur|bareilly|aligarh|moradabad|saharanpur|jhansi|mathura|"
    r"gaya|muzaffarpur|"
    r"bhilai|bilaspur|durg|"
    r"ujjain|sagar|"
    r"solapur|kolhapur|sangli|nanded|amravati|aurangabad|"
    r"bhiwandi|vasai|virar|satara|latur|"
    r"jamnagar|bhavnagar|anand|nadiad|dahod|"
    r"gwalior|jabalpur|"
    r"davangere|"
    r"salem|erode|vellore|tiruvannamalai|kumbakonam|"
    r"jalandhar|patiala|hoshiarpur|"
    r"udaipur|ajmer|bikaner|alwar|"
    r"siliguri|durgapur|asansol|bardhaman|burdwan|"
    r"bokaro|"
    r"nizamabad|karimnagar|"
    r"tirunelveli|malappuram|kannur|"
    r"kadapa|ysr kadapa|"
    r"sri ganganagar|"
    r"dhanbad|"
    # -- SEZ / tech park names (India-specific) ----------------------------
    r"electronic city|e[\s-]city|"
    r"manyata tech park|embassy manyata|"
    r"itpl|itpb|international tech park|"
    r"rmz ecospace|rmz ecoworld|"
    r"embassy tech(?:village| park)|embassy golf links|egl|"
    r"bagmane tech park|"
    r"brigade tech(?: gardens|park)|"
    r"prestige tech park|prestige shantiniketan|"
    r"global village tech park|"
    r"hitec city|hitech city|"
    r"mindspace|"
    r"waverock|wavrock|"
    r"divyasree orion|"
    r"q city|"
    r"financial district hyderabad|"
    r"cyber towers|"
    r"pocharam it|adibatla|"
    r"seepz|millennium business park|"
    r"tidel park|"
    r"sipcot it park|"
    r"elcot sez|"
    r"olympia tech park|"
    r"rmz millennia|"
    r"ramanujan it|"
    r"tecci park|"
    r"rajiv gandhi infotech|hinjewadi|hinjawadi|"
    r"eon it park|eon free zone|"
    r"magarpatta|"
    r"commerzone|"
    r"salt lake sector|saltlec|"
    r"technopolis|"
    r"godrej waterside|"
    r"technopark|infopark|cybercity kochi|"
    r"crystal it park|"
    # -- Neighborhoods / areas of major IT cities --------------------------
    r"whitefield|"
    r"koramangala|"
    r"hsr layout|"
    r"marathahalli|marathahalli|"
    r"bellandur|"
    r"sarjapur|"
    r"hebbal|"
    r"indiranagar|"
    r"btm layout|"
    r"jp nagar|jayanagar|"
    r"kadugodi|brookefield|hoodi|varthur|"
    r"kr puram|kurubarahalli|"
    r"yelahanka|devanahalli|"
    r"bannerghatta|"
    r"domlur|frazer town|"
    r"mg road|lavelle road|"
    r"silk board|bommasandra|"
    r"thanisandra|hennur|panathur|"
    r"andheri|goregaon|powai|"
    r"bkc|bandra kurla|"
    r"lower parel|nariman point|"
    r"malad|jogeshwari|"
    r"airoli|mahape|turbhe|rabale|vashi|belapur|"
    r"dlf cyber city|cyber hub|"
    r"udyog vihar|"
    r"sohna road|golf course road|"
    r"dwarka|rohini|saket|"
    r"connaught place|nehru place|"
    r"jasola|okhla|"
    r"madhapur|gachibowli|"
    r"kondapur|kukatpally|kphb|miyapur|"
    r"banjara hills|jubilee hills|ameerpet|"
    r"kothaguda|manikonda|kokapet|pocharam|shamshabad|begumpet|uppal|"
    r"omr|it expressway|old mahabalipuram|"
    r"sholinganallur|perungudi|thoraipakkam|siruseri|"
    r"taramani|porur|ambattur|guindy|adyar|velachery|"
    r"nungambakkam|anna nagar|kodambakkam|karapakkam|kelambakkam|"
    r"hinjewadi|hinjawadi|kharadi|"
    r"viman nagar|kalyani nagar|baner|yerwada|"
    r"wakad|tathawade|hadapsar|wagholi|aundh|balewadi|"
    r"shivajinagar|deccan|koregaon park|erandwane|"
    r"sector v|rajarhat|new town|"
    r"em bypass|park street|bbd bagh|dumdum|gariahat"
    r")\b",
    re.I
)

# 3. Indian states and union territories — full names
_STATES_RE = re.compile(
    r"\b("
    r"andhra pradesh|arunachal pradesh|assam|bihar|chhattisgarh|"
    r"goa|gujarat|haryana|himachal pradesh|jharkhand|"
    r"karnataka|kerala|madhya pradesh|maharashtra|"
    r"manipur|meghalaya|mizoram|nagaland|"
    r"odisha|orissa|punjab|rajasthan|sikkim|"
    r"tamil nadu|telangana|tripura|"
    r"uttar pradesh|uttarakhand|uttaranchal|west bengal|"
    # Union Territories
    r"andaman|chandigarh|dadra|daman|diu|"
    r"delhi|nct|"
    r"jammu|kashmir|ladakh|lakshadweep|"
    r"pondicherry|puducherry|pondy"
    r")\b",
    re.I
)


# 4. Global-remote patterns — jobs with no location barrier are India-eligible
_GLOBAL_REMOTE_RE = re.compile(
    r"\b("
    r"global\s*remote|remote\s*[-,]?\s*(?:anywhere|worldwide|global|earth)|"
    r"anywhere\s*in\s*(?:the\s*)?world|"
    r"fully\s*remote\s*[-,]?\s*(?:worldwide|global|anywhere)|"
    r"remote\s*[-,]?\s*no\s*location|"
    r"location\s*[-:]?\s*anywhere|"
    r"location\s*[-:]?\s*global"
    r")\b", re.I
)

def is_india(loc):
    """Return True if `loc` contains any Indian location indicator OR is a global-remote
    listing (eligible for India feed since the company has no location barrier).

    Covers: India/Bharat keywords, 150+ city names (Tier 1-3 + legacy +
    abbreviations), all 28 states + 8 UTs, 80+ IT neighborhoods, 50+ tech
    parks / SEZs, and global-remote patterns ("Global Remote", "Remote, Anywhere", etc.).
    Uses word-boundary matching to avoid false positives (e.g. "Indiana" does NOT match).
    """
    for v in _loc_variants(loc):
        if _GLOBAL_REMOTE_RE.search(v):
            return True
        if _INDIA_KEYWORD_RE.search(v):
            return True
        if _CITY_RE.search(v):
            return True
        if _STATES_RE.search(v):
            return True
    return False


# ---------------------------------------------------------------------------
# Category rules (unchanged)
# ---------------------------------------------------------------------------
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
        "business intelligence", " bi ", "bi engineer", "data platform", "quantitative", "decision scientist",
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
        "ux researcher", "design system"]),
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
        " .net ", "node.js", "react developer", "salesforce developer", "sap ", "erp ", "game developer",
        "unity developer", "member of technical staff", " mts ", "platform developer"]),
]

# Clearly NON-tech roles -> drop even if a broad tech word appears (e.g. "Sales Engineer").
NON_TECH_RE = re.compile(
    r"\b(sales|business development|\bbd\b|marketing|\bseo\b|content writer|copywriter|social media|"
    r"human resource|\bhr\b|recruit(er|ment|ing)|talent acquisition|finance|account(ant|ing|s)|auditor|"
    r"\btax\b|legal|lawyer|paralegal|compliance|nurse|doctor|physician|pharmacist|teacher|tutor|faculty|"
    r"professor|lecturer|driver|delivery boy|warehouse|chef|cook|waiter|receptionist|front desk|telecaller|"
    r"call cent(er|re)|\bbpo\b|field sales|retail|cashier|housekeeping|security guard|security officer|"
    r"watchman|bouncer|electrician|plumber|"
    r"civil engineer|mechanical engineer|electrical engineer|chemical engineer|production engineer|site engineer|"
    r"mechatronics engineer|design engineer|aerospace engineer|automotive engineer|hardware engineer|"
    r"structural engineer|industrial engineer|process engineer|plant engineer|thermal engineer|"
    r"sales engineer|service engineer|interior design|jewellery|real estate|insurance|"
    r"relationship manager|branch manager|store manager|barista|beautician|counsell?or|dietitian|"
    r"success manager|customer success|technical success|client success|"
    r"construction manager|construction engineer|construction project)\b", re.I)

# Any of these = a tech/IT signal; keep (default to software) even if not in a specific bucket.
BROAD_TECH_RE = re.compile(
    r"(engineer|developer|software|programmer|coding|\bcode\b|technical|\bit\b|\bict\b|sysadmin|devops|\bsre\b|"
    r"backend|back.end|frontend|front.end|full.?stack|\bapi\b|database|\bsql\b|\bqa\b|\bsdet\b|automation|"
    r"\bml\b|machine learning|\bai\b|data scien|data engineer|analytics|cloud|kubernetes|docker|cyber|"
    r"infosec|security|platform|architect|blockchain|web3|firmware|embedded|salesforce|\bsap\b|\berp\b|\bux\b|\bui\b|"
    r"orchestrat|\bagent\b|\bllm\b|\bmodel\b)",
    re.I)

# word-bounded so "intern" doesn't match "internal"/"international", "entry" not "data entry", etc.
_FRESHER_RE = re.compile(r"\b(intern(ship)?|graduate|new[\s-]?grad|entry[\s-]?level|junior|jr|fresher|"
                         r"campus|apprentice|trainee|early[\s-]?career|0-[12])\b", re.I)
_SENIOR_RE = re.compile(r"\b(senior|sr|staff|principal|lead(?!-)|head\s+of|director|vp)\b", re.I)

# Recruiter/staffing shells to skip (company-name substrings). India ATS boards are
# heavy with these; they pad pipelines and rarely lead to real hires (see RESEARCH.md).
BLOCKLIST_NAME = ["consulting", "consultancy", "staffing", "recruitment", "recruiters", "manpower",
    "hr services", "hr solutions", "talent solutions", "outsourcing", "placement", "workforce",
    "resourcing", "global services", "squircle", "t-systems", "altisource", "necsws", "randstad",
    "adecco", "teamlease", "quess", "aptask", "collabera", "mindlance",
    # job aggregators / reposters (not real employers -- would duplicate feed + reposts):
    "jobgether", "remoterocketship", "crossover", "turing.com", "wellfound", "jobright"]

_CAT_CACHE = {}
CATEGORIES = [c for c, _ in CATEGORY_RULES]

def _norm(text):
    return re.sub(r"[^a-z0-9]", " ", (text or "").lower()).strip()

def _norm_keyword(kw):
    """Normalize a rule keyword like a title, but preserve any explicit leading/trailing
    word-boundary space the rule encodes (e.g. ' qa ', 'sap ', ' .net ') -- _norm strips
    it, so re-attach it. Keeps punctuation-embedded tokens (SAP-Developer, AI/ML) matchable
    while short tokens (.net -> net) stay boundary-safe (not matching 'cabinet'/'magnet')."""
    core = _norm(kw)
    if kw.startswith(" "):
        core = " " + core
    if kw.endswith(" "):
        core = core + " "
    return core

# Precompute normalized keywords once -- classify_category runs per job, so re-normalizing
# ~100 keywords every call is wasteful. Drops any keyword with no alphanumerics (would norm
# to "" and match everything).
_CATEGORY_RULES_NORM = [(cat, [_norm_keyword(k) for k in kws if _norm(k)])
                        for cat, kws in CATEGORY_RULES]

def classify_category(title, extra="", source_scoped=False):
    """Bucket a job into one of the 8 tech categories, or None to DROP (non-tech).
    Robust to emerging/unknown roles: an unrecognized title with any tech signal is
    KEPT (defaulted to software) rather than dropped -- only clearly non-tech drops.
      title        : job title
      extra        : department/description text to strengthen the signal
      source_scoped: True when the SOURCE already scoped to tech (e.g. Unstop's IT
                     category, JobSpy tech search) -> trust it, don't drop unknowns.
    """
    # Normalize the title (punctuation -> space) so "SAP-Developer", "AI/ML Engineer",
    # "ERP/CRM Specialist" match their space/boundary-encoded keywords.
    title_norm = " " + " ".join(_norm(title).split()) + " "
    for cat, kws in _CATEGORY_RULES_NORM:      # 1) specific tech bucket wins (checked first)
        if any(k in title_norm for k in kws):
            return cat
    blob = title_norm + " ".join(_norm(extra).split())
    if NON_TECH_RE.search(blob):               # 2) clearly non-tech -> drop
        return None
    if BROAD_TECH_RE.search(blob) or source_scoped:  # 3) tech signal / tech-scoped -> keep
        return "software engineering and development"
    return _llm_category(title, extra)         # 4) truly ambiguous -> optional LLM (else None)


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
            result = next((c for c in CATEGORIES if ans and (c in ans or ans in c)), None)
    except Exception:
        result = None
    _CAT_CACHE[key] = result
    return result

def guess_experience(title):
    t = title or ""
    if _FRESHER_RE.search(t):
        return "Entry-level"
    if _SENIOR_RE.search(t):
        return "Senior-level"
    m = re.search(r"(\d+)\s*\+?\s*(?:-\s*\d+)?\s*years", t.lower())
    if m:
        return f"{m.group(1)}+ years"
    return None  # unspecified -> scorer treats as match-all

def _is_blocked(company_name):
    n = (company_name or "").lower()
    return any(b in n for b in BLOCKLIST_NAME)
