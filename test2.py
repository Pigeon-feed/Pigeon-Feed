import asyncio
import aiohttp
from src.fetchers.inner_text import Fetcher
# from src.services.job_discoverer import JobDiscovererService
# from src.services.job_worker import JobWorkerService
from src.extractors.jina_filter import Filter
from src.config import logger

# # jobs = JobDiscovererService()

# # asyncio.run(
# #     jobs.run_once()
# # )

# async def main():
#     """Main function to run the service in a continuous loop."""
#     sleep_duration = 60 * 5  # 5 minutes
#     while True:
#         try:
#             async with JobWorkerService() as service:
#                 await service.run_batch_once()
#         except Exception as e:
#             logger.error(f"Unexpected error in main loop: {e}", exc_info=True)

#         logger.info(f"Sleeping for {sleep_duration} seconds.")
#         await asyncio.sleep(sleep_duration)


# if __name__ == "__main__":
#     try:
#         asyncio.run(main())
#     except KeyboardInterrupt:
#         logger.info("AI job_worker service stopped by user.")

Filter_instance = Filter()

with open(r"temp_files/sample.md", "r", encoding="utf-8") as f:
    markdown_content = f.read()

filtered_markdown = Filter_instance.filter_text(
    markdown_content, platform="indeed"
)
print(F"FINAL MARKDOWN: \n{filtered_markdown}")

# from utils.extract_alerts_from_html import extract_and_store_alerts_from_html

# extract_and_store_alerts_from_html("temp_files/alerts.html")


# async def main():
#         async with aiohttp.ClientSession() as session:
#             fetcher = Fetcher(session)
#             url = "https://in.indeed.com/viewjob?jk=ee1a5d46b8e0548a"
#             content = await fetcher.get_icims_indeed_content(url)
#             if content:
#                 print("Fetched Content:")
#                 print(content)
#             else:
#                 print("Failed to fetch content.")

# asyncio.run(main())

import re
from src.fetchers.inner_text import Fetcher

fetcher = Fetcher(None) 
# Test regex parsing for Wellfound job titles
test_titles = [
    "Mobile Engineerat wisp • United States • Remote (Work from Home) - Wellfound"
]

for title in test_titles:
    clean_string = fetcher.parse_wellfound_job(title)
    print(f"Original: '{title}' => Cleaned: '{clean_string}'\n")

"""
emerging technologies and innovation
cybersecurity and risk management
data science and analyst
cloud, devops and infrastructure
product and project management
quality assurance and testing
software development and engineering
technology leadership and executive roles
"""


# import re
# import aiohttp
# import asyncio
# from urllib.parse import urlparse, urlunparse, parse_qs, urlencode
# from dataclasses import dataclass, field
# from typing import List, Optional
# def clean_remove_apply(url: str) -> str:
#     """
#     Removes '/apply' or '/application' suffixes and strips query params.
#     Used for Workday, Breezy, etc.
#     """
#     try:
#         parsed = urlparse(url)
#         # Remove trailing slash for consistency before regex
#         path = parsed.path.rstrip("/")
#         # Remove /apply or /people/apply etc.
#         clean_path = re.sub(r"/(apply|application|apply/.*)$", "", path, flags=re.IGNORECASE)
        
#         return urlunparse((parsed.scheme, parsed.netloc, clean_path, "", "", ""))
#     except Exception:
#         return url

# def clean_lever_url(url: str) -> str:
#     """
#     Optimized: Extracts Company and JobID using Regex.
#     Pattern: /company-slug/job-uuid
#     """
#     try:
#         parsed = urlparse(url)
#         # Matches /company-name/uuid (UUID is usually hex or alphanumeric with dashes)
#         # We capture the first two segments.
#         match = re.search(r"^/([^/]+)/([a-zA-Z0-9-]+)", parsed.path)
#         if match:
#             return urlunparse((parsed.scheme, parsed.netloc, f"/{match.group(1)}/{match.group(2)}", "", "", ""))
#         return url
#     except Exception:
#         return url
    
# def clean_icims_url(url: str) -> str:
#     """
#     iCIMS: 
#     1. Cleans to base path /jobs/<id>/<slug>/job
#     2. Appends specific browser-emulation query params.
#     """
#     try:
#         parsed = urlparse(url)
#         # Regex to capture up to /job (ignoring trailing slash or query)
#         match = re.search(r"(/jobs/\d+/[^/]+/job)", parsed.path)
#         if match:
#             clean_path = match.group(1)
#             # Default browser params as requested
#             params = {
#                 "mobile": "false",
#                 "width": "1200", # Generalized width
#                 "height": "500",
#                 "bga": "true",
#                 "needsRedirect": "false",
#                 "jan1offset": "330",
#                 "jun1offset": "330"
#             }
#             new_query = urlencode(params)
#             return urlunparse((parsed.scheme, parsed.netloc, clean_path, "", new_query, ""))
#         return url
#     except Exception:
#         return url

# def clean_indeed_url(url: str) -> str:
#     """
#     Indeed: Extracts 'jk' or 'vjk' ID and forces structure: /viewjob?jk=<ID>
#     This handles cases where the job ID is buried in a search URL.
#     """
#     try:
#         parsed = urlparse(url)
#         qs = parse_qs(parsed.query)
        
#         # Check for 'jk' or 'vjk' (vjk usually maps to jk in viewjob)
#         job_key = None
#         if "jk" in qs:
#             job_key = qs["jk"][0]
#         elif "vjk" in qs:
#             job_key = qs["vjk"][0]
            
#         if job_key:
#             # Reconstruct completely new URL
#             new_query = urlencode({"jk": job_key})
#             return urlunparse((parsed.scheme, parsed.netloc, "/viewjob", "", new_query, ""))
            
#         return url
#     except Exception:
#         return url

# def clean_oracle_url(url: str) -> str:
#     """
#     Oracle: Truncates everything after the job ID.
#     Format: .../sites/<site_id>/job/<job_id>
#     """
#     try:
#         parsed = urlparse(url)
#         # Match up to /job/<digits>
#         match = re.search(r"(.*?/job/\d+)", parsed.path)
#         if match:
#             return urlunparse((parsed.scheme, parsed.netloc, match.group(1), "", "", ""))
#         return url
#     except Exception:
#         return url

# def clean_zappyhire_url(url: str) -> str:
#     """
#     Zappyhire requires the 'job' query parameter.
#     We strip everything else but keep '?job=...'
#     """
#     try:
#         parsed = urlparse(url)
#         qs = parse_qs(parsed.query)
        
#         # If 'job' param exists, reconstruct URL with ONLY that param
#         if "job" in qs:
#             new_query = urlencode({"job": qs["job"][0]})
#             return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", new_query, ""))
            
#         # If no job param, just return base (validation will likely fail later)
#         return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))
#     except Exception:
#         return url
    
# def clean_keka_url(url: str) -> str:
#     """
#     Keka: Replaces /applyjob/ with /jobdetails/ to ensure we point to the description.
#     """
#     return url.replace("/applyjob/", "/jobdetails/")

# def clean_avature_url(url: str) -> str:
#     """
#     Avature:
#     1. Normalizes locales (e.g. /fr_CA/ -> /en_US/).
#     2. Preserves CRITICAL query params (folderId, pipelineId) but strips noise.
#     """
#     try:
#         parsed = urlparse(url)
#         path = parsed.path
#         query = parsed.query

#         # 1. Locale Fix: Replace any /xx_XX/ or /xx-XX/ at start with /en_US/
#         # Matches /fr_CA/, /en-GB/, etc.
#         path = re.sub(r"^/[a-z]{2}[-_][a-zA-Z]{2}/", "/en_US/", path)

#         # 2. Query Param Handling
#         # Job-Description and PipelineDetail require specific IDs in the query.
#         # JobDetail and FolderDetail usually have IDs in the path.
#         allowed_params = []
#         if "folderId" in query: allowed_params.append("folderId")
#         if "pipelineId" in query: allowed_params.append("pipelineId")
#         # Add projectId or jobId if you encounter them in future Avature variations
        
#         final_query = ""
#         if allowed_params:
#             qs = parse_qs(query)
#             # Filter query to only keep allowed keys
#             filtered_qs = {k: qs[k] for k in allowed_params if k in qs}
#             final_query = urlencode(filtered_qs, doseq=True)

#         return urlunparse((parsed.scheme, parsed.netloc, path, "", final_query, ""))
#     except Exception:
#         return url

# # --- CONFIGURATION ---

# @dataclass
# class PlatformConfig:
#     name: str
#     domain_keywords: List[str]
#     job_path_pattern: str 
#     cleaner_func: Optional[callable] = None

# PLATFORM_CONFIGS = {
#     "zohorecruit": PlatformConfig(
#         name="zohorecruit",
#         domain_keywords=["zohorecruit.in", "zohorecruit.com"],
#         # Matches: /jobs/Careers/<digits>/<slug>
#         job_path_pattern=r"^/jobs/[^/]+/\d+/.+$"
#     ),
#     "zappyhire": PlatformConfig(
#         name="zappyhire",
#         domain_keywords=["zappyhire.com"],
#         # Matches: /en/<company>/apply (Note: The job ID is in the query, handled by cleaner)
#         job_path_pattern=r"^/en/[^/]+/apply$",
#         cleaner_func=clean_zappyhire_url
#     ),
    
#     "workday": PlatformConfig(
#         name="workday",
#         domain_keywords=["myworkdayjobs.com"],
#         # Matches: (optional locale)/Company/job/Job-ID
#         # We use '.*' at the start to swallow the locale '/en-US' if present
#         job_path_pattern=r"^.*[a-zA-Z0-9]+/job/[^/]+$", 
#         cleaner_func=clean_remove_apply
#     ),
#     "lever": PlatformConfig(
#         name="lever",
#         domain_keywords=["lever.co"],
#         # Matches: /company/uuid
#         job_path_pattern=r"^/[^/]+/[0-9a-fA-F-]+/?$",
#         cleaner_func=clean_lever_url
#     ),
#     "breezy": PlatformConfig(
#         name="breezy",
#         domain_keywords=["breezy.hr"],
#         # Matches: /p/<hex>-<slug>
#         job_path_pattern=r"^/p/[0-9a-f]+-.+$",
#         cleaner_func=clean_remove_apply
#     ),
    
#     "freshteam": PlatformConfig(
#         name="freshteam",
#         domain_keywords=["freshteam.com"],
#         # Matches: /jobs/<id>/<slug>
#         job_path_pattern=r"^/jobs/[^/]+/[^/]+/?$"
#     ),

#     "workable": PlatformConfig(
#         name="workable",
#         domain_keywords=["workable.com"],
#         # Matches: /<company>/j/<shortcode>/
#         # clean_remove_apply handles the /apply removal before validation
#         job_path_pattern=r"^/[^/]+/j/[^/]+/?$",
#         cleaner_func=clean_remove_apply
#     ),

#     "keka": PlatformConfig(
#         name="keka",
#         domain_keywords=["keka.com"],
#         # Matches: /careers/jobdetails/<numeric_id>
#         # clean_keka_url swaps 'applyjob' for 'jobdetails' before this runs
#         job_path_pattern=r"^/careers/jobdetails/\d+/?$",
#         cleaner_func=clean_keka_url
#     ),

#     "ashby": PlatformConfig(
#         name="ashby",
#         domain_keywords=["ashbyhq.com"],
#         # Matches: /<company>/<uuid>
#         # clean_remove_apply handles /application removal
#         job_path_pattern=r"^/[^/]+/[0-9a-fA-F-]+/?$",
#         cleaner_func=clean_remove_apply
#     ),

#     "avature": PlatformConfig(
#         name="avature",
#         domain_keywords=["avature.net"],
#         # Loose pattern: Matches if path contains JobDetail, FolderDetail, etc.
#         # This allows different variations while excluding generic /SearchJobs
#         job_path_pattern=r".*?(JobDetail|FolderDetail|Job-Description|PipelineDetail).*",
#         cleaner_func=clean_avature_url
#     ),
    
#     "icims": PlatformConfig(
#         name="icims",
#         domain_keywords=["icims.com"],
#         # Matches: /jobs/<digits>/<slug>/job
#         job_path_pattern=r"^/jobs/\d+/[^/]+/job$",
#         cleaner_func=clean_icims_url
#     ),

#     "indeed": PlatformConfig(
#         name="indeed",
#         domain_keywords=["indeed.com", "indeed.in"],
#         # Matches: /viewjob (Since cleaner forces this path)
#         job_path_pattern=r"^/viewjob$", 
#         cleaner_func=clean_indeed_url
#     ),

#     "unstop": PlatformConfig(
#         name="unstop",
#         domain_keywords=["unstop.com"],
#         # Matches: /jobs/<slug>-<id> OR /internships/<slug>-<id>
#         job_path_pattern=r"^/(jobs|internships)/[^/]+-\d+$"
#     ),

#     "oracle": PlatformConfig(
#         name="oracle",
#         domain_keywords=["oraclecloud.com", "oracle.com"],
#         # Matches: .../sites/<site>/job/<id>
#         job_path_pattern=r"^.*/sites/[^/]+/job/\d+$",
#         cleaner_func=clean_oracle_url
#     ),

#     "smartrecruiters": PlatformConfig(
#         name="smartrecruiters",
#         domain_keywords=["smartrecruiters.com"],
#         # Matches: /<Company>/<digits>-<slug>
#         # Excludes /oneclick-ui/ because that path won't match <digits>-<slug> usually, 
#         # but to be safe, the pattern ensures the 2nd part starts with digits.
#         job_path_pattern=r"^/[^/]+/\d+-[^/]+$"
#     ),

#     "greenhouse": PlatformConfig(
#         name="greenhouse",
#         domain_keywords=["greenhouse.io"],
#         # Matches: /company-name/jobs/job-id
#         # job-id can be numeric or alphanumeric
#         job_path_pattern=r"^/[^/]+/jobs/\d+$",
#         cleaner_func=None # Do not use the lever cleaner here
#     ),
    
#     "naukri": PlatformConfig(
#         name="naukri",
#         domain_keywords=["naukri.com"],
#         # Matches: /job-listings-<slug>-<digits>
#         # We ensure it starts with 'job-listings-' and ends with digits (Job ID)
#         job_path_pattern=r"^/job-listings-.+\d+$"
#     ),
    
#     "other": PlatformConfig(
#         name="other",
#         domain_keywords=[],
#         job_path_pattern=r".*"
#     )
# }

# # --- 3. PROCESSOR CLASS (MOCK) ---

# class JobFeedProcessor:
#     def __init__(self):
#         pass # No session needed for this test

#     def _detect_platform_config(self, url: str) -> PlatformConfig:
#         hostname = urlparse(url).hostname
#         if not hostname: return PLATFORM_CONFIGS["other"]
#         hostname = hostname.lower()
#         for key, config in PLATFORM_CONFIGS.items():
#             if key == "other": continue
#             for keyword in config.domain_keywords:
#                 if keyword in hostname: return config
#         return PLATFORM_CONFIGS["other"]

#     def validate_and_clean_url(self, url: str) -> Optional[str]:
#         try:
#             config = self._detect_platform_config(url)
#             clean_url = url
            
#             if config.cleaner_func:
#                 clean_url = config.cleaner_func(url)
#             else:
#                 # Default clean: strip query/fragment
#                 parsed = urlparse(url)
#                 clean_url = urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))
            
#             # Naukri Hack: Ensure 'job-listings' urls don't get query params stripped if we didn't define a cleaner
#             # (Actually Naukri doesn't need params for the job link itself, so standard strip is fine)

#             parsed_clean = urlparse(clean_url)
#             if not re.match(config.job_path_pattern, parsed_clean.path):
#                 return None 
#             return clean_url
#         except Exception as e:
#             print(f"Error: {e}")
#             return None

# # --- 4. TEST RUNNER ---

# def run_tests():
#     processor = JobFeedProcessor()
    
#     # Format: (URL, Expected Status)
#     test_urls = [
#         # ZOHO
#         ("https://mietjammu.zohorecruit.in/jobs/Careers/132329000002477207/IT-Analyst", "Valid"),
#         ("https://itcportal.zohorecruit.in/jobs/Careers", "Invalid"),
        
#         # ZAPPYHIRE
#         ("https://recruitcareers.zappyhire.com/en/soffit/apply?job=860", "Valid"),
#         ("https://recruitcareers.zappyhire.com/en/carerevenue", "Invalid"),
        
#         # WORKDAY
#         ("https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/Global-Trade-Compliance--Analyst_JR2006249/apply", "Valid"), # Should strip apply
#         ("https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/Global-Trade-Compliance--Analyst_JR2006249", "Valid"),

#         # LEVER
#         ("https://jobs.lever.co/xsolla/d9b3ab79-3dc4-47e4-98ac-57c06f44a355", "Valid"),
#         ("https://jobs.lever.co/bluespace?workplaceType=hybrid", "Invalid"),

#         # BREEZY
#         ("https://matroid.breezy.hr/p/7c46abc28f6b-accountant/apply", "Valid"), # Should strip apply
#         ("https://matroid.breezy.hr/", "Invalid"),

#         # FRESHTEAM
#         ("https://bravestechnologies.freshteam.com/jobs/js_1wescnInU/associate-infrastructure-engineer", "Valid"),
#         ("https://bravestechnologies.freshteam.com/jobs", "Invalid"),

#         # WORKABLE
#         ("https://apply.workable.com/toloka-ai/j/2D0E77C01A/apply/", "Valid"), # Should strip apply
#         ("https://apply.workable.com/toloka-ai/", "Invalid"),

#         # KEKA
#         ("https://webklipper.keka.com/careers/applyjob/50315", "Valid"), # Should convert to jobdetails
#         ("https://webklipper.keka.com/careers/", "Invalid"),

#         # ASHBY
#         ("https://jobs.ashbyhq.com/silver/6968cedf-06e3-410c-a930-4c3be71318e1/application", "Valid"),
#         ("https://jobs.ashbyhq.com/silver", "Invalid"),

#         # AVATURE
#         ("https://bloomberg.avature.net/careers/JobDetail/Project-Manager/16527", "Valid"),
#         ("https://bloomberg.avature.net/careers/", "Invalid"),
#         ("https://premium.avature.net/fr_CA/jobs/PipelineDetail?pipelineId=73492", "Valid"), # Should fix locale

#         # ICIMS
#         ("https://careers-sentinel.icims.com/jobs/4915/servicenow-developer/job", "Valid"),
#         ("https://developer-community.icims.com/search?page=11", "Invalid"),

#         # INDEED
#         ("https://in.indeed.com/viewjob?jk=e9f65f6a955fd116", "Valid"),
#         ("https://in.indeed.com/q-web-developer-jobs.html?vjk=81b45697be3ff080", "Valid"), # Should extract vjk
#         ("https://in.indeed.com/q-crawling-developer-jobs.html", "Invalid"),

#         # UNSTOP
#         ("https://unstop.com/internships/campus-ambassador-internship-pregrad-1618717", "Valid"),
#         ("https://unstop.com/internships?quickApply=true", "Invalid"),

#         # ORACLE
#         ("https://fa-evmr-saasfaprod1.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/24594/apply/email", "Valid"), # Should truncate
#         ("https://eeho.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/jobsearch/jobs", "Invalid"),

#         # SMARTRECRUITERS
#         ("https://jobs.smartrecruiters.com/BETSOL/744000098578615-full-stack-application-developer", "Valid"),
#         ("https://careers.smartrecruiters.com/BETSOL", "Invalid"),

#         # GREENHOUSE
#         ("https://job-boards.greenhouse.io/distantjob/jobs/8173090002", "Valid"),
#         ("https://job-boards.greenhouse.io/capco/", "Invalid"),

#         # NAUKRI (NEW)
#         ("https://www.naukri.com/job-listings-java-technical-lead-aspire-systems-india-p-ltd-kochi-hyderabad-bengaluru-6-to-10-years-050126905169", "Valid"),
#         ("https://www.naukri.com/junior-java-developer-jobs-in-mangalore", "Invalid"),
#         ("https://www.naukri.com/software-developer-jobs?k=software", "Invalid")
#     ]

#     print(f"{'PLATFORM':<15} | {'STATUS':<10} | {'URL (Cleaned)':<50}")
#     print("-" * 100)

#     for url, expected in test_urls:
#         result = processor.validate_and_clean_url(url)
#         status = "Valid" if result else "Invalid"
        
#         # Visual check
#         color = "\033[92m" if status == expected else "\033[91m" # Green if match expected, Red if fail
#         clean_display = result if result else "None"
        
#         platform = processor._detect_platform_config(url).name
#         print(f"{color}{platform:<15} | {status:<10} | {clean_display[:60]}...\033[0m")

# if __name__ == "__main__":
#     run_tests()

# import oci
# import base64

# # Use Instance Principals for authentication
# signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
# client = oci.secrets.SecretsClient({}, signer=signer)

# # Replace with your Secret OCID
# secret_id = "ocid1.vaultsecret.oc1.ap-hyderabad-1.amaaaaaas6smllaa5cu7zfpbsx6jwzs2hnxoukq2xmnwdttklubual4ql3dq"
# response = client.get_secret_bundle(secret_id)

# # Decode the base64 content
# base64_payload = response.data.secret_bundle_content.content
# secret_content = base64.b64decode(base64_payload).decode('utf-8')

# print(f"Secret value: {secret_content}")



# =============================================================================
# PROMPT FOR CREATING CONTEXT SYSTEM FOR AI AGENTS
"""
You are an expert Software Architect and AI Operations Engineer. Your task is to design and generate a hyper-efficient, lean documentation system for this project specifically designed to be read by AI coding agents (like Cursor, Windsurf, or CLI agents). 

I need a "Hub-and-Spoke" context system.

### PHASE 1: Design & Plan
First, analyze my project structure and propose a documentation architecture. 
1. The Hub: A root file (e.g., `.ai/agent.md`) that acts as the master context and table of contents.
2. The Spokes: Module-specific markdown files (e.g., `.ai/modules/auth.md`, `.ai/modules/database.md`).

Output a brief plan detailing:
- The exact file tree you will create inside an `.ai/` directory.
- A 1-sentence summary of what will be in each file.
Wait for my approval before moving to Phase 2.

### PHASE 2: Execution & Constraints
Once I approve the plan, generate the actual Markdown content for each file. 

CRITICAL CONSTRAINTS FOR THE MARKDOWN FILES:
- **Zero Bloat:** Do not include greetings, fluff, or generic coding advice (e.g., "write clean code"). AIs already know how to code. 
- **High Information Density:** Use bullet points, strict directory paths, and minimal prose.
- **Context Routing:** The root `agent.md` MUST explicitly tell the AI *when* to look at other files. (Example: "If working on user login, you MUST read `.ai/modules/auth.md` before writing code").
- **State the Tech Stack:** Exact versions of frameworks, languages, and core libraries must be in the root file.
- **Architectural Rules:** State whether we use functional components, OOP, specific state management, or specific error handling patterns.

### Template for Root `agent.md`:
# Project Overview
[1-2 sentences on what the app does]

# Tech Stack
- [Framework/Language + Version]
- [Database]

# Architecture & Rules
- [Core pattern used]
- [Global error handling rule]

# Context Map (CRITICAL)
- **Authentication/Users:** -> Read `.ai/modules/auth.md`
- **Billing/Payments:** -> Read `.ai/modules/billing.md`
- [Add relevant modules based on my project]

Please begin Phase 1 by analyzing my project and providing the proposed file structure.
"""
