"""Versioned, source-specific discovery vocabulary for cross-domain calibration.

These strings are retrieval probes, never job labels. New non-tech terms deliberately start at
country level so widening does not multiply every role across every city before marginal yield is
known. The listing registry preserves their state and polling history across deploys.
"""

QUERY_VOCABULARY_VERSION = "cross-domain-queries/2026-09-05-v1"

# Shared concepts, expressed separately per platform below so one site's measured decisions never
# silently spill into another site's request budget.
_BUSINESS = [
    "sales executive", "business development manager", "account manager",
    "inside sales representative", "pre sales consultant", "customer success manager",
    "digital marketing executive", "content writer", "seo specialist",
    "social media manager", "brand manager", "marketing analyst",
    "hr generalist", "recruiter", "talent acquisition specialist", "hr operations",
    "accountant", "financial analyst", "auditor", "operations executive",
    "supply chain analyst", "procurement analyst",
]

_ENGINEERING_AND_SERVICES = [
    "mechanical engineer", "civil engineer", "electrical engineer", "chemical engineer",
    "manufacturing engineer", "maintenance engineer",
    "nurse", "pharmacist", "physiotherapist", "medical officer",
    "teacher", "lecturer", "academic counselor", "instructional designer",
    "legal counsel", "paralegal", "hotel manager", "chef",
]

SITE_ROLE_PROBES = {
    "indeed": list(_BUSINESS + _ENGINEERING_AND_SERVICES),
    "linkedin": list(_BUSINESS + _ENGINEERING_AND_SERVICES + [
        "finance manager", "human resources manager", "sales operations analyst",
        "research analyst"]),
    "naukri": list(_BUSINESS + _ENGINEERING_AND_SERVICES + [
        "finance manager", "human resources manager", "sales operations analyst"]),
}

# Candidate source-native slugs. They stay explicit and source-specific because both platforms
# have historically returned generic fallback listings for plausible-but-invalid slugs. Their
# registry state is ``probe`` until reviewed evidence promotes them.
CUTSHORT_ROLE_PROBES = [
    "sales", "business-development", "digital-marketing", "content-writing",
    "human-resources", "recruitment", "finance", "operations", "supply-chain",
]

INTERNSHALA_JOB_PROBES = [
    "sales-jobs", "business-development-jobs", "digital-marketing-jobs",
    "content-writing-jobs", "human-resources-jobs", "recruitment-jobs",
    "finance-jobs", "accounting-jobs", "operations-jobs", "supply-chain-management-jobs",
    "mechanical-jobs", "civil-jobs", "electrical-jobs",
]

INTERNSHALA_INTERNSHIP_PROBES = [
    "sales-internship", "business-development-internship", "digital-marketing-internship",
    "content-writing-internship", "human-resources-internship", "recruitment-internship",
    "finance-internship", "accounting-internship", "operations-internship",
    "supply-chain-management-internship", "mechanical-internship", "civil-internship",
    "electrical-internship",
]


def role_id_for_query(value: str) -> str:
    """Stable provisional ID used for coverage reports until Phase 3 ontology IDs land."""
    return "query." + "_".join(str(value).strip().lower().replace("/", " ").split())
