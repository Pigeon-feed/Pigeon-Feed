import tiktoken
import re
from src.config import logger

# --- CONSTANTS ---
MAX_TOKEN_LIMIT = 3000
MAX_CHAR_LIMIT = MAX_TOKEN_LIMIT * 4  # 4 chars per token (approx)

# --- NEW: PLATFORM-SPECIFIC CONFIGURATION ---
# This is the core of the new strategy.
# We will populate this based on your 10 sample markdowns.
PLATFORM_CONFIG = {
    "linkedin": {
        "strategy": "block_list",  # LinkedIn is too unstructured for 'allow_list'
        "end_of_content_phrases": [
            # --- Primary Cut-off Triggers (End of Job Description) ---
            "is an equal opportunity employer",
            "equal opportunity",
            "### seniority level",
            "### employment type",
            "### job function",
            "### industries",

            # --- Secondary Cut-off Triggers (Start of Footer/Junk) ---
            "referrals increase your chances",
            "get notified about new",
            "similar jobs",
            "people also viewed",
            "similar searches",
            "explore collaborative articles",
            "services you might be interested in",
            "linkedin©", # Footer start
            "show more show less",
            "show more jobs like this",
        ],
        "block_list_keywords": [
            # --- Header Navigation / Search ---
            "skip to main content",
            "expand search",
            "this button displays",
            "clear text",
            
            # --- Login / Join Prompts (All over the place) ---
            "sign in",
            "join now",
            "join for free",
            "welcome back",
            "email or phone",
            "password",
            "forgot password",
            "by clicking continue",
            "new to linkedin?",

            # --- "Use AI" / Login Wall ---
            "use ai to assess",
            "get ai-powered advice",
            "am i a good fit",
            "tailor my resume",
            "sign in to access",
            "sign in to evaluate",
            "sign in to tailor",

            # --- Top Card / Pre-Description Junk ---
            "report this job",
            "see who", # Catches "See who [Company] has hired..."
            "applicants", # Catches "... 29 applicants"
            "be among the first",

            # --- In-Content Recruiter Box ---
            "direct message the job poster",
            
            # --- Post-Content / Footer Junk ---
            "see who you know",
            "impressions",
            "roles from top companies",
            "faqs & discussions",
            "feedback & rating",
            "agree & join",
            "your california privacy choices",
            "guest controls",
            "community guidelines",
        ],
        "allow_list_sections": [], # Not used for LinkedIn
    },
    "naukri": {
        "strategy": "block_list", # Naukri is also too noisy for 'allow_list'
        "end_of_content_phrases": [
            # --- Primary Cut-off Triggers (End of Content) ---
            "beware of imposters",
            "naukri.com does not promise a job",
            "jobs you might be interested in",
            "services you might be interested in",
            "ieil has taken all reasonable steps",

            # --- Footer Fallbacks ---
            "connect with us",
            "apply on the go",
            "all rights reserved ©",
            "info edge (india) ltd.",
        ],
        "block_list_keywords": [
            # --- Header Navigation (Massive) ---
            "popular categories",
            "jobs in demand",
            "fresher jobs",
            "mnc jobs",
            "remote jobs",
            "jobs by location",
            "explore categories",
            "unicorn",
            "product based",
            "explore collections",
            "research companies by",
            "ambitionbox",
            "interview questions",
            "company salaries",
            "resume writing",
            "text resume",
            "visual resume",
            "resume critique",
            "find jobs",
            "jobs4u",
            "priority applicant",
            "get recruiter's attention",
            "resume display",
            "monthly subscriptions",
            "basic & premium plans",
            "free resume resources",
            "resume maker",
            "resume quality score",
            "resume samples",
            "job letter samples",
            "search jobs here",
            "for employers",
            "buy online",
            "naukri talent cloud",
            
            # --- Top Card Junk ---
            "applicants:", # Catches "Applicants: 100+"
            "posted:", # Catches "Posted: 1 day ago"
            "register to apply",
            "login to apply",

            # --- Post-Description / Pre-Footer Junk ---
            "skills highlighted with",
            "facebook.com/sharer", # Social share links
            "twitter.com/share",
            "linkedin.com/sharearticle",
            "company info", # Junk under "About company"
            "address:",

            # --- Footer Junk (Redundant, but good for safety) ---
            "increase your profile visibility",
            "get a featured profile",
            "stand out and get noticed",
            "may include paid services",
            "help center",
            "summons/notices",
            "grievances",
            "report issue",
            "privacy policy",
            "terms & conditions",
            "fraud alert",
            "trust & safety",
            "get real-time job updates",
            "our businesses",
        ],
        "allow_list_sections": [], # Not used for Naukri
    },
    "unstop": {
        "strategy": "block_list", # Mostly clean, but 'block_list' is safer
        "end_of_content_phrases": [
            # --- Primary Cut-off Triggers (Start of junk sections) ---
            "featured opportunities",
            "similar opportunities",
            "related opportunities",
            "frequently asked questions/discussions",
            "feedback & rating",
            "faqs & discussions",

            # --- Footer Fallbacks ---
            "powered by",
            "copyright",
            "flive consulting pvt ltd",
        ],
        "block_list_keywords": [
            # --- Header Noise ---
            "notifications can be turned off",
            "don't allow",
            "allow",
            "login", # The header login button
            
            # --- "Refer & Win" Box ---
            "refer & win",
            "macbook, iphone, apple watch",
            "refer now",

            # --- Social Share Links ---
            "twitter.com/intent/tweet",
            "api.whatsapp.com/send",
            "linkedin.com/sharearticle",
            "mail.google.com/mail",
            "copy", # The "Copy" link text

            # --- In-Page Navigation/Tabs ---
            "job description", # This is a tab, not a real header
            "reviews",
            "faqs & discussions",
            "keyboard_arrow_left", # Carousel controls
            "keyboard_arrow_right",
            
            # --- Boilerplate Warning (Good to remove for AI) ---
            "if an employer asks you to pay",
            "unstop does not charge any fee",

            # --- Footer ---
            "best viewed in chrome",
        ],
        "allow_list_sections": [], # Not used for Unstop
    },
        "foundit": {
        "strategy": "allow_list",

        "end_of_content_phrases": [
            "jobs by skill",
            "jobs by location",
            "jobs by industry",
            "jobs by education",
            "jobs by other",
            "job seekers login",
            "upload resume",
            "beware of scammers",
            "what it feels like",
            "do you want to see more relevant",
            "download the app",
            "toll free no",
            "stay connected",
            "privacy notice",
            "terms of use",
            "all rights reserved",
            "job categories",
            "report job",
            "last updated"
        ],

        "block_list_keywords": [
            "login register",
            "search jobs",
            "search by job",
            "apply now",
            "save",
            "mock interview",
            "career services",
            "featured profile",
            "resume builder",
            "degree programs",
            "certification",
            "help",
            "contact us",
            "company info",
            "html sitemap",
            "xml sitemap",
            "jobs in",              
            "jobs at",
            "jobs by location",
            "full time jobs",
            "remote jobs",
            "hybrid jobs",
            "on-site jobs",
            "advertisement",
            "ads",
            "scam",
            "interview calls",
            "download the app"
        ],
        "allow_list_sections": [
            "job description",
            "company description",
            "role description",
            "role",
            "position",
            "position summary",
            "responsibilities",
            "key responsibilities",
            "primary responsibilities",
            "what you will do",
            "what you will be doing",
            "required skills",
            "skills required",
            "skills",
            "key skills",
            "qualifications",
            "qualification",
            "requirements",
            "experience",
            "desired candidate profile",
            "location",           
            "job location",
            "work location",
            "work mode",         
            "working mode",
            "onsite",
            "remote",
            "hybrid",
            "employment type",
            "more info",
            "overview",
            "about company",
            "about"
        ]
    },
    "hirist": {
        "strategy": "allow_list",
        "end_of_content_phrases": [
            "similar jobs",
            "related jobs",
            "people also viewed",
            "you might also like",
            "recommended jobs",
            "connect with us",
            "follow us on",
            "download our app",
            "terms of use",
            "privacy policy",
            "all rights reserved",
            "disclaimer"
        ],
        "block_list_keywords": [
            "login",
            "register",
            "sign in",
            "create account",
            "subscribe",
            "newsletter",
            "navbar",
            "categories",
            "skills you may like",
            "top companies hiring",
            "download app",
            "footer",
            "ads",
            "advertisement",
            "trending searches",
            "trending categories",
            "popular categories",
            "about us",
            "contact us",
            "faq",
            "jobs in",            
            "jobs at",
            "jobs near",
            "remote jobs",
            "hybrid jobs",
            "onsite jobs"
        ],
        "allow_list_sections": [
            "job description",
            "responsibilities",
            "role description",
            "role",
            "position",
            "position summary",
            "about the role",
            "what you will do",
            "what you'll do",
            "key responsibilities",
            "primary responsibilities",
            "requirements",
            "qualification",
            "qualifications",
            "skills required",
            "skills",
            "desired candidate profile",
            "who you are",
            "what we are looking for",
            "experience",
            "location",           
            "job location",
            "work location",
            "work mode",         
            "working mode",
            "remote",
            "onsite",
            "hybrid",
            "employment type",
            "benefits",
            "perks",
            "why join us",
            "company overview",
            "overview",
            "about company",
            "about"
        ]
    },
    "default": {
        "strategy": "block_list", # Default to a safe block-list
        "end_of_content_phrases": [
            "apply for this job", "submit application",
            "is an equal opportunity employer", "all rights reserved",
            "similar jobs", "people also viewed",
        ],
        "block_list_keywords": [
            "first name", "last name", "resume/cv", "email or phone", "password",
            "sign in", "join now", "privacy policy", "terms & conditions",
        ],
        "allow_list_sections": [],
    }
}


class Filter:
    """
    Handles intelligent, context-aware filtering and cleaning of
    markdown text from different job platforms.
    """

    def __init__(self):
        self.encoder = tiktoken.get_encoding("cl100k_base")

    def _log_token_stats(self, original_markdown, filtered_markdown, truncated=False):
        """Helper to compute and log token counts."""
        try:
            original_tokens = len(self.encoder.encode(original_markdown))
            filtered_tokens = len(self.encoder.encode(filtered_markdown))
            removed_tokens = original_tokens - filtered_tokens
            removed_percent = (
                (removed_tokens / original_tokens * 100) if original_tokens > 0 else 0
            )
            logger.info(
                f"Smart Filtering: Original={original_tokens} tokens, "
                f"Filtered={filtered_tokens} tokens "
                f"(Removed {removed_tokens} tokens, {removed_percent:.0f}%). "
                f"{'Truncated.' if truncated else 'Not truncated.'}"
            )
        except Exception as e:
            logger.warning(f"Could not compute token count: {e}")

    def _hard_cut(self, markdown, phrases):
        """
        Finds the *earliest* occurrence of any "end of content" phrase
        and truncates the document there.
        """
        markdown_lower = markdown.lower()
        cut_off_index = len(markdown) # Default to full length

        for phrase in phrases:
            found_index = markdown_lower.find(phrase)
            if found_index != -1 and found_index < cut_off_index:
                cut_off_index = found_index

        if cut_off_index < len(markdown):
            logger.info(
                f"Hard-Cut: Trimming {len(markdown) - cut_off_index} chars "
                f"after finding '{markdown[cut_off_index : cut_off_index + 30].strip()}...'."
            )
            return markdown[:cut_off_index]
        else:
            logger.info("Hard-Cut: No cut-off phrase found, processing full document.")
            return markdown

    def _filter_by_blocklist(self, markdown, block_list_keywords):
        """
        The original line-by-line filtering logic, now using a
        platform-specific block_list.
        """
        clean_lines = []
        for line in markdown.split("\n"):
            line_strip = line.strip()
            if not line_strip:
                continue

            line_lower = line_strip.lower()

            # Skip simple markdown artifacts
            if (
                line_strip.startswith("===") or
                line_strip.startswith("---") or
                line_strip.startswith("![Image")
            ):
                continue

            # Skip social share images
            if line_strip.startswith("[![Image") and "share on" in line_lower:
                continue
            
            # Skip list items that are just links/images
            line_lstrip = line_strip.lstrip()
            if line_lstrip.startswith(("*", "!", "[")):
                test_line = line_lstrip.lstrip("* ").lstrip()
                if test_line.startswith(("[", "![")):
                    continue

            # The main block-list check
            if any(junk in line_lower for junk in block_list_keywords):
                continue

            clean_lines.append(line)

        return "\n".join(clean_lines)

    def _extract_by_allowlist(self, markdown, allow_list_sections):
        """
        The new "intelligent" strategy. Finds markdown headers
        (##, ###, **, or plain text) that match the allow_list and extracts their content.
        """
        
        pattern_str = r"^(?:##|###)?\s*(?:\*\*)?\s*(" + "|".join(
            re.escape(s) for s in allow_list_sections
        ) + r")\s*(?:\*\*)?.*$"

        pattern = re.compile(pattern_str, re.IGNORECASE | re.MULTILINE)

        matches = list(pattern.finditer(markdown))
        if not matches:
            logger.warning("Allow-list strategy failed: No allowed sections found. "
                           "Consider falling back to block-list.")
            # We return an empty string, which the main function
            # can use as a signal to fall back to block-listing.
            return ""

        extracted_content = []
        for i, match in enumerate(matches):
            # Start of the content is the end of the header line
            start_index = match.end()
            
            # End of the content is the start of the next allowed header,
            # or the end of the document
            end_index = len(markdown)
            if i + 1 < len(matches):
                end_index = matches[i + 1].start()
            
            section_content = markdown[start_index:end_index].strip()
            
            # Add the header back in for context
            extracted_content.append(match.group(0)) # This is the full header line
            extracted_content.append(section_content)
            extracted_content.append("\n") # Add spacing

        return "\n".join(extracted_content)


    def filter_markdown(self, original_markdown, platform="default"):
        """
        Smartly filters markdown using a multi-stage, platform-aware process.
        
        :param original_markdown: The raw markdown text.
        :param platform: The source platform (e.g., 'linkedin', 'greenhouse', 'default').
        :return: Cleaned and possibly truncated markdown.
        """
        original_length = len(original_markdown)
        logger.info(
            f"Starting filter for platform: '{platform}'. "
            f"Original length: {original_length} chars."
        )

        # 1. Get platform-specific configuration
        config = PLATFORM_CONFIG.get(platform, PLATFORM_CONFIG["default"])
        strategy = config["strategy"]
        end_phrases = config["end_of_content_phrases"]
        block_list = config["block_list_keywords"]
        allow_list = config["allow_list_sections"]

        # 2. Universal Hard-Cut (using platform-specific phrases)
        # This removes all footers, "similar jobs" sections, etc., first.
        processed_text = self._hard_cut(original_markdown, end_phrases)

        # 3. Apply the chosen strategy
        filtered_markdown = ""
        if strategy == "allow_list" and allow_list:
            logger.info(f"Applying 'allow_list' strategy for {platform}.")
            filtered_markdown = self._extract_by_allowlist(processed_text, allow_list)
            
            # FALLBACK: If allow-list fails (returns empty), use block-list
            if not filtered_markdown.strip():
                logger.warning(
                    f"Allow-list for {platform} found no content. "
                    "Falling back to 'block_list' strategy."
                )
                filtered_markdown = self._filter_by_blocklist(processed_text, block_list)

        else:
            logger.info(f"Applying 'block_list' strategy for {platform}.")
            filtered_markdown = self._filter_by_blocklist(processed_text, block_list)

        # 4. Final Truncation & Logging
        filtered_length = len(filtered_markdown)
        truncated = False
        if filtered_length > MAX_CHAR_LIMIT:
            logger.warning(
                f"Warning: Smart-filtered size ({filtered_length} chars) exceeded limit. "
                f"Truncating to {MAX_CHAR_LIMIT} chars."
            )
            filtered_markdown = filtered_markdown[:MAX_CHAR_LIMIT]
            truncated = True
        
        self._log_token_stats(original_markdown, filtered_markdown, truncated)
        logger.info(f"Final filtered markdown: {filtered_markdown}")

        return filtered_markdown