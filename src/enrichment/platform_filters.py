PLATFORM_CONFIG = {
    "linkedin": {
        "strategy": "text_stream",
        "start_of_content_phrases": [
            "expand search"
        ],
        "end_of_content_phrases": [
            "show more",
            # The most reliable cut. Appears immediately after Job Function/Industry
            "referrals increase your chances of interviewing", 
            
            # Backups in case the user is logged out or layout shifts
            "sign in to create job alert",
            "get notified about new", 
            "people also viewed",
            "similar jobs",
            "explore collaborative articles"
        ],
        "block_list_keywords": [
            # Top Nav & UI inputs
            "skip to main content",
            "clear text",
            "sign in",
            "join now",
            "register now",
            
            # Social Proof / Hiring Team noise
            "see who",  # Catches "See who [Company] has hired..."
            
            # New "Premium/AI" Upsells (High Priority to remove)
            "use ai to assess",
            "am i a good fit",
            "tailor my resume",
            "resume insights",
            
            # Generic Buttons (Only removed if line < 80 chars)
            "easy apply",
            "save job",
        ]
    },
    
    # =================================================================================
    
    
    "naukri": {
        "strategy": "text_stream",
        "start_of_content_phrases": [
            "employer login",
            "loginregister"
        ],
        "end_of_content_phrases": [
            # 1. The Hard Stop (Before the huge footer bloat)
            # This appears right after the "About Company" section
            "about the company",
            "beware of imposters",
            
            # 2. Aggressive Cuts (If we want to kill Company Bio & Reviews)
            # "jobs you might be interested in", 
            # "reviews",
            
            # 3. Footer Safety Nets
            "follow us",
            "credits",
            "all rights reserved"
        ],
        "block_list_keywords": [
            # 1. Top/Header Noise
            "register to apply",
            "login to apply",
            "not disclosed", # Salary placeholder
            "applicants:", # e.g. "Applicants: 100+"
            "posted:", # e.g. "Posted: 1 day ago"
            "openings:",
            
            # 2. UI Artifacts
            "read more", # Very common on Naukri
            "view all",
            "know more",
            "may include paid services",
            
            # 3. Review & Rating Noise
            "reviews", # "3.77 Reviews"
            "ambitionbox",
            "salary calculator",
            "interview questions"
        ]
    },
    
    # =================================================================================
    
    "workday": {
        "strategy": "text_stream",
        "start_of_content_phrases": [
            # CRITICAL: Slices off the screen-reader text, landing on the clean Title
            "page is loaded",
            
            # Backup for some older Workday versions
            "introduce yourself"
        ],
        "end_of_content_phrases": [
            # Priority 1: Standard Footer
            "similar jobs",
            "view all",
            
            # Priority 2: Legal/Compliance Footers (common in EU/US listings)
            "candidate privacy policy",
            "applicant request support",
            
            # Priority 3: Fallbacks
            "follow us",
            "© 2026 workday"
        ],
        "block_list_keywords": [
            # UI & Navigation
            "skip to main content",
            "sign in",
            "create account",
            "accept cookies",
            "decline",
            "close",
            
            # Metadata Labels (We delete the label, keep the value on next line)
            "job requisition id",
            "posted on",
            "time type",
            "locations",
            "worker sub-type",
            
            # Buttons
            "apply",
            "read more"
        ]
    },
    
    # =================================================================================
    
    "lever": {
        "strategy": "text_stream",
        "start_of_content_phrases": [], # Lever text usually starts clean at the Title
        "end_of_content_phrases": [
            # The Ultimate Hard Stop for Lever
            "jobs powered by",
            
            # Privacy Footer (Appears AFTER Salary, safe to cut)
            "how your data is processed",
            
            # Nav links at bottom
            "return to home page" 
        ],
        "block_list_keywords": [
            # The Button (Appears Top & Bottom - Must be removed via blocklist, not cut)
            "apply for this job",
            
            # Navigation noise
            "skip to main content",
            "view all jobs",
            "home page", # e.g., "Integrate Home Page" link at bottom
            
            # Legal/AI Disclaimers (often short standalone lines)
            "itar requirement",
            "we may use artificial intelligence"
        ]
    },
    
    # =================================================================================
    
    "greenhouse": {
        "strategy": "text_stream",
        "start_of_content_phrases": [], # Keep Title/Location at the top
        "end_of_content_phrases": [
            "apply for this job",
            "create a job alert",
            "autofill with mygreenhouse"
        ],
        "block_list_keywords": [
            # 1. Headers (The easy targets)
            "about us", 
            "snapshot", 
            "why join", 
            "make an impact", 
            "career advancement", 
            "diversity & inclusion", 
            "beyourselfatwork",
            "about the job",
            "what you’ll get to do", # Redundant header
            
            # 2. "Assassin Phrases" (Kills the long prose paragraphs)
            # For DeepMind:
            "humanity’s most useful inventions", 
            "advance the state of the art",
            "widespread public benefit",
            "lives of billions of people",
            
            # For Capco:
            "wipro company",
            "british bank award",
            "best companies for women",
            "innovative thinking, delivery excellence",
            "no forced hierarchy",
            
            # Generic Fluff:
            "set you up for success", # Kills "In order to set you up for success..."
            "work on engaging projects",
            "transform the financial services industry",
            
            # 3. Artifacts
            "back to jobs", 
            "share this job", 
            "apply",
            "new",
            "indicates a required field"
        ]
    },
    
    # ================================================================================
    
    "smartrecruiters": {
        "strategy": "text_stream",
        "start_of_content_phrases": [], # KEEP THE TOP! Title is line 1.
        "end_of_content_phrases": [
            # The "Apply" button text at the bottom. 
            # Cutting here removes the Footer, "Other Jobs", and "Privacy Policy".
            "i'm interested",
            
            # Backup Triggers
            "privacy policy",
            "cookies settings"
        ],
        "block_list_keywords": [
            # 1. Redundant Headers
            "company description",
            "job description",
            "qualifications", # Optional: can remove to merge lists, but keeping it is also fine
            "additional information", # Usually introduces fluff like "Culture Index survey"
            
            # 2. Company/Marketing Fluff Headers
            "about sutherland",
            "about stream realty partners",
            "who we are",
            
            # 3. Footer/Nav Artifacts (Safety Net)
            "refer a friend",
            "share this job",
            "show all jobs",
            "other jobs at"
        ]
    },
    
    # =================================================================================
    
    "breezy": {
        "strategy": "text_stream",
        "start_of_content_phrases": [], # Start cut is risky here; Title is often above the buttons
        "end_of_content_phrases": [
            # The Universal Hard Stop (covers both spacing variants)
            "powered bybreezy",
            "powered by breezy"
        ],
        "block_list_keywords": [
            # The "Button Barrier" - Removing these stitches the Title (top) to the Body (bottom)
            "apply to position",
            "use my indeed resume",
            "apply using linkedin",
            
            # Header Noise
            "job openings", # Often repeats the title in a messy way
            "company website",
            "nexthire",
            "employees"
        ]
    },
    
    # =================================================================================
    
    "freshteam": {
        "strategy": "text_stream",
        "start_of_content_phrases": [
            "apply now"
        ],
        "end_of_content_phrases": [
            "freshteam, applicant tracking system",
            "powered by freshworks",
            "candidate privacy policy"
        ],
        "block_list_keywords": [
            # Standard Navigation
            "back to jobs",
            "submit your application",
            
            # ✂️ NEW: Aggressive Marketing Fluff Removal
            # These are headers that introduce long company descriptions
            "about the company",
            "about us",
            "about locus", # Specific to this company, but "About [Company]" pattern is hard to regex in list
            "our journey",
            "our global footprint",
            "traits we value",
            "culture & values",
            "why join us",
            
            # Generic labels
            "preferable location(s):"
        ]
    },
    
    # =================================================================================
    
    "workable": {
        "strategy": "text_stream",
        "start_of_content_phrases": [], # KEEP THE TOP! Title/Location are here.
        "end_of_content_phrases": [
            "apply for this job",
            "powered byworkable",
            "powered by workable"
        ],
        "block_list_keywords": [
            # 1. The Navigation Bar (Now surgically removed)
            "share this job",
            "overview",
            "application",
            
            # 2. Marketing Fluff (To save tokens & prevent truncation)
            "who we are",
            "what we do",
            "about the role", # Often redundant if we have the Description
            "how to get started", # Generic instruction text
            "innovation meets opportunity", # Specific to this specific JD's fluff
            
            # 3. Footer/Nav Noise
            "view all jobs",
            "view website",
            "accessibility",
            "cookies settings"
        ]
    },
    
    # =================================================================================
    
    "zohorecruit": {
        "strategy": "text_stream",
        "start_of_content_phrases": [], # Keep the top! (Company Name & Title)
        "end_of_content_phrases": [
            # The standard footer links
            '"powered by"',
            
            # Backup
            "powered by"
        ],
        "block_list_keywords": [
            # 1. UI Buttons & Status Messages
            "i'm interested",
            "no longer accepting applications",
            "share this job with your network",
            "share job via email",
            
            # 2. The Tab Headers (Noise between Header and Metadata)
            "job listing", 
            "job details" 
        ]
    },
    
    # =================================================================================
    
    "keka": {
        "strategy": "text_stream",
        "start_of_content_phrases": [], # KEEP THE TOP! High value metadata (Exp: 0-2) is here.
        "end_of_content_phrases": [
            # The Hard Stop. Removes "Share", "Similar Openings", and Footer.
            "apply for this job",
            
            # Backup Trigger
            "share with someone awesome"
        ],
        "block_list_keywords": [
            # 1. Marketing & Fluff
            "about us", 
            "about the company",
            "empowering diversity", # Target the EEO block in Sample 3
            
            # 2. Navigation / Noise (Safety net)
            "similar openings",
            "view all job openings",
            "reporting to" # Sample 3 artifact, low value
        ]
    },
    
    # =================================================================================
    
    "ashby": {
        "strategy": "text_stream",
        "start_of_content_phrases": [], # KEEP THE TOP! Title/Salary is line 1.
        "end_of_content_phrases": [
            "apply for this job",
            "powered by"
        ],
        "block_list_keywords": [
            # 1. The Navigation Tabs (Noise between Header and Body)
            "overview",
            "application",
            
            # 2. Marketing/Culture Fluff
            "come as you are", # EEO/Culture header in Sample 2
            "one confluent",   # Slogan
            "about the role",  # Optional: removing this connects the description directly to the header
            "why this role",
            
            # 3. Footer Artifacts
            "vulnerability disclosure",
            "security",
            "privacy policy"
        ]
    },
    
    # =================================================================================
    
    "avature": {
        "strategy": "text_stream",
        "start_of_content_phrases": [
            # Removes the cookie banner and top-level site nav
            "skip to content"
        ],
        "end_of_content_phrases": [
            # The standard "Loop Back" links found in Avature footers
            "back to job search",
            "back to job list",
            "similar jobs",
            "keep looking", # Epic Systems specific
            
            # Fallback
            "copyright ©"
        ],
        "block_list_keywords": [
            # 1. Navigation Remnants (Post-Start Cut)
            "login", 
            "log in",
            "search jobs",
            "careers overview",
            "inclusion and diversity",
            
            # 2. Low-Value Metadata Labels
            "ref #", 
            "job id",
            "job category", 
            "job subcategory",
            "hire type", 
            "remote eligible",
            
            # 3. Redundant Headers (Removing these helps merge Title + Body)
            "general information",
            "position summary",
            "description & requirements",
            "job description and requirements"
        ]
    },
    
    # ================================================================================
    
    "unstop": {
        "strategy": "text_stream",
        "start_of_content_phrases": [
            # The last button in the top nav bar
            "login"
        ],
        "end_of_content_phrases": [
            # The real bottom of the specific job data
            "related opportunities",
            "similar opportunities",
            "feedback & rating"
        ],
        "block_list_keywords": [
            # 1. The Middle Warning (Must block, NOT cut, to save the Metadata below it)
            "if an employer asks you to pay",
            "unstop does not charge any fee",
            
            # 2. UI Artifacts & Noise
            "read more",
            "contact the organisers",
            "send queries to organizers",
            "updated on:",
            "days left",
            "raise a complaint",
            
            # 3. Tab Headers (appearing in body text)
            "important dates & deadlines",
            "application deadline"
        ]
    },
    
    # =================================================================================
    
    "oracle": {
        "strategy": "text_stream",
        "start_of_content_phrases": [
            "view more jobs"
        ],
        "end_of_content_phrases": [
            # The most common feed header
            "similar jobs",
            
            # Internal Oracle / Referral footer
            "request a referral",
            
            # Map/Share button text (often appears right before Similar Jobs)
            "copy to clipboard",
            "see more jobs"
        ],
        "block_list_keywords": [
            # 1. Buttons & Tags
            "apply now",
            "trending",
            "job info", # Removing this stitches the metadata values to the keys better
            "skip to main content",
            
            # 2. Map & UI Artifacts
            "use two fingers to move the map",
            "legend © maptiler",
            "leaflet",
            
            # 3. Screen Reader / Page Load text
            "page loaded",
            "careers loaded"
        ]
    },
    
    # =================================================================================
    
    "icims": {
        "strategy": "text_stream",
        "start_of_content_phrases": [
            # The Universal Start Node for iCIMS
            "log back in!",
            "returning candidate?"
        ],
        "end_of_content_phrases": [
            # 1. The Cleanest Cuts (Removes Legal/EEO & Buttons)
            "job posting footer",
            "application faqs",
            "share on your newsfeed",
            
            # 2. The Hard Stop (Safety Net)
            "software powered by icims",
            "sorry the share function"
        ],
        "block_list_keywords": [
            # 1. Navigation & UI Noise
            "please enable cookies",
            "welcome page",
            "options", # Header for the Apply/Share buttons
            "refer this job to a friend",
            
            # 2. Artifacts & Social Tags
            "linkedin posting section",
            "connect with us",
            
            # 3. Fluff Headers
            "about us", # Sample 1 has a huge scam warning under this
            "overview"  # Often redundant
        ]
    },
    
    # =================================================================================
    
    "indeed": {
        "strategy": "text_stream",
        "start_of_content_phrases": [], # KEEP THE TOP! Title/Company is lines 1-5.
        "end_of_content_phrases": [
            # The Hard Stop
            "report job",
            
            # The "SEO Footer" starts here
            "company and salary information", 
            "jobs with similar titles",
            "career guide articles"
        ],
        "block_list_keywords": [
            # 1. Top Search Bar
            "find jobs",
            "upload your resume",
            "sign in",
            
            # 2. Labels & UI
            "full job description", # Remove the label, keep the text around it
            "apply on company site",
            "apply now",
            "save this job",
            "create an indeed account",
            "&nbsp;", # HTML artifact
            
            # 3. Footer SEO Noise (Headers to kill)
            "similar job categories",
            "similar jobs nearby",
            "salaries for",
            "review for",
            "popular search terms"
        ]
    },
    

    # =================================================================================
    
   "others": {
        "strategy": "text_stream",
        "start_of_content_phrases": [], # SAFETY: Never cut the top blindly on unknown sites.
        "end_of_content_phrases": [
            # The Universal Footer Markers (Safest cuts)
            "copyright ©",
            "all rights reserved",
            "© 202", # Catches © 2024, 2025, 2026
            
            # Common "Powered By" signatures for smaller ATS platforms
            "powered by",
            
            # Social Media Footers (often the last thing on a page)
            "follow us on",
            "connect with us"
        ],
        "block_list_keywords": [
            # 1. Universal Navigation & UI
            "skip to main content",
            "toggle navigation",
            "sign in",
            "log in",
            "login", # Single word is risky, but usually distinct in a short line
            "create account",
            "menu",
            "search jobs",
            
            # 2. The "Cookie" Banner (Ubiquitous noise)
            "accept all cookies",
            "cookie settings",
            "we use cookies",
            "privacy preference center",
            
            # 3. Action Buttons (We block these lines instead of cutting)
            "apply now",
            "apply for this job",
            "apply on company website",
            "share this job",
            "share on linkedin",
            "email this job",
            "back to search",
            "back to results",
            
            # 4. Generic Marketing Fluff Headers
            # (We are more conservative here than specific configs)
            "why join us",
            "life at", 
            "about the company",
            
            # 5. Accessibility / Screen Reader Noise
            "opens in a new tab",
            "opens new window"
        ]
    }
}