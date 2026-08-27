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


def is_foreign(loc):
    """True when a location explicitly names a place outside India.

    `is_india` wins: a string carrying both ("Bangalore, Singapore", "India / UK") is an India
    job with a second office, not a foreign posting.
    """
    if not (loc or "").strip():
        return False
    if is_india(loc):
        return False
    return any(_FOREIGN_RE.search(v) for v in _loc_variants(loc))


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
        "soc specialist", "soc engineer", "soc l1", "soc l2", "security operations center",
        # Identity/SIEM product names. Each one only ever appears on a security posting, and
        # none of them was in any list -- "SailPoint Developer", "Senior Engineer, Identity and
        # Access Management" and "SAP Security Consultant" all read as software engineering.
        "sailpoint", " okta", "sap security", "security consultant", "qradar", "crowdstrike",
        "identity and access", "identity access", "cyber defense", "cyber defence"]),
    # QA is read BEFORE the technology-heavy buckets, and that ordering is the rule. A testing
    # ROLE word says what the person does; a technology name only says what they do it with.
    # Measured 2026-08-27 on 39,242 live titles: with data-science read first, "Gen AI Test
    # Engineer", "Senior LLM/Gen AI Test Engineer", "Data QA - Snowflake", "Software Test
    # Engineer (ETL tester - python, pyspark)" and "Walk-in || QA Engineer AWS (Terraform)" all
    # landed in data-science or cloud. 61 titles, every one a tester.
    ("qa and testing", ["qa engineer", "quality assurance", "test engineer", "sdet", "automation test",
        "test automation", "qa automation", " qa ", "tester", "quality engineer", "quality analyst",
        "test analyst", "performance test", "sqa",
        # Indian boards title these "... Testing" far more often than "... Test".
        "testing lead", "testing engineer", "software testing", "test lead", "testing analyst",
        "selenium", "cypress", "appium", "playwright"]),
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
        "business analyst",
        # `\bmodel\b` was removed from BROAD_TECH_RE (it read as ordinary English -- "Central
        # Model School", "Model Risk Management"). The data work it was there for is named here
        # instead, and in the RIGHT bucket: "Data Modeler - Azure Databricks" used to default to
        # software engineering.
        #
        # Deliberately NOT here: "agentic" and "ai agent". Measured 2026-08-27, adding them
        # re-bucketed 165 live jobs, because "Agentic AI" is a buzzword appended to titles whose
        # real domain is something else -- "Senior ServiceNow Developer - Agentic AI", "Senior
        # DevOps Engineer - Python Full Stack & Agentic Apps", "Selenium Tester - Agentic AI".
        # Bucket rules are read in order, so a keyword here outranks devops, QA and software.
        # They stay in BROAD_TECH_RE, where they keep the job without claiming its domain.
        "data model", "ml model", "model deployment",
        # The data-PLATFORM vocabulary. Measured 2026-08-27: 662 live jobs naming these tools
        # sat in the software bucket, because the list above is built from ROLE words ("data
        # scientist", "data engineer") and none of these titles uses one -- "Data Architect",
        # "Snowflake Developer", "Azure Databricks Developer", "Tableau Developer", "ETL
        # Developer", "Pyspark Developer", "Talend Developer", "Teradata Developer".
        "data architect", "data modeler", "data modelling", "data modeling", "data warehouse",
        "data warehousing", "data lake", "data ops", "dataops", "data migration",
        "data steward", "data governance", "data pipeline",
        "snowflake", "databricks", "teradata", "informatica", "talend", "datastage",
        "ab initio", "pyspark", "hadoop", "cloudera", "bigquery", "redshift",
        "microstrategy", " qlik", "looker", "cognos", "tableau", "power bi", "powerbi",
        "airflow", " dbt ", "reporting analyst", "reporting developer",
        # `etl` has to name the BUILD role. A bare " etl " took "ETL Tester" and "ETL QA
        # Testing" away from QA, which is where a tester belongs whatever the stack is.
        "etl developer", "etl engineer", "etl architect", "etl lead", "etl consultant",
        # NOT here: "data quality". It collides with the QA bucket's `quality engineer` /
        # `quality analyst`, and "Data Quality Analyst" has always read as QA.
        ]),
    ("cloud, devops and infrastructure", ["devops", "sre", "site reliability", "cloud engineer",
        "cloud architect", "infrastructure", "platform engineer", "platform reliability", "kubernetes",
        "systems engineer", "network engineer", "reliability engineer", "observability", "terraform",
        "cloud native", "aws engineer", "azure engineer", "gcp engineer", "infra engineer",
        # Measured 2026-08-27: "System Engineer" (SINGULAR) matched nothing -- only the plural
        # "systems engineer" was listed -- and 27 live rows fell through to the software
        # default. The rest name infrastructure platforms that no other bucket claims.
        "system engineer", "systems administrator", "linux admin", "linux engineer",
        "unix admin", "cloud admin", "azure admin", "aws admin", "vmware", "citrix",
        "openshift", "ansible", "cloud support", "cloud operations", "cloud migration",
        "infra architect", "infrastructure architect"]),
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
        "ux researcher", "design system",
        # "User Interface Designer" named neither " ui " (no standalone token) nor "ui designer"
        # (not adjacent), so it matched no bucket AND no broad signal -- it survived only when
        # its description happened to carry one. 4 live rows, all real UI roles.
        "user interface"]),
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
    # ---- Added 2026-08-27 from a 10-day production audit of 39,242 stored jobs. Every term
    # below was lifted from a title the rules KEPT and delivered. Same bar as the rest of this
    # list: no software reading whatsoever.
    #
    # (a) Non-software engineering disciplines. These arrive as a bare "<word> Engineer" title
    # carrying no domain word the list already knew, so BROAD_TECH_RE saw "engineer" and filed
    # them as software: "Quality Control Engineer" (UltraTech Cement), "Maintenance Engineer",
    # "Planning Engineer" (Caterpillar), "Purchase Engineer", "Proposal Engineer" (Veolia),
    # "Tool Room Engineer", "Senior Engineer - PHE(MEP)", "Cctv Installation Engineer".
    #
    # NOTE the suffixes. This whole expression is one `\b(...)\b`, so the trailing boundary
    # applies to EVERY alternative -- the same trap the `engineer(ing)?` block below was
    # written for. Without `s?` / `\w*` these silently fail on the inflected form, which is the
    # form the boards actually use: "Production or Maintenance ENGINEERS", "AI Video EDITOR",
    # "Graphic DESIGNER", "RADIOLOGIST".
    r"maintenance engineers?|quality control engineers?|\bqc engineers?\b|"
    r"\bqa\s*/\s*qc\b|\bqa\s*&\s*qc\b|"
    r"purchase engineers?|procurement engineers?|proposal engineers?|planning engineers?|"
    r"commissioning engineers?|\binstrumentation\b|calibration engineers?|"
    r"electronics engineers?|tool ?room|supplier quality|"
    # Bare discipline words. `civil engineer(ing)?` and `structural engineer(ing)?` already sit
    # in the block below, but they need the two words adjacent, and the live corpus writes
    # "Project Manager (Civil)", "Senior Engineer (Civil)", "Team Member - Engineering (Civil)",
    # "Lead Engineer(Structural Analysis)". Neither word has a software reading on its own.
    r"\bcivil\b|\bstructural\b|metallurg\w*|"
    # MEP (mechanical-electrical-plumbing), PHE (public health engineering) and ELV (extra-low
    # voltage) are building-services abbreviations; CCTV is physical security. All construction.
    r"\bmep\b|\bphe\b|\belv\b|\bcctv\b|fire (safety|alarm|fighting)|"
    # (b) Clerical / back office.
    r"data entry|back office|front office|office (boy|assistant|admin\w*)\b|"
    r"\bmis (executive|analyst|officer)s?\b|"
    # (c) Creative and media production. NOT "product design", which stays a real tech bucket --
    # only the graphic/video/interior/fashion trades, which have no software reading.
    r"graphics? design\w*|video edit\w*|video (creator|producer)s?|"
    r"motion (graphics?|design\w*)|content (writer|creator|strategist)\w*|"
    r"\b3d (artist|visualizer|animator)s?\b|\banimat(or|ion)\w*|\bvfx\b|\bfilmmaker\b|"
    # "AI Artist", "AI Video Creator", "Gen AI video producer" -- generative-media content
    # roles, kept until now by the bare `\bai\b` in BROAD_TECH_RE.
    r"\b(gen ?)?ai artists?\b|"
    r"interior design\w*|fashion design\w*|merchandis\w*|"
    # (d) Sales vocabulary the list did not carry. "Presales" is a judgment call and the one
    # term here that a reasonable person could argue: a presales engineer is technical, but the
    # job is selling, not building. Delete this one token to bring them back.
    r"lead generation|tele ?sales|pre-?sales|presales|territory managers?|business developer|"
    # (e) Healthcare / education. "Medical coding" is the big one -- it was kept by the word
    # `coding` in BROAD_TECH_RE, which is how "Wanted BDS/MDS, Dentist For Medical Coding Jobs"
    # reached a software feed.
    r"medical coding|\bdentist\b|\bbds\b|\bmds\b|nursing|phlebotom\w*|radiolog\w*|"
    r"lab technicians?|facult(y|ies)|\bschool\b|\bchemist\b|"
    # `recruit(er|ment|ing)` needs the exact suffix, so the live corpus walked past it on
    # "Recruitement of Faculties" and "Recruiters". A bare `recruit` stem is safe: no software
    # title is called recruit-anything, and a real "Recruitment Platform Engineer" is already
    # placed by its bucket keyword at step 1.
    r"\brecruit\w*|"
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
    # `\bagent\b` and `\bmodel\b` used to sit here for AI work. Measured 2026-08-27 on 39,242
    # stored jobs, they were reading as ordinary English instead: `agent` kept "Telesales
    # Agent", "Travel Agent", "Patent Agent", "Cargo Operations Agent"; `model` kept "Central
    # Model School", "Model Risk Management", "FRTB Model Validation - Market Risk". Name the
    # AI work explicitly rather than leaning on two words that mean something else.
    r"orchestrat|\bllm\b|\bai agents?\b|agentic|\b(data|ml|ai|language|foundation) model|"
    # Enterprise platform abbreviations that appear as the ONLY tech word in a title:
    # "IN_Manager_Fiori/CAPM", "Sr Associate - MDM", "SFMC Technical Lead", "Infor HCM".
    r"\bfiori\b|\bcapm\b|\bsfmc\b|\bmdm\b|\bhcm\b|"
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

# ---------------------------------------------------------------------------
# Technology NAMES, as opposed to tech-flavoured English words.
# ---------------------------------------------------------------------------
# BROAD_TECH_RE answers "does this text smell technical?" and is deliberately generous. That
# is right for a TITLE, where every word was chosen to name the job. It is wrong wherever the
# text is prose or where the question is "is this really a software job, or a non-software job
# that happens to sit next to a technical word?" -- because `it`, `platform`, `security`,
# `cloud`, `technical`, `architect`, `automation`, `analytics` and `testing` are all ordinary
# English.
#
# This list is the other half: strings that only ever appear because someone meant the
# technology. Used for two jobs, both of which need certainty rather than generosity:
#   1. the weak-bucket rescue below, and
#   2. the optional strict prose test (CATEGORY_PROSE_STRICT).
TECH_NAME_RE = re.compile(r"""
  \bjava\b|\bpython\b|javascript|typescript|\breact\b|angular|\bvue\b|node\.?js|
  \bphp\b|\bruby\b|\brails\b|golang|\bkotlin\b|\bswift\b|flutter|scala|
  spring\s*boot|django|flask|laravel|\.net\b|dotnet|\bc\+\+|\bc\#|
  \baws\b|\bazure\b|\bgcp\b|kubernetes|docker|terraform|jenkins|ansible|
  \bsql\b|mysql|postgres|mongodb|redis|kafka|hadoop|databricks|snowflake|teradata|
  informatica|\betl\b|tableau|power\s?bi|\bhive\b|\bspark\b|
  linux|unix|vmware|citrix|cisco|servicenow|sharepoint|sailpoint|peoplesoft|
  shopify|magento|wordpress|webflow|\bzoho\b|\babap\b|\bsap\b|workday|salesforce|
  oracle|dynamics\s?365|\bd365\b|
  # `(?<![a-z])` rather than \b: the product is written "S/4HANA", where the boundary between
  # "4" and "h" is not a word boundary at all, so \bhana\b missed every S/4HANA title. The
  # lookbehind still refuses "Ghana" and "Chana".
  (?<![a-z])hana\b|
  \bcobol\b|\bas400\b|as/400|iseries|mainframe|\bjcl\b|\bdb2\b|
  selenium|cypress|appium|\bjunit\b|\bpytest\b|
  # No bare \basic\b (it is an English word), but the two-word forms are unambiguous silicon
  # work and are what rescue "Tech Lead ASIC Design Engineer" from the `design engineer` veto.
  \bvlsi\b|verilog|\bvhdl\b|\brtl\b|\bfpga\b|semiconductor|
  \basic\s+(design|verification|engineer)|\bsoc\s+design|design\s+verification|
  machine\s+learning|deep\s+learning|computer\s+vision|\bnlp\b|\bllm\b|generative\s+ai|
  data\s+(science|scientist|engineer|pipeline|warehous|lake|mart)|
  software\s+(develop|engineer)|full\s*[\s-]?stack|back[\s-]?end\s+develop|
  front[\s-]?end\s+develop|\bdevops\b|\bsre\b|\bsdet\b|\bapi\s+(development|integration)|
  \brest\s*ful?\s*api|microservices|\bgit\b|
  penetration\s+test|vulnerability\s+assessment|\bsiem\b|
  # Enterprise platform abbreviations. These are what rescue a real "Salesforce Marketing
  # Cloud Technical Lead" or "Tech Lead - Data Warehouse" from a veto fired by the words
  # `marketing` / `warehouse` standing next to them. Deliberately NOT here: BIM, CAD, PLM --
  # those are construction and mechanical technologies, and naming them would keep exactly the
  # jobs the veto additions above exist to drop.
  \bsfmc\b|\bfiori\b|\bcapm\b|\bhcm\b|\bwms\b|\bocr\b|\berp\b|\bcrm\b|\bmdm\b|\biot\b|
  warehouse\s+management\s+system
""", re.I | re.X)

# ---------------------------------------------------------------------------
# Generic ROLE words — words that say what someone does, not what domain they do it in.
# ---------------------------------------------------------------------------
# Step 2p lets a job description veto a title only when the title "carries no technical signal
# of its own". BROAD_TECH_RE decided that, and it counts the bare word `engineer` -- so
# "Graduate Engineer Trainee", "Quality Control Engineer" and "Planning Engineer" were all
# PROTECTED from descriptions that plainly said mechanical, production, manufacturing. A role
# word is not a domain signal. Strip these before asking whether a title says anything
# technical.
_GENERIC_ROLE_RE = re.compile(
    r"\b(engineer(ing|s)?|developer|technical|technolog(y|ies)|it|ict|analyst|architect|"
    r"specialist|consultant|associate|executive|trainee|intern|professional|officer|"
    r"manager|lead|senior|junior|assistant|graduate|apprentice|staff|principal)\b", re.I)


def _specific_tech_signal(title_norm):
    """True when a title says something technical BEYOND a generic role word."""
    return bool(BROAD_TECH_RE.search(_GENERIC_ROLE_RE.sub(" ", title_norm)))


# ---------------------------------------------------------------------------
# Routing the step-4 default.
# ---------------------------------------------------------------------------
# Step 4 keeps any job with a tech signal and files it under software engineering. Keeping it
# is right -- that is the recall-corpus rule. Filing ALL of it under software is not: measured
# 2026-08-27, 10,553 of the 23,338 jobs in that bucket (45%) were there by default, and the
# token that saved them frequently NAMED a domain -- `azure` 150, `snowflake` 45, `cyber` 75,
# `testing` 87, `informatica` 56, `sailpoint` 26. Software became the dumping ground, the other
# seven buckets were starved, and a user who subscribed to data or security never saw the job.
#
# So: if the signal names a domain, that domain gets the job. If it is a bare role word
# (`engineer`, `developer`, `technical`, `it`, `programmer`) or an enterprise platform that
# could be anything (`oracle`, `sap`, `servicenow`, `salesforce`, `workday`, `java`, `python`),
# software remains the honest answer for a job we cannot place.
#
# ORDER MATTERS, narrowest domain first. "Cloud Security Engineer" is a security job, not a
# cloud job; "Azure Data Engineer" is a data job, not a cloud job. That is also why `\bai\b`,
# which is bolted onto every title now, is read last among the domain tokens.
_DEFAULT_ROUTE = [
    ("cybersecurity and infosec", re.compile(r"\bcyber\w*|infosec|\bsecurity\b|sailpoint|\bsiem\b", re.I)),
    # A bare `\btesting\b` matched "Liquidity Stress Testing" and "Testing (Liquidity)", which
    # are finance roles. The word has to sit next to something technical.
    ("qa and testing", re.compile(
        r"\b(software|automation|manual|api|regression|performance|functional|integration|mobile|"
        r"web|etl|unit|system|uat|qa)\s+testing\b|\btesting\s+(engineer|lead|analyst|specialist)\b|"
        r"\btester\b|selenium|cypress|appium|\bjunit\b|\bqa\b|\bsdet\b", re.I)),
    ("data science and ai", re.compile(
        r"data scien|data engineer|analytics|machine learning|\bml\b|\bllm\b|informatica|"
        r"snowflake|databricks|teradata|hadoop|\betl\b|tableau|power ?bi", re.I)),
    ("cloud, devops and infrastructure", re.compile(
        r"kubernetes|docker|\bcloud\b|azure|\baws\b|\bgcp\b|linux|unix|vmware|citrix|devops|\bsre\b",
        re.I)),
]

# The STACK a job is built on. A language, a framework or an enterprise platform in the title
# names the craft, not the domain -- "Java AWS Developer" is a Java job that happens to run on
# AWS (69 live titles of that shape were routed to cloud on the provider name alone), and
# "Senior ServiceNow Developer - Agentic AI" is a ServiceNow job with a buzzword bolted on.
_STACK_RE = re.compile(
    r"\b(java|python|node|nodejs|react|reactjs|angular|vue|spring|springboot|django|flask|"
    r"laravel|php|golang|kotlin|swift|flutter|dotnet|c\+\+|c#|ruby|rails|scala|mern|mean|"
    r"full ?stack|backend|back end|frontend|front end|"
    r"servicenow|salesforce|sharepoint|peoplesoft|workday|magento|shopify|wordpress|zoho|"
    r"abap|mainframe|cobol|as400|siebel|pega|appian|mulesoft|guidewire|duck creek)\b|\.net\b",
    re.I)

# `ai` and `agentic` get their own tier. They are the buzzwords of the moment and are appended
# to titles whose real domain is something else, so they only name the domain when nothing else
# in the title does. "AI Architect" is an AI job; "Senior ServiceNow Developer - Agentic AI" is
# not, and neither is "QA Automation Lead with AI Agent Testing".
_AI_BUZZ_RE = re.compile(r"\bai\b|agentic", re.I)
_CLOUD_CAT = "cloud, devops and infrastructure"


def _route_default(title_norm):
    """Which bucket a step-4 keep belongs to. Falls back to software engineering."""
    stacked = bool(_STACK_RE.search(title_norm))
    for cat, rx in _DEFAULT_ROUTE:
        if cat == _CLOUD_CAT and stacked:
            continue
        if rx.search(title_norm):
            return cat
    if not stacked and _AI_BUZZ_RE.search(title_norm):
        return "data science and ai"
    return "software engineering and development"


# ---------------------------------------------------------------------------
# Bucket keywords that must NOT out-rank the non-tech veto.
# ---------------------------------------------------------------------------
# Step 1 (a bucket keyword in the title) runs before step 2 (the veto), and that ordering is
# deliberate and correct for a keyword that NAMES SOFTWARE: it is what keeps "Package
# Consultant-SAP HR", "Lead Data Scientist- Marketing", "Senior Embedded Developer (Device
# Driver)" and "Wordpress Developer + SEO" -- real technology jobs whose title also carries a
# business-domain word.
#
# It is wrong for a keyword that names only a generic ROLE. Measured 2026-08-27 on 39,242
# stored production jobs: 690 jobs were kept by a bucket keyword whose own title also matched
# the non-tech veto, and the offenders were all role words -- "Sales & Application Engineer"
# (kept by `application engineer`), "Construction Project Manager" (`project manager`),
# "Business Development Engineer" (`development engineer`), "Civil Engineer QA/QC" (` qa `),
# "Product Design Engineer" at Molex (`product design`), "Digital Marketing Analytics
# Consultant" (`analytics`).
#
# A keyword listed here still picks the bucket; it just loses to a veto word in the same title.
WEAK_BUCKET_KEYWORDS = frozenset("""
 analytics|product design|development engineer|dev engineer|project manager|program manager|
 delivery manager|product analyst|technical support|technical lead|tech lead|
 application engineer|applications engineer|application developer|applications developer|
 application support|production support|infrastructure|systems engineer|platform engineer|
 network engineer|automation engineer|integration engineer|solutions engineer|
 quality engineer|quality assurance|quality analyst|test engineer|test analyst|tester|qa|bi|
 testing engineer|testing lead|testing analyst|software testing|test lead|
 system engineer|systems administrator|data architect|data migration|data governance|
 it support|it admin|it engineer|it executive|it operations|it technician|
 system administrator|desktop support|desktop engineer|help desk|helpdesk|service desk|
 storage administration|data platform
""".replace("\n", "").split("|"))
WEAK_BUCKET_KEYWORDS = frozenset(k.strip() for k in WEAK_BUCKET_KEYWORDS if k.strip())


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


# How many characters a keyword may have before a bare substring test is safe on its own.
# Anything shorter is an abbreviation, and abbreviations hide inside ordinary words.
_ABBREV_MAX = 5


def _compile_keyword(kw):
    """Return (matcher, canonical_name) for one rule keyword.

    Most keywords are matched as a substring of the space-padded, punctuation-normalized
    title, which is what lets a STEM match its inflections -- 'cryptograph' finds
    "Cryptography", 'product design' finds "Product Designer", 'automation test' finds
    "automation testing". That behaviour is load-bearing and is kept.

    A short single-token keyword that encodes no boundary space of its own is a different
    animal: it is an abbreviation, and as a bare substring it matches inside longer words.
    Measured 2026-08-27 on 39,242 stored production jobs, all of these were real:
        'swe' in "Premium MENSWEAR"       -> software engineering
        'swe' in "Head Designer - WOMENSWEAR" -> software engineering
        'dba' in "Employee Engagement & FeeDBAck Landscape" -> IT support
        'apm' in "SAP PaPM | Finance Transformation"   -> product management
        'siem' in "Technical Lead - SIEMens PLM"       -> cybersecurity
        'sre' in "SREamLit & Databricks Engineer"      -> cloud/devops
    So an abbreviation is anchored on the left by \\b and may only be followed by a
    NON-LETTER. A trailing digit still matches, because "SDE2" is a real title.

    This is guardrail #3 in AGENTS.md ("word-bounded regex, never substring") applied to the
    one place that still used a bare `in` test.
    """
    core = _norm(kw)
    padded = (" " if kw.startswith(" ") else "") + core + (" " if kw.endswith(" ") else "")
    if not kw.startswith(" ") and not kw.endswith(" ") and " " not in core and len(core) <= _ABBREV_MAX:
        rx = re.compile(rf"\b{re.escape(core)}(?![a-z])")
        return (lambda t, rx=rx: bool(rx.search(t))), core
    return (lambda t, p=padded: p in t), padded.strip()


# Precompute normalized keywords once -- classify_category runs per job, so re-normalizing
# ~100 keywords every call is wasteful. Drops any keyword with no alphanumerics (would norm
# to "" and match everything).
_CATEGORY_RULES_NORM = [(cat, [_norm_keyword(k) for k in kws if _norm(k)])
                        for cat, kws in CATEGORY_RULES]
# The compiled form the classifier actually uses. `_CATEGORY_RULES_NORM` is kept because the
# audit tooling and tests read it.
_CATEGORY_RULES_C = [(cat, [_compile_keyword(k) for k in kws if _norm(k)])
                     for cat, kws in CATEGORY_RULES]


def _bucket_hit(text_norm):
    """First (category, keyword) whose keyword matches, or (None, None)."""
    for cat, kws in _CATEGORY_RULES_C:
        for match, name in kws:
            if match(text_norm):
                return cat, name
    return None, None


# Counts what CATEGORY_PROSE_STRICT would change while it is OFF, so the switch can be flipped
# on real numbers instead of an argument. Read (and reset) by the pipeline once per run and
# reported in `pipeline_ingest_complete`.
_prose_only_keeps = 0
_prose_only_without_tech_name = 0


def take_prose_counters():
    """Return and reset the shadow counters. Called once per ingest run."""
    global _prose_only_keeps, _prose_only_without_tech_name
    a, b = _prose_only_keeps, _prose_only_without_tech_name
    _prose_only_keeps = _prose_only_without_tech_name = 0
    return a, b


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
    global _prose_only_keeps, _prose_only_without_tech_name
    title_norm = " " + " ".join(_norm(title).split()) + " "
    extra_norm = " " + " ".join(_norm(extra).split()) + " "
    if HARD_NON_TECH_RE.search(title_norm):    # 0) a trade word no software job can carry
        return None
    cat, kw = _bucket_hit(title_norm)          # 1) specific tech bucket in the TITLE wins
    if cat:
        # ...unless the keyword names only a generic ROLE and a non-tech domain word sits next
        # to it. A title that also names a real technology is exempt, which is what separates
        # "Tech Lead - Data Warehouse" from "Program Manager - Warehouse Setup" and "Salesforce
        # Marketing Cloud Lead" from "Digital Marketing Analytics Consultant".
        if kw in WEAK_BUCKET_KEYWORDS and not TECH_NAME_RE.search(title_norm):
            if NON_TECH_RE.search(title_norm):
                return None
            # The domain word can also live in `extra` rather than the title: a bare "Quality
            # Engineer" is a QA bucket keyword, and the only thing that says whether it means
            # software testing or shop-floor inspection is the description. Same rule as step
            # 2p -- the title has to carry a SPECIFIC signal to outrank it, not just the word
            # "engineer".
            if not _specific_tech_signal(title_norm) and NON_TECH_RE.search(extra_norm):
                return None
        return cat
    blob = title_norm + extra_norm
    if extra_is_prose:
        # 2p) The title's own veto always applies. The PROSE may only veto a title that carries
        # no technical signal of its own -- otherwise one incidental word ("compliance", "retail")
        # in a long description outranks a title that plainly says "Software Dev Engineer".
        #
        # "of its own" has to mean a SPECIFIC signal. It used to be any BROAD_TECH_RE hit, and
        # that includes the bare word `engineer`, so "Quality Control Engineer" and "Graduate
        # Engineer Trainee" were shielded from descriptions that said mechanical / production.
        if NON_TECH_RE.search(title_norm) or (
                not _specific_tech_signal(title_norm) and NON_TECH_RE.search(extra_norm)):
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
    if not extra_is_prose or not _specific_tech_signal(title_norm):
        cat, kw = _bucket_hit(extra_norm)
        if cat and not (kw in WEAK_BUCKET_KEYWORDS and NON_TECH_RE.search(extra_norm)):
            return cat
    # 4) tech signal / tech-scoped -> keep, routed by the signal that saved it
    if BROAD_TECH_RE.search(title_norm):
        return _route_default(title_norm)
    if source_scoped:
        return "software engineering and development"
    if BROAD_TECH_RE.search(extra_norm):
        # The title said nothing technical at all, so the ONLY thing keeping this job is its
        # `extra`. For a structured `extra` (a work-function, a skills list) that is fine --
        # every word in it was chosen to describe the job. For PROSE it is not: `\bit\b`,
        # `platform`, `security`, `automation` and `model` are ordinary English, so the test
        # passes on the pronoun "it" alone. Measured 2026-08-27: 3,573 stored jobs (9.1% of
        # the corpus, 3,340 of them delivered) reached the feed this way, and two thirds of
        # them are titled "Manager", "Analyst", "Graphic Designer", "MIS Executive".
        #
        # CATEGORY_PROSE_STRICT requires the prose to NAME a technology instead. It is OFF by
        # default and shadow-counted: `extra` is only the first 400 characters of the
        # description, which is often company boilerplate, so the real drop rate has to be
        # observed before it is trusted. See docs/pipeline-and-filtering.md.
        if extra_is_prose:
            _prose_only_keeps += 1
            has_name = bool(TECH_NAME_RE.search(extra_norm))
            if not has_name:
                _prose_only_without_tech_name += 1
                if getattr(Config, "CATEGORY_PROSE_STRICT", False):
                    return _llm_category(title, extra)
        # Routed on the TITLE, not the blob: a description mentions every technology the team
        # touches, so routing on prose would file a backend job under whatever tool its intro
        # paragraph happened to name. The title said nothing, so this is software by default.
        return _route_default(title_norm)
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
