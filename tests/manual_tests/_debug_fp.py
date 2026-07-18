import sys, os
sys.path.insert(0, ".")
from src.pipeline.categorize import _CITY_RE, _STATES_RE, _INDIA_KEYWORD_RE
import unicodedata

def strip_accents(s):
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")

test_cases = [
    "San Francisco, CA", "New York, NY", "London, UK", "Indiana, US",
    "Chicago, IL", "Seattle, WA", "Berlin, Germany", "Singapore",
    "Toronto, Canada", "Dubai, UAE", "Seoul, South Korea", "Tokyo, Japan",
    "Bangkok, Thailand", "Mumbai", "Bangalore", "Sao Paulo, Brazil",
    "Malmo", "Zurich", "Munich", "Brasilia", "Mexico City",
]
for loc in test_cases:
    low = loc.lower()
    stripped = strip_accents(low)
    for v in [low, stripped]:
        m1 = _INDIA_KEYWORD_RE.search(v)
        m2 = _CITY_RE.search(v)
        m3 = _STATES_RE.search(v)
        if m1 or m2 or m3:
            match = m1 or m2 or m3
            print(f"FALSE POSITIVE: '{loc}' matched '{match.group()}' (variant: '{v}')")
            break
    else:
        print(f"OK: '{loc}' correctly fails")
