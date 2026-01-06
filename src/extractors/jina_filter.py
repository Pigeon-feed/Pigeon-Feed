import tiktoken
import re
import time
from typing import List, Dict, Optional, Tuple
from src.config import logger
from src.extractors.platform_filters import PLATFORM_CONFIG

# --- CONSTANTS & PATTERNS ---
MAX_TOKEN_LIMIT = 500  # Strict Target

# 1. ENTITY REGEX (The "Must Haves")
# These are compiled globally to save CPU cycles.
# 1. ENTITY REGEX (The "Must Haves")
REGEX_PATTERNS = {
    # Money: Covers $100k, CA$120k, US$100k, 12LPA, £50k, 50,000, 20-30k
    "MONEY": re.compile(
        r'(?:\bUSD\b|\bEUR\b|\bGBP\b|\bCAD\b|\bAUD\b|\bSGD\b|CA\$|US\$|\$|€|£|₹|\bRs\.?|\bINR)\s*[\d,]+(?:[kK]|\s*LPA|\s*CPA|\s*Cr)?', 
        re.IGNORECASE
    ),
    
    # Experience: 2+ years, 3-5 yrs, 10 yoe, 5-8 Exp
    "EXP": re.compile(r'\b\d{1,2}\+?\s*[-–]?\s*\d{0,2}\s*(?:years|yrs|yoe|exp)\b', re.IGNORECASE),
    
    # Email: Standard extraction
    "EMAIL": re.compile(r'[\w\.-]+@[\w\.-]+\.\w+', re.IGNORECASE),
    
    # Job Type: Added "Permanent", "Temporary", "Volunteer"
    "JOB_TYPE": re.compile(
        r'\b(full-time|part-time|contract|hybrid|remote|onsite|freelance|internship|permanent|temporary)\b', 
        re.IGNORECASE
    ),
    
    # Header Heuristic: 
    "HEADER": re.compile(r'^(?!search|menu).{3,60}(?<![.,;])$', re.IGNORECASE)
}

GLOBAL_NOISE_PATTERNS = {
    # Social / Upsell
    "see who", "see how", "get advice", "am i a good fit", 
    "people also viewed", "similar jobs", "similar searches",
    "view profile", "direct message", "send inmail", "refer a friend",
    
    # UI Actions & Navigation
    "click here", "apply now", "apply on", "save job", "share this",
    "create alert", "get notified", "back to search", "skip to",
    "view all jobs", "browse jobs", "upload resume", "sign in", "log in",
    
    # Technical / Legal
    "powered by", "copyright", "all rights reserved", "privacy policy",
    "terms of service", "cookie settings", "accept all", "accessibility",
    "opens in a new tab", "vulnerability disclosure", "recaptcha"
}

class Filter:
    """
    The 'Ultimate Low-Resource Filter'.
    Uses Block Merging and Heuristic Zoning to extract high-signal JDs
    from raw InnerText or Markdown.
    """

    # --- SAFETY: Only initialize encoder ONCE per process ---
    _encoder = None

    def __init__(self):
        # 1. Load Tokenizer (Optional, for logging stats)
        if Filter._encoder is None:
            try:
                Filter._encoder = tiktoken.get_encoding("cl100k_base")
                logger.info("Tiktoken encoder loaded successfully", extra={
                    "service": "JinaFilter",
                    "event_category": "initialization"
                })
            except Exception as e:
                logger.error("Failed to load tiktoken encoding", extra={
                    "service": "JinaFilter",
                    "error": str(e),
                    "event_category": "initialization",
                    "status": "failed"
                })
                Filter._encoder = None
        self.encoder = Filter._encoder

        # 2. Contextual Keywords (Body Text Signals)
        # Used to rescue blocks that don't have hard entities but look relevant.
        self.context_keywords = {
            # Standard Signals
            "experience", "skills", "responsibilities", "qualification", 
            "requirements", "role", "duties", "description", "what you will do",
            
            # Tech Stack Signals
            "python", "java", "javascript", "typescript", "react", "node", "aws", 
            "docker", "kubernetes", "sql", "nosql", "ci/cd", "agile", "scrum",
            "frontend", "backend", "fullstack", "devops", "cloud", "machine learning",
            
            # Metadata Labels
            "seniority", "employment", "industry", "job function", "job type", 
            "work mode", "location", "salary", "compensation", "benefits", "perks",
            "reporting to", "team", "department"
        }

    def _clean_text_artifacts(self, text: str) -> str:
        """
        Phase 1: Normalization
        Fixes the messiness of innerText extraction.
        """
        # Replace non-breaking spaces and tabs
        text = text.replace('\u00a0', ' ').replace('\t', ' ')
        # Collapse multiple spaces
        text = re.sub(r' {2,}', ' ', text)
        # Collapse massive gaps (3+ newlines -> 2)
        text = re.sub(r'\n{3,}', '\n\n', text)
        return text.strip()

    def _pre_filter_noise(self, text: str, config: dict) -> str:
        """
        Phase 2: Pre-Filter Noise
        CRITICAL STEP: Removes strict noise lines *before* they can merge 
        with good content or poison the header buffer.
        """
        lines = text.split('\n')
        clean_lines = []
        
        # We use the blocklist to surgically remove lines
        bad_words = config.get("block_list_keywords", [])
        
        for line in lines:
            stripped = line.strip().lower()
            if not stripped:
                clean_lines.append("") # Keep spacing
                continue
            
            # If the line is short (< 80 chars) AND contains a bad word.
            if len(stripped) < 80 and any(bad in stripped for bad in bad_words):
                continue
                
            clean_lines.append(line)
            
        return "\n".join(clean_lines)

    def _merge_broken_lines(self, text: str) -> List[str]:
        """
        Phase 3: Block Assembly with 'Smart Separators'
        Merges broken lines but inserts hyphens for metadata to keep them distinct.
        """
        raw_lines = text.split('\n')
        merged_blocks = []
        
        # We use a string buffer so we can append with custom separators
        current_buffer = ""

        for line in raw_lines:
            stripped = line.strip()
            
            # 1. Empty Line = Hard Break (End of Paragraph)
            if not stripped:
                if current_buffer:
                    merged_blocks.append(current_buffer)
                    current_buffer = ""
                continue

            # 2. Logic to decide: FLUSH or MERGE?
            is_bullet = stripped.startswith(('-', '*', '•', '1.', '2.', '>'))
            
            if current_buffer:
                # Check how the previous line ended
                prev_ends_punct = current_buffer[-1] in {'.', '!', '?', ':'}
                
                # --- FLUSH CONDITION ---
                # If previous line was a complete sentence OR new line is a bullet -> New Block
                if prev_ends_punct or is_bullet:
                    merged_blocks.append(current_buffer)
                    current_buffer = stripped
                
                # --- MERGE CONDITION ---
                else:
                    is_short_prev = len(current_buffer) < 60
                    # Check if next line looks like a proper noun or value
                    starts_distinct = stripped[0].isupper() or stripped[0].isdigit() or stripped[0] == '$'
                    
                    if is_short_prev and starts_distinct:
                        separator = " - " 
                    else:
                        separator = " " 
                    
                    current_buffer += separator + stripped
            
            else:
                # Buffer empty, start new block
                current_buffer = stripped
        
        # Flush any remaining text
        if current_buffer:
            merged_blocks.append(current_buffer)
            
        return merged_blocks

    def _score_and_tag_block(self, block: str, platform_rules: dict, is_top_block: bool) -> Optional[str]:
        """
        Phase 4: Density Scoring & Tagging
        Strict evaluation. Short lines must 'earn' their place.
        """
        score = 0
        block_lower = block.lower()

        # 1. IMMEDIATE KILL (Secondary Blocklist Check)
        # Even after pre-filter, if a block is mostly noise, kill it.
        if any(bad in block_lower for bad in platform_rules.get("block_list_keywords", [])):
            # Only kill if it's short, otherwise we risk false positives in long text
            if len(block) < 100:
                return None

        # 2. ENTITY BOOST (The "Must Haves")
        tags = []
        if REGEX_PATTERNS["MONEY"].search(block): 
            score += 10
            tags.append("COMPENSATION")
        if REGEX_PATTERNS["EXP"].search(block): 
            score += 10
            tags.append("EXPERIENCE")
        if REGEX_PATTERNS["JOB_TYPE"].search(block): 
            score += 5
            tags.append("JOB_META")
        if REGEX_PATTERNS["EMAIL"].search(block): 
            score += 5
            
        # 3. HEADER DETECTION
        # We keep short lines if they look like headers ("Requirements")
        is_header = bool(REGEX_PATTERNS["HEADER"].match(block))
        if is_header:
            score += 2
            
        # 4. CONTEXTUAL KEYWORDS
        # If it has words like "Skills" or "Python", give it a small boost
        if any(k in block_lower for k in self.context_keywords):
            score += 1
            
        # 5. BULLET POINT BONUS
        # Lists are usually requirements/responsibilities
        if block.strip().startswith(('-', '*', '•')):
            score += 3

        # 6. TOP BLOCK SAFETY NET
        # Be lenient with the first few blocks (Company Name/Title often have 0 score)
        if is_top_block:
            score += 2

        # --- FINAL DECISION ---
        # Keep if Score > 0 OR if it's a Header
        if score > 0:
            # Prepend tags to help the LLM extract JSON later
            # e.g., "[COMPENSATION] Salary: $120k"
            tag_prefix = f"[{'|'.join(tags)}] " if tags else ""
            return tag_prefix + block
            
        return None

    def _log_token_stats(self, original_text: str, final_text: str):
        if not self.encoder:
            return
        try:
            original_tokens = len(self.encoder.encode(original_text))
            filtered_tokens = len(self.encoder.encode(final_text))
            removed_tokens = original_tokens - filtered_tokens
            removed_percent = (removed_tokens / original_tokens * 100) if original_tokens else 0
            truncated = len(final_text) > 2000
            logger.info(
                f"Smart Filtering: Original={original_tokens} tokens, "
                f"Filtered={filtered_tokens} tokens "
                f"(Removed {removed_tokens} tokens, {removed_percent:.0f}%). "
                f"{'Truncated.' if truncated else 'Not truncated.'}"
            )
        except Exception:
            pass

    def filter_text(self, raw_text: Optional[str], platform: str = "default", job_id: Optional[str] = None) -> str:
        """
        Main Pipeline Entry Point.
        Accepts raw innerText (or markdown) and returns a compressed string.
        """
        start_time = time.time()
        
        if not raw_text:
            logger.debug("Empty raw text provided", extra={
                "service": "JinaFilter",
                "event_category": "parsing"
            })
            return ""

        # --- SAFETY: Pre-flight length check (truncate garbage dumps) ---
        if len(raw_text) > 100_000:
            logger.warning("Input text exceeds maximum length, truncating", extra={
                "service": "JinaFilter",
                "input_length": len(raw_text),
                "truncated_to": 100000,
                "event_category": "parsing",
                "job_id": job_id
            })
            raw_text = raw_text[:100_000]

        # 0. Setup
        platform_key = platform.lower()
        config = PLATFORM_CONFIG[platform_key] if platform_key in PLATFORM_CONFIG else PLATFORM_CONFIG["default"]
        logger.info("Text filtering started", extra={
            "service": "JinaFilter",
            "platform": platform_key if platform_key in PLATFORM_CONFIG else "default",
            "input_length": len(raw_text),
            "event_category": "parsing",
            "job_id": job_id
        })
        
        # 1. Normalize
        text = self._clean_text_artifacts(raw_text)
        
        # 1.5 Start of Content Cut
        text_lower = text.lower()
        for start_phrase in config.get("start_of_content_phrases", []):
            start_idx = text_lower.find(start_phrase)
            if start_idx != -1:
                # Cut everything BEFORE the phrase + the phrase length
                # We add a small buffer (+1) to clean up newlines
                cut_point = start_idx + len(start_phrase)
                text = text[cut_point:].strip()
                # Re-calculate lower text for the next step (End Cut)
                text_lower = text.lower()
                break # Stop after the first valid start cut found
        
        # 2. PRE-FILTER NOISE (The Fix for "Poisoned Blocks")
        # Remove navigation junk BEFORE it merges with titles
        text = self._pre_filter_noise(text, config)
        
        # 3. Hard Footer Cut (Platform Specific)
        # This is the single most effective way to save tokens.
        text_lower = text.lower()
        earliest_cut = len(text)
        
        # Check specific "end phrases" from config
        for phrase in config.get("end_of_content_phrases", []):
            idx = text_lower.find(phrase)
            if idx != -1 and idx < earliest_cut:
                earliest_cut = idx
        
        # Perform the cut
        text = text[:earliest_cut]

        # 4. Block Analysis (The Core Logic)
        blocks = self._merge_broken_lines(text)
        kept_blocks = []
        
        # We allow the first 3 blocks to pass with lenient scoring (Title/Company area)
        # Since we ran pre-filter, these 3 blocks are now actual content, not "Login" buttons.
        header_buffer = 3 
        
        for i, block in enumerate(blocks):
            processed_block = self._score_and_tag_block(
                block, 
                config, 
                is_top_block=(i < header_buffer)
            )
            
            if processed_block:
                kept_blocks.append(processed_block)

        final_text = "\n\n".join(kept_blocks)
        
        # 5. Stats & Return
        self._log_token_stats(raw_text, final_text)
        
        # Safety Truncation if somehow we are still huge (rare with this logic)
        if len(final_text) > 4000:
            final_text = final_text[:4000]
            
        duration_ms = (time.time() - start_time) * 1000
        logger.info("Text filtering completed", extra={
            "service": "JinaFilter",
            "platform": platform_key if platform_key in PLATFORM_CONFIG else "default",
            "input_length": len(raw_text),
            "output_length": len(final_text),
            "blocks_kept": len(kept_blocks),
            "event_category": "parsing",
            "pipeline_stage": "extraction",
            "duration_ms": duration_ms,
            "status": "success",
            "job_id": job_id
        })
            
        return final_text