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

# 5. Indeed's state-code form: "KA, IN", "TN, IN". Measured 2026-08-05 -- when Indeed has no
# city it writes the state and country as two-letter codes, and none of the patterns above match
# that, so is_india("KA, IN") was False. Nothing routes Indeed through this gate today, but ATS
# and Workday do use it, and a source that starts emitting this shape would have every job
# silently dropped as non-India.
#
# ONLY the paired form is matched, never a bare code. The city list deliberately dropped bare
# 2-3 letter tokens because they false-match foreign places ("Del Mar, CA"); requiring the ", IN"
# country suffix is what makes these safe.
_STATE_CODE_IN_RE = re.compile(
    r"\b(ap|ar|as|br|cg|ct|ga|gj|hr|hp|jh|ka|kl|mp|mh|mn|ml|mz|nl|od|or|pb|rj|sk|tn|tg|ts|tr|"
    r"up|uk|ut|wb|dl|ch|py|jk|la|an|dn|dd|ld)\s*,\s*in\b", re.I)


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
        if _STATE_CODE_IN_RE.search(v):
            return True
    return False


# ---------------------------------------------------------------------------
# Category rules (unchanged)
# ---------------------------------------------------------------------------
# ordered so specific categories win over generic "engineer"/"developer"
CATEGORY_RULES = [
    ("cybersecurity and infosec", ["security engineer", "infosec", "cybersecurity", "cyber security",
        "penetration", "appsec", "devsecops", "soc analyst", "threat", "vulnerability", "security analyst",
        "security architect", " iam ", " grc ", "red team", "blue team", "incident response", "malware",
        "cryptograph", "ethical hack", "pentest", "pen test", "security operations",
        # Measured on 4,255 live LinkedIn titles 2026-08-07. The list above is built from
        # engineer/analyst role words, so the security roles titled OFFICER or by tier fell
        # through it entirely: "Chief Information Security Officer", "Information Security
        # Officer", "SOC Specialist", "SOC L2 Sentinel", "SIEM Google Secops-Associate 2".
        # Two things deliberately NOT here, both because bucket keywords are read BEFORE the
        # non-tech veto: a bare "soc" (in this corpus SoC also means System-on-Chip, which is
        # silicon work) and a bare "security officer" (in India that is overwhelmingly a
        # security GUARD -- the existing audit suite pins it as manual labour). "information
        # security" covers both real cases, "Chief Information Security Officer" and
        # "Information Security Officer", without reaching the guard.
        "information security", "ciso", "siem", "secops",
        "soc specialist", "soc engineer", "soc l1", "soc l2", "security operations center"]),
    ("data science and ai", ["data scientist", "data science", "data engineer", "machine learning",
        "ml engineer",
        "applied scientist", "research scientist", "data analyst", "analytics engineer", "nlp",
        "computer vision", "deep learning", "ai engineer", "ai/ml", "ml/ai", "genai", "generative ai",
        " llm", "prompt engineer", "mlops", "ml ops", "ai researcher", "applied ai", "ai scientist",
        "business intelligence", " bi ", "bi engineer", "data platform", "quantitative", "decision scientist",
        "analytics", "big data",
        # Judgment call: "Business Analyst" is genuinely ambiguous (requirements work vs
        # analytics work). It currently falls through to software engineering, which is wrong
        # either way; filed here next to "data analyst"/"business intelligence" because the
        # analytics reading dominates for this feed's early-career audience. Move the string to
        # the product/project bucket if the delivered mix says otherwise.
        "business analyst"]),
    ("cloud, devops and infrastructure", ["devops", "sre", "site reliability", "cloud engineer",
        "cloud architect", "infrastructure", "platform engineer", "platform reliability", "kubernetes",
        "systems engineer", "network engineer", "reliability engineer", "observability", "terraform",
        "cloud native", "aws engineer", "azure engineer", "gcp engineer", "infra engineer"]),
    ("qa and testing", ["qa engineer", "quality assurance", "test engineer", "sdet", "automation test",
        "test automation", "qa automation", " qa ", "tester", "quality engineer", "quality analyst",
        "test analyst", "performance test", "sqa"]),
    # " ux " and " ui " carry a space on BOTH sides. With only a trailing space, the keyword was
    # a plain substring with a boundary on one side, so any word ENDING in those two letters
    # matched: measured 2026-08-14, every Linux job in the corpus was filed here -- "Linux System
    # Administrator", "Senior C++ Linux", "Embedded Linux Developer", "QNX / Linux Expert" -- and
    # so would "React Redux Developer" and anything named Flux. Bucket keywords are matched
    # before any veto, so nothing downstream could correct it. Both sides cost nothing: `_norm`
    # turns punctuation into a space and the title is wrapped in spaces, so "UX Designer",
    # "UI/UX Designer" and "Lead-UX" all still match.
    ("ui/ux and product design", [" ux ", " ui ", "ux/ui", "ui/ux", "product design", "ux designer",
        "ui designer", "user experience", "interaction design", "visual design", "product designer",
        "ux researcher", "design system"]),
    ("product and project management", ["product manager", "program manager", "project manager",
        "product owner", "scrum master", "technical program", "associate product", "apm", "product analyst",
        "delivery manager", "agile coach", "technical product",
        # "Sr Scrum lead" and "Senior Digital Delivery Lead, Scrum" were dropped because only the
        # exact phrase "scrum master" was listed. "scrum" names its own domain, so it is safe
        # ahead of the non-tech veto -- there is no non-technical role called scrum anything.
        "scrum"]),
    ("it support and administration", ["it support", "help desk", "helpdesk", "system administrator",
        "sysadmin", "it admin", "desktop support", "technical support engineer", "it technician",
        "it operations", "it executive", "it engineer", "network admin", "service desk", " noc ",
        # Indian boards title these "... Executive"/"... Associate" far more often than
        # "... Engineer", so the engineer-only keywords missed them and BROAD_TECH_RE then swept
        # them into software engineering on the strength of the word "technical" alone.
        # Each of these has to NAME the technical domain. A bare "support executive" was tried
        # and had to be reverted: bucket keywords are matched BEFORE the non-tech veto, so it
        # captured "Customer Support Executive" and filed a call-centre role under IT support --
        # beating the "customer support" drop rule sitting right there in NON_TECH_RE.
        "technical support", "application support", "production support",
        "desktop engineer", "l1 support", "l2 support",
        # Database and legacy-platform administration. "DBA Consultant" and "Mainframe Storage
        # Administration" matched nothing at all: "database" was in BROAD_TECH_RE but the
        # abbreviation was not, and no bucket named the role at all.
        "dba", "database administrator", "database admin", "storage administration"]),
    ("software engineering and development", ["software engineer", "software developer", "sde", "swe",
        # Measured on live Indeed titles 2026-08-05. Each of these fell through step 1 and then
        # got dropped by a stray word in its description: "Jr. Software Dev Engineer",
        # "Engineer I Software Development", "Technical Lead, Software Development",
        # "Senior Applications developer", "Tech Lead-Java", "PHP Developer", "Zoho Developer".
        # Every one still NAMES its domain -- a bare "software" would capture "Software Sales
        # Executive", which is the mistake "support executive" already taught us.
        "software dev", "software development", "dev engineer", "development engineer",
        "applications developer", "applications engineer", "application engineer",
        "tech lead", "technical lead", "php developer", "flutter developer", "zoho developer",
        "wordpress developer", "dotnet developer", "angular developer", "node developer",
        "mern stack", "mean stack", "ios developer", "mobile developer", "sdet engineer",
        "backend", "back end", "frontend", "front end", "full stack", "fullstack", "full-stack",
        "android", " ios ", "mobile engineer", "web developer", "web development", "api engineer",
        "software architect", "solution architect", "solutions engineer", "developer advocate",
        "application developer", "integration engineer", "automation engineer", "embedded", "firmware",
        "blockchain", "solidity", "web3", "golang", "rust developer", "python developer", "java developer",
        " .net ", "node.js", "react developer", "salesforce developer", " sap ", " erp ", "game developer",
        "unity developer", "member of technical staff", " mts ", "platform developer"]),
]

# Clearly NON-tech roles -> drop even if a broad tech word appears (e.g. "Sales Engineer").
# Checked BEFORE the bucket match, which is the whole point of it existing separately.
#
# The normal veto (NON_TECH_RE) runs at step 2, after a category keyword in the title has already
# won at step 1 -- so "HVAC Application Engineer" was kept because `application engineer` is a
# bucket keyword, and "quality engineer electroplating" because `quality engineer` is. The veto
# never got a turn. Reordering the whole function would let every soft non-tech word outrank a
# genuine tech title, which is the failure the step-1-first design was built to avoid.
#
# So this list is deliberately TINY and holds one kind of word: a trade term with no software
# reading whatsoever. Nothing here can appear in a real software title, which is why it is safe
# to let it beat a bucket. If a term is even slightly dual-use it belongs in NON_TECH_RE instead
# -- that is where "pharma" and "biotech" would go if we ever added them, and why we have not.
HARD_NON_TECH_RE = re.compile(
    r"\b(hvac|electroplating|injection mold(ing)?|injection mould(ing)?|tool and die|"
    r"foundry|forging|sheet metal|quantity survey(or|ing)?|draughts(man|men)|draftsman|"
    r"highway|piping)\b", re.I)

NON_TECH_RE = re.compile(
    r"\b(sales|business development|\bbd\b|marketing|\bseo\b|content writer|copywriter|social media|"
    r"human resource|\bhr\b|recruit(er|ment|ing)|talent acquisition|finance|account(ant|ing|s)|auditor|"
    r"\btax\b|legal|lawyer|paralegal|compliance|nurse|doctor|physician|pharmacist|teacher|tutor|faculty|"
    r"professor|lecturer|driver|delivery boy|warehouse|chef|cook|waiter|receptionist|front desk|telecaller|"
    r"call cent(er|re)|\bbpo\b|field sales|retail|cashier|housekeeping|security guard|security officer|"
    r"watchman|bouncer|electrician|plumber|"
    # `engineer(ing)?`, not `engineer`. The alternation sits inside \b(...)\b, so "mechanical
    # engineer" could not match "Mechanical ENGINEERING Professional" -- the trailing \b fails
    # between "engineer" and "ing". Every one of these disciplines was reachable that way, and
    # live Naukri rows walked straight through the gap.
    r"civil engineer(ing)?|mechanical engineer(ing)?|electrical engineer(ing)?|"
    r"chemical engineer(ing)?|production engineer(ing)?|site engineer(ing)?|"
    r"mechatronics engineer(ing)?|design engineer(ing)?|aerospace engineer(ing)?|"
    r"automotive engineer(ing)?|hardware engineer(ing)?|structural engineer(ing)?|"
    r"industrial engineer(ing)?|process engineer(ing)?|plant engineer(ing)?|"
    r"thermal engineer(ing)?|sales engineer(ing)?|service engineer(ing)?|"
    # Disciplines Naukri files under "Engineering - Software & QA" that are not software at all.
    # Measured 2026-08-08 against a keyword-less city feed: these were the only jobs our matrix
    # "missed", and every one was this classifier keeping a job it should have dropped --
    # "Assistant Highway Engineer", "Estimation and Planning Engineer" at a property developer,
    # "Graduate Engineer" at a construction firm, "Senior Engineer- Injection Mold Design".
    #
    # Each term here has NO software reading, which is the bar for adding one. Deliberately NOT
    # added: bare "pharma", "biotech" or "project engineer" -- a real "Software Engineer, Pharma"
    # exists and a bare veto on the domain would drop it.
    r"environmental engineer(ing)?|biomedical engineer(ing)?|marine engineer(ing)?|"
    r"petroleum engineer(ing)?|mining engineer(ing)?|agricultur(e|al) engineer(ing)?|"
    r"\bhighway\b|\bhvac\b|\bpiping\b|electroplating|injection mold(ing)?|injection mould(ing)?|"
    r"tool and die|sheet metal|foundry|forging|\bcasting\b|"
    r"quantity survey(or|ing)?|estimation engineer|cost estimation|estimation and planning|"
    r"billing engineer|site supervisor|site coordinator|\bmechanical\b|"
    r"safety engineer|fire safety|\behs\b|"
    r"interior design|jewellery|real estate|insurance|"
    r"relationship manager|branch manager|store manager|barista|beautician|counsell?or|dietitian|"
    # "Account Manager" is a sales role. It has to be named here because BROAD_TECH_RE now knows
    # technology names, and titles like "Account Manager - TSG, ITS, AWS India" would otherwise
    # be kept on the strength of the word AWS. The existing "account(ant|ing|s)" misses the
    # singular "account manager".
    r"account manager|key account|account executive|account director|"
    r"success manager|customer success|technical success|client success|"
    r"construction manager|construction engineer|construction project|"
    # Shop-floor / phone-sales vocabulary seen on the live Unstop feed, whose `extra` carries a
    # workfunction like "Production and Manufacturing Engineer". None of these matched, so
    # BROAD_TECH_RE saw the bare word "engineer" in that text and kept a fabrication supervisor
    # as a software engineering role. "telecaller" also failed to match "telecalling".
    r"manufacturing|fabrication|welding|machinist|\bcnc\b|tele\s?calling|"
    r"inside sales|b2b sales|b2c sales|client servicing|customer support|"
    # Mechanical / civil CAD tooling. These names have no software-engineering reading, and they
    # are the only reliable tell on a campus-hiring title like "Graduate Engineer Trainee", which
    # carries no domain word of its own -- BROAD_TECH_RE sees the bare "engineer" and keeps it as
    # a software role. The skills list is what actually says which kind of engineer.
    r"autocad|solidworks|catia|\bansys\b|staad|\brevit\b)\b", re.I)

# Any of these = a tech/IT signal; keep (default to software) even if not in a specific bucket.
BROAD_TECH_RE = re.compile(
    r"(engineer|developer|software|programmer|coding|\bcode\b|technical|\bit\b|\bict\b|sysadmin|devops|\bsre\b|"
    r"backend|back.end|frontend|front.end|full.?stack|\bapi\b|database|\bsql\b|\bqa\b|\bsdet\b|automation|"
    r"\bml\b|machine learning|\bai\b|data scien|data engineer|analytics|cloud|kubernetes|docker|cyber|"
    r"infosec|security|platform|architect|blockchain|web3|firmware|embedded|salesforce|\bsap\b|\berp\b|\bux\b|\bui\b|"
    r"orchestrat|\bagent\b|\bllm\b|\bmodel\b|"
    # Silicon / hardware / robotics. These roles are the campus-hiring bread and butter of the
    # niche tier, and none of this vocabulary appeared anywhere in the rules: "VLSI Design Intern"
    # with skills "verilog rtl asic" matched no bucket, no non-tech pattern and no broad signal,
    # so it fell to the (default-off) LLM branch and was DROPPED. The niche adapter's own
    # docstring claims the classifier keeps VLSI on its merits -- this is what makes that true.
    # NB: no "\basic\b" (would match the English word "basic") and no "mechatronic"
    # (NON_TECH_RE deliberately drops "mechatronics engineer" -- don't fight that here).
    r"\bvlsi\b|verilog|\bvhdl\b|\brtl\b|\bfpga\b|semiconductor|robotic|\biot\b|"
    # Technology NAMES. Measured on live Indeed titles 2026-08-05: the words above are all
    # role words ("engineer", "developer", "technical"), so a title that names only its stack
    # matched nothing and was dropped -- "Java Lead", "Consultant - ServiceNow", "Oracle App
    # DBA", "Workday Integration Specialist", "GeoSpatial Lead DotNet", "Module Lead - Data
    # Bricks". This is a KEEP signal read at step 4, after the non-tech veto, so a finance or
    # sales role that happens to mention Oracle is already gone before it is consulted.
    r"\bjava\b|\bpython\b|javascript|typescript|\breact\b|angular|\bvue\b|node\.?js|"
    r"\bphp\b|\bruby\b|rails|golang|kotlin|swift|flutter|scala|\bdart\b|"
    r"spring boot|django|flask|laravel|\.net\b|dotnet|"
    r"\baws\b|azure|\bgcp\b|oracle|mysql|postgres|mongodb|redis|kafka|hadoop|databricks|"
    r"data bricks|snowflake|teradata|informatica|\betl\b|tableau|power ?bi|"
    r"linux|unix|vmware|citrix|cisco|servicenow|sharepoint|sailpoint|peoplesoft|"
    r"shopify|magento|wordpress|webflow|\bzoho\b|abap|\bhana\b|workday|"
    # Legacy enterprise stack, measured on 4,255 live LinkedIn titles 2026-08-07. India carries
    # a lot of mainframe maintenance work (TCS/Infosys/Cognizant hire heavily for it), and these
    # titles name ONLY the platform: "AS400_COBOL", "AS400", "Sr Software Engineer - Iseries".
    r"\bcobol\b|\bas400\b|as/400|iseries|mainframe|\bjcl\b|\bdb2\b|"
    r"selenium|cypress|appium|\bjunit\b|\btesting\b|\btester\b)",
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

# Keyed by job title, in a process that runs for months (measured uptime: 214 days) and sees
# tens of thousands of distinct titles. Unbounded, this is a slow leak on a 957 MB box that is
# already swapping. Bounded FIFO instead: the cache exists to collapse the same title repeating
# within a tick, which a bounded window serves just as well.
_CAT_CACHE = {}
_CAT_CACHE_MAX = 5000
CATEGORIES = [c for c, _ in CATEGORY_RULES]


def _cat_cache_put(key, value):
    """Store a classification, evicting the oldest entries once the cache is full."""
    if len(_CAT_CACHE) >= _CAT_CACHE_MAX:
        # dicts preserve insertion order, so the first keys are the oldest. Drop a batch
        # rather than one at a time so this is amortised, not a cost on every insert.
        for stale in list(_CAT_CACHE)[:_CAT_CACHE_MAX // 10]:
            _CAT_CACHE.pop(stale, None)
    _CAT_CACHE[key] = value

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

def classify_category(title, extra="", source_scoped=False, extra_is_prose=False):
    """Bucket a job into one of the 8 tech categories, or None to DROP (non-tech).
    Robust to emerging/unknown roles: an unrecognized title with any tech signal is
    KEPT (defaulted to software) rather than dropped -- only clearly non-tech drops.
      title        : job title
      extra        : department/description text to strengthen the signal
      source_scoped: True when the SOURCE already scoped to tech (e.g. Unstop's IT
                     category, JobSpy tech search) -> trust it, don't drop unknowns.
      extra_is_prose: True when `extra` is free-text job-description prose rather than a
                     structured field. This changes how much `extra` is trusted -- see below.

    **Why `extra_is_prose` exists.** The two kinds of `extra` are not comparable evidence.
    Unstop and Internshala give a short STRUCTURED field (a work-function, a skills list); a
    non-tech word there genuinely describes the job, which is why it is allowed to veto. Indeed
    and LinkedIn give 400 characters of free PROSE, where the same words appear incidentally.

    Measured on 2,879 live Indeed jobs 2026-08-05: treating prose like a structured field
    dropped 80 real tech jobs. "Jr. Software Dev Engineer" was dropped because its description
    said *compliance*; "PHP Developer" because it said *sales*; "Software Development Manager"
    because it said *retail*. Prose also mis-filed 113 jobs into the wrong bucket -- "Engineer
    III, Software" became QA because the description mentioned testing.
    """
    # Normalize the title (punctuation -> space) so "SAP-Developer", "AI/ML Engineer",
    # "ERP/CRM Specialist" match their space/boundary-encoded keywords. `extra` is wrapped in
    # the same leading/trailing space so boundary-encoded keywords (" qa ", " sap ") can match
    # at its very start or end too.
    title_norm = " " + " ".join(_norm(title).split()) + " "
    extra_norm = " " + " ".join(_norm(extra).split()) + " "
    if HARD_NON_TECH_RE.search(title_norm):    # 0) a trade word no software job can carry
        return None
    for cat, kws in _CATEGORY_RULES_NORM:      # 1) specific tech bucket in the TITLE wins
        if any(k in title_norm for k in kws):
            return cat
    blob = title_norm + extra_norm
    if extra_is_prose:
        # 2p) The title's own veto always applies. The PROSE may only veto a title that carries
        # no technical signal of its own -- otherwise one incidental word ("compliance", "retail")
        # in a long description outranks a title that plainly says "Software Dev Engineer".
        if NON_TECH_RE.search(title_norm) or (
                not BROAD_TECH_RE.search(title_norm) and NON_TECH_RE.search(extra_norm)):
            return None
    elif NON_TECH_RE.search(blob):             # 2) clearly non-tech -> drop
        return None
    # 3) No bucket in the title, but the title wasn't disqualifying either -- so try the SAME
    # rules over the source's own skill / work-function text. This is what `extra` was added for:
    # it used to feed only the keep-or-drop decision (steps 2 and 4) and never influenced WHICH
    # bucket a job landed in, so every job with a vague title ("Associate Engineer", "Graduate
    # Engineer Trainee") fell through to the software-engineering default no matter what the
    # source said it was. Deliberately AFTER the non-tech drop: Unstop's `extra` is a candidate-
    # facing skill blob, and a sales role there can list "C, C++, JAVA, PYTHON" without being a
    # tech job -- the workfunction ("Sales") has to get its veto in first.
    #
    # For PROSE this is allowed only when the title says nothing technical at all. A structured
    # skills field naming "machine learning" says what the job IS; a description mentioning it in
    # passing does not, and measured it moved "Senior Applications developer" to UI/UX and
    # "Engineer III, Software" to QA on the strength of one word. When the title carries a tech
    # signal that signal wins and step 4 defaults it to software -- wrong-but-kept in the largest
    # bucket, rather than confidently filed under the wrong one. A title with NO tech signal has
    # nothing to lose, so prose is still the best evidence available there.
    if not extra_is_prose or not BROAD_TECH_RE.search(title_norm):
        for cat, kws in _CATEGORY_RULES_NORM:
            if any(k in extra_norm for k in kws):
                return cat
    if BROAD_TECH_RE.search(blob) or source_scoped:  # 4) tech signal / tech-scoped -> keep
        return "software engineering and development"
    return _llm_category(title, extra)         # 5) truly ambiguous -> optional LLM (else None)


# Seconds for ONE classification call. The SDK default is 600 s with 2 retries -- up to 30
# MINUTES for a single job title, on a blocking-pool thread, inside the pipeline's per-row loop.
# That is one config flag away from wedging a worker for half an hour. A title classification is
# worth a few seconds and no more: the call is fail-open, so a timeout simply means the row
# falls through to `None` exactly as it does today with the flag off.
_LLM_TIMEOUT_S = 8.0
_LLM_MAX_RETRIES = 1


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
            client = OpenAI(base_url="https://api.groq.com/openai/v1", api_key=gk,
                            timeout=_LLM_TIMEOUT_S, max_retries=_LLM_MAX_RETRIES)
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
    _cat_cache_put(key, result)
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
