import json

with open("tests/manual_tests/location_filter_report.json") as f:
    data = json.load(f)

# N/A locations
na = [j for j in data if j["location"].strip() in ("N/A", "n/a", "")]
print("=== N/A / empty locations ===")
for j in na[:20]:
    m = "PASS" if j["is_india"] else "FAIL"
    print(f'  [{m}] company={j["company"]}, title={j["title"][:60]}, board={j["board"]}')

# Remote standalone
remote = [j for j in data if j["location"].strip().lower() in ("remote", "wfh", "work from home", "fully remote", "anywhere")]
print(f"\n=== Standalone REMOTE/WFH ({len(remote)} jobs) ===")
for j in remote[:20]:
    m = "PASS" if j["is_india"] else "FAIL"
    print(f'  [{m}] company={j["company"]}, title={j["title"][:60]}, board={j["board"]}')

# Check India-adjacent failures
print(f"\n=== Potentially missed India locations (city name but FAIL) ===")
india_cities = ["pune", "chennai", "delhi", "gurgaon", "noida", "coimbatore", "kolkata",
                "ahmedabad", "jaipur", "indore", "lucknow", "chandigarh", "thiruvananthapuram",
                "vishakhapatnam", "bhubaneswar", "mangalore", "mysore", "nagpur", "surat",
                "vizag", "tiruchirapalli", "madurai", "guwahati", "patna", "raipur",
                "dehradun", " shimla", "manali"]
for j in data:
    loc = j["location"].lower()
    if not j["is_india"] and any(c in loc for c in india_cities):
        print(f'  FAIL: "{j["location"]}" company={j["company"]}, title={j["title"][:50]}')

# Company-level analysis
print(f"\n=== Company breakdown (top 15 by job count) ===")
from collections import Counter
co_counts = Counter(j["company"] for j in data)
for co, cnt in co_counts.most_common(15):
    co_jobs = [j for j in data if j["company"] == co]
    india = sum(1 for j in co_jobs if j["is_india"])
    print(f"  {co}: {cnt} jobs, {india} pass India filter")

# All locations that contain "india" but FAIL
print(f"\n=== Locations containing 'india' that FAIL (should never happen) ===")
for j in data:
    if "india" in j["location"].lower() and not j["is_india"]:
        print(f'  FAIL: "{j["location"]}" company={j["company"]}')

# All unique FAIL locations from Indian companies
print(f"\n=== All unique FAIL locations from known Indian companies ===")
known_indian = ["inmobi", "glance", "coupang"]
for j in data:
    board_slug = j["board"].split(":")[1] if ":" in j["board"] else ""
    if board_slug in known_indian and not j["is_india"]:
        print(f'  FAIL: board={j["board"]}, loc="{j["location"]}", title={j["title"][:50]}')
