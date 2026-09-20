"""India / experience / staffing intelligence.

Four things, none of them categories:

  * `is_india(loc)`   -- the LOCATION GATE. The only filter the adapters still apply before
                         the pipeline, and the reason a US-heavy Greenhouse board costs us
                         nothing. Also `is_foreign`, its stricter counterpart for boards where
                         a bare "Remote" should not be read as India.
  * `guess_experience(title)` -- the weakest experience signal there is, used only when a
                         source gave us nothing structured.
  * `_is_blocked(company)`    -- recruiter / staffing-shell LABEL (never a drop; see
                         JobSchema.staffing_shell), with an allowlist in front of it so the
                         Indian IT majors are not caught by the word "consultancy".

The job CATEGORY CLASSIFIER used to be the bulk of this module and was deleted on 2026-09-04.
See the banner further down for what went and why.
"""
import re
import unicodedata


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
    # -- Added 2026-08-27. Tested against a 254-name list of India's larger cities and IT
    # districts: 107 of them (42%) were NOT recognised. On ATS and Workday the gate runs at
    # FETCH time, so every one of those is a job dropped before it is stored -- a recall loss
    # with no counter, no log line and nothing in the corpus to notice it by. Longer names
    # first, as above, so alternation cannot match a shorter prefix.
    r"pimpri[\s-]*chinchwad|greater noida|gautam budh nagar|gautam buddha nagar|"
    r"navi mumbai|new town kolkata|"
    r"visakhapatnam|vizianagaram|vijayanagaram|"
    r"tiruchirappalli|thoothukudi|tuticorin|nagercoil|dindigul|tiruppur|tirupur|"
    r"pallavaram|tambaram|avadi|sriperumbudur|oragadam|"
    r"shivamogga|shimoga|tumakuru|tumkur|davanagere|davangere|raichur|bidar|bijapur|"
    r"vijayapura|bellary|ballari|hospet|hosapete|hosur|"
    r"gandhinagar|gandhidham|junagadh|bhuj|mundra|vapi|sanand|nadiad|morbi|mehsana|"
    r"kota|bhilwara|pali|sikar|bharatpur|"
    r"ratlam|dewas|satna|rewa|singrauli|burhanpur|"
    r"ahmednagar|ahilyanagar|jalgaon|jalna|dhule|akola|chandrapur|ichalkaranji|"
    r"malegaon|ulhasnagar|ambernath|badlapur|panvel|kalyan|dombivli|"
    r"korba|rourkela|raurkela|berhampur|brahmapur|balasore|"
    r"khammam|ramagundam|mancherial|siddipet|"
    r"chittoor|eluru|ongole|machilipatnam|srikakulam|"
    r"firozabad|hapur|rampur|sambhal|mau|mirzapur|etawah|farrukhabad|bulandshahr|"
    r"muzaffarnagar|shahjahanpur|amroha|budaun|"
    r"kharagpur|barasat|naihati|panihati|kamarhati|bhatpara|uluberia|maheshtala|"
    r"bidhannagar|salt lake city|rajpur sonarpur|baranagar|"
    r"begusarai|purnia|katihar|darbhanga|arrah|munger|bihar sharif|"
    r"bathinda|hoshiarpur|zirakpur|kharar|"
    r"bhiwani|yamunanagar|kaithal|rewari|manesar|"
    r"agartala|aizawl|imphal|shillong|kohima|itanagar|gangtok|dimapur|silchar|dibrugarh|"
    r"jorhat|tezpur|"
    r"nanakramguda|financial district|kokapet|nallagandla|tellapur|narsingi|"
    r"electronic city phase|bommanahalli|hoskote|attibele|jigani|"
    r"chakan|talegaon|ranjangaon|shirwal|"
    r"sitapura|manesar imt|"
    r"jodhpur|bhagalpur|parbhani|murwara|bawal|pipavav|pydibimavaram|"
    # More real places seen in the live corpus and rejected by the gate.
    r"shimla|neemrana|modinagar|rajpura|khambhat|amreli|kandla|bharuch|ankleshwar|anklesvar|"
    r"paradeep|paradip|jharsuguda|krishnagiri|shoolagiri|baddi|mira bhayandar|fatehabad|"
    r"khavda|abrama|dahej|halol|sricity|sri city|oragadam|kancheepuram|kanchipuram|ernakulam|hassan|daund|bicholim|ratnagiri|sangrur|nalagarh|pithampur|"
    r"tiruvallur|thiruvallur|ranipet|cuddalore|karur|namakkal|"
    # Deliberately NOT added, and this is the same rule the airport codes were removed under:
    # bally, mango, loni, rajpur, kirari, nangloi, karawal nagar, gopalpur, kulti, ozhukarai.
    # Each is a real Indian place AND an ordinary word or a fragment of one, so as a \b-bounded
    # token it would let foreign and nonsense locations through. This gate is the hard one --
    # a false positive puts a non-India job in an India feed, which is worse than the handful
    # of postings these towns produce.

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


def _legacy_is_india(loc):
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
# is_foreign(loc) — the NEGATIVE test, for the India-native sources
# ---------------------------------------------------------------------------
# `is_india` is a positive gate and the global adapters (ATS/Workday) apply it at fetch. The
# India-native sources deliberately do NOT get that gate, because for them a bare "Remote" means
# India-remote and re-filtering would discard real jobs. The cost of that exemption, measured
# 2026-08-27: ~60 live rows advertising work in Germany, Oman, Dubai, Malaysia, Qatar, Saudi
# Arabia, Canada, Singapore, Nigeria, Uganda, Japan and Australia -- Naukri genuinely carries
# overseas postings for Indian candidates, and 189 of the 224 non-India rows were delivered.
#
# This is the other half of the pair and it is safe to apply anywhere, because it only fires on
# a location that NAMES a foreign country or capital and carries no India marker at all. It can
# therefore never drop an India job: `is_india` is consulted first and wins.
#
# Deliberately absent: bare "us", "georgia", "jordan", "turkey", "chad", "mali", "niger" and any
# other country name that is also an ordinary word, a person's name or a US state -- the same
# rule that keeps `bally` and `mango` out of the city list.
_FOREIGN_RE = re.compile(
    r"\b("
    r"usa|u\.s\.a|united states|america|canada|toronto|vancouver|"
    r"uk\b|u\.k|united kingdom|england|scotland|london|manchester|ireland|dublin|"
    r"germany|deutschland|berlin|munich|frankfurt|france|paris|netherlands|amsterdam|"
    r"belgium|brussels|spain|madrid|barcelona|italy|milan|rome|switzerland|zurich|"
    r"sweden|stockholm|norway|oslo|denmark|copenhagen|finland|helsinki|"
    r"poland|warsaw|krakow|portugal|lisbon|austria|vienna|czech|prague|romania|bucharest|"
    r"dubai|abu dhabi|sharjah|united arab emirates|\buae\b|"
    r"qatar|doha|saudi arabia|riyadh|jeddah|dammam|oman|muscat|kuwait|bahrain|manama|"
    r"singapore|malaysia|kuala lumpur|indonesia|jakarta|philippines|manila|"
    r"vietnam|hanoi|thailand|bangkok|japan|tokyo|osaka|china|shanghai|beijing|"
    r"hong kong|south korea|seoul|taiwan|taipei|"
    r"australia|sydney|melbourne|brisbane|perth|new zealand|auckland|"
    r"nigeria|lagos|kenya|nairobi|uganda|kampala|tanzania|ghana|accra|"
    r"south africa|johannesburg|egypt|cairo|morocco|israel|tel aviv|"
    r"mexico|brazil|sao paulo|argentina|colombia|chile|peru|"
    r"sri lanka|colombo|bangladesh|dhaka|nepal|kathmandu|pakistan|karachi|lahore|"
    r"maldives|mauritius|fiji|bhutan|myanmar|yangon|"
    r"east africa|middle east|\bemea\b|\bapac\b|\bnorth america\b|latam"
    r")\b", re.I)


def _legacy_is_foreign(loc):
    """True when a location explicitly names a place outside India.

    `is_india` wins: a string carrying both ("Bangalore, Singapore", "India / UK") is an India
    job with a second office, not a foreign posting.
    """
    if not (loc or "").strip():
        return False
    if _legacy_is_india(loc):
        return False
    return any(_FOREIGN_RE.search(v) for v in _loc_variants(loc))


def is_india(loc):
    """Compatibility Boolean over the authoritative tri-state location contract."""
    from src.pipeline.location_contract import parse_location
    return parse_location(loc).india_eligibility == "eligible"


def is_foreign(loc):
    """Compatibility negative verdict; unknown is deliberately not foreign."""
    from src.pipeline.location_contract import parse_location
    return parse_location(loc).india_eligibility == "ineligible"



# ---------------------------------------------------------------------------
# Title heuristics + the staffing-shell blocklist
# ---------------------------------------------------------------------------
#
# THE CATEGORY CLASSIFIER USED TO LIVE HERE and was deleted on 2026-09-04, along with
# CATEGORY_RULES, NON_TECH_RE, HARD_NON_TECH_RE, BROAD_TECH_RE, TECH_NAME_RE,
# WEAK_BUCKET_KEYWORDS, the bucket cache and the optional Groq tie-breaker -- roughly 760
# lines whose only job was to file a title into one of eight tech buckets, or drop it.
#
# It was dropping 41% of everything that reached it -- ~2,954 jobs a day, and real ones:
# sales, HR, finance, civil and mechanical engineering. On ATS boards, which post every role a
# company hires for, it rejected 58% of the India roles it saw. The bot now targets on the
# user's ideal-role vector, so an eight-bucket filter upstream of a 384-dimensional one was the
# blunt instrument overruling the sharp one. Worse, `category` was also part of the text we
# embedded, so a misfiled row -- 'Inventory Manager' filed as software engineering -- had that
# mistake written into its vector twice.
#
# What survives is what was never about categories: `is_india` (the location gate),
# `is_foreign`, `guess_experience`, and `_is_blocked`.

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

# Employers whose legal name CONTAINS a blocklist word but which are the opposite of a staffing
# shell -- they are among the largest direct tech employers in India.
#
# Measured 2026-08-27 on 39,242 live jobs: `_is_blocked` flagged 2,272 rows (5.8%), and the
# single biggest hit was **Tata Consultancy Services with 708 jobs**, caught on the substring
# "consultancy". T-Systems (Deutsche Telekom's IT arm) and Dentsu Global Services (Dentsu's own
# captive centre) were caught the same way. A candidate competes to get into TCS; marking its
# postings as pipeline padding is exactly backwards.
#
# An allowlist rather than a cleverer pattern, because there is no structural difference between
# "Tata Consultancy Services" and "Sarthee Consultancy" -- only knowing which is which. Checked
# FIRST, so one entry here settles every posting from that employer. Extend it freely; a wrong
# entry costs one company's shell postings being unmarked, which is the cheap direction.
EMPLOYER_ALLOWLIST = [
    # measured in the live corpus, caught on consultancy / consulting / global services
    "tata consultancy", "t-systems", "tsystems", "dentsu",
    # the Indian IT majors and the global consultancies, all of which hire directly at volume
    "accenture", "infosys", "wipro", "cognizant", "capgemini", "hcl", "tech mahindra",
    "ltimindtree", "l&t technology", "mphasis", "mindtree", "persistent systems", "zensar",
    "birlasoft", "coforge", "hexaware", "virtusa", "unisys", "atos", "dxc",
    "deloitte", "pricewaterhouse", "pwc", "ernst & young", "kpmg", "mckinsey",
    "bain & company", "boston consulting", "zs associates", "thoughtworks",
    "genpact", "wns global", "ibm", "oracle", "sap ", "nttdata", "ntt data",
]


def _is_allowlisted_employer(name_low):
    return any(a in name_low for a in EMPLOYER_ALLOWLIST)


def _is_blocked(company_name):
    """True when the company name looks like a recruiter / staffing shell rather than the
    employer. A LABEL only -- the job still ingests and delivers; see JobSchema.staffing_shell."""
    n = (company_name or "").lower()
    if _is_allowlisted_employer(n):
        return False
    return any(b in n for b in BLOCKLIST_NAME)
