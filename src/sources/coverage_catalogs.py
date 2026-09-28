"""Versioned source-owned discovery backbones.

These values describe *where to retrieve*, never what occupation a job belongs to.  Every
result is still judged from its own title and employer evidence.  Narrow keyword/skill routes
remain bounded, delivery-disabled controls until repeated residual-yield reports justify keeping
or retiring them.
"""

COVERAGE_CATALOG_VERSION = "coverage-backbones/2026-09-20-v1"

# LinkedIn's one-country blank feed saturates.  States/union territories are the first stable
# hierarchy level; a later catalog version may split only a repeatedly saturated state into
# metros.  India itself remains a shadow nationwide/remote control.
LINKEDIN_GEO_SHARDS = (
    "Andhra Pradesh, India", "Arunachal Pradesh, India", "Assam, India",
    "Bihar, India", "Chhattisgarh, India", "Goa, India", "Gujarat, India",
    "Haryana, India", "Himachal Pradesh, India", "Jharkhand, India",
    "Karnataka, India", "Kerala, India", "Madhya Pradesh, India",
    "Maharashtra, India", "Manipur, India", "Meghalaya, India", "Mizoram, India",
    "Nagaland, India", "Odisha, India", "Punjab, India", "Rajasthan, India",
    "Sikkim, India", "Tamil Nadu, India", "Telangana, India", "Tripura, India",
    "Uttar Pradesh, India", "Uttarakhand, India", "West Bengal, India",
    "Andaman and Nicobar Islands, India", "Chandigarh, India",
    "Dadra and Nagar Haveli and Daman and Diu, India", "Delhi, India",
    "Jammu and Kashmir, India", "Ladakh, India", "Lakshadweep, India",
    "Puducherry, India",
)

# Cutshort's official broad/tag/no-skill union from the accepted catalog snapshot.
CUTSHORT_BROAD_SLUGS = (
    "administration-jobs", "backend-developer-jobs", "business-developer-jobs",
    "frontend-developer-jobs", "graphic-designer-jobs", "marketing-sales-jobs",
    "product-based-company-jobs", "product-manager-jobs",
    "qa-automation-testing-jobs", "qa-software-testing-jobs",
    "remote-frontend-developer-jobs", "remote-jobs",
    "remote-qa-software-testing-jobs", "remote-startup-jobs", "startup-jobs",
    "technology-management-jobs", "ui-designer-jobs", "ux-design-jobs",
)

CUTSHORT_CANONICAL_REPLACEMENTS = {
    "android": "android-developer",
    "ios": "ios-developer",
    "machine-learning": "machine-learning-ml",
    "qa-automation": "qa-automation-testing",
    "testing": "qa-software-testing",
    "fullstack": "fullstack-developer",
    "human-resources": "human-resources-hr",
    "supply-chain": "supply-chain-management-scm",
}

# The accepted native Internshala taxonomy baseline.  Generic roots are retained separately as
# canary/supplemental streams.  A future catalog refresh must version and atomically reconcile a
# complete replacement; it must never append an unreviewed plausible slug because Internshala
# serves its generic page for unknown slugs.
INTERNSHALA_JOB_CATEGORIES = (
    "accounts-jobs", "acting-jobs", "analytics-jobs", "architecture-jobs",
    "artificial-intelligence-jobs", "bank-jobs", "business-development-jobs",
    "chartered-accountancy-jobs", "chemical-engineering-jobs", "civil-jobs",
    "cloud-computing-jobs", "computer-science-jobs", "content-writing-jobs",
    "customer-service-jobs", "cyber-security-jobs", "data-analyst-jobs",
    "data-science-jobs", "design-jobs", "digital-marketing-jobs", "education-jobs",
    "electrical-jobs", "electronics-jobs", "engineering-jobs", "finance-jobs",
    "full-stack-development-jobs", "graphic-design-jobs", "hospitality-jobs",
    "human-resources-jobs", "information-technology-jobs", "java-jobs",
    "law-jobs", "machine-learning-jobs", "marketing-jobs", "mechanical-jobs",
    "mobile-app-development-jobs", "network-engineer-jobs", "operations-jobs",
    "pharmaceutical-jobs", "product-management-jobs", "programming-jobs",
    "python-jobs", "recruitment-jobs", "sales-jobs", "social-media-marketing-jobs",
    "software-development-jobs", "supply-chain-management-jobs", "teaching-jobs",
    "ui-ux-designer-jobs", "web-developer-jobs", "web-development-jobs",
)

INTERNSHALA_INTERNSHIP_CATEGORIES = (
    "accounting-internship", "acting-internship", "analytics-internship",
    "architecture-internship", "artificial-intelligence-internship",
    "business-development-internship", "chartered-accountancy-internship",
    "chemical-engineering-internship", "civil-internship", "cloud-computing-internship",
    "computer-science-internship", "content-writing-internship",
    "customer-service-internship", "cyber-security-internship",
    "data-analytics-internship", "data-science-internship", "design-internship",
    "digital-marketing-internship", "electrical-internship", "electronics-internship",
    "engineering-internship", "finance-internship", "flutter-internship",
    "full-stack-development-internship", "game-development-internship",
    "graphic-design-internship", "hospitality-internship", "human-resources-internship",
    "ios-app-development-internship", "java-internship", "javascript-internship",
    "law-internship", "machine-learning-internship", "marketing-internship",
    "mechanical-internship", "mobile-app-development-internship",
    "node-js-internship", "operations-internship", "pharmaceutical-internship",
    "product-management-internship", "programming-internship", "python-django-internship",
    "react-internship", "recruitment-internship", "sales-internship",
    "social-media-marketing-internship", "software-development-internship",
    "supply-chain-management-internship", "teaching-internship",
    "ui-ux-design-internship", "web-development-internship",
)
