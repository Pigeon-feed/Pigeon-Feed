import json
from collections import Counter

with open("tests/manual_tests/location_filter_report.json") as f:
    data = json.load(f)

# InMobi detailed
print("=== InMobi: ALL unique locations ===")
inmobi = [j for j in data if "inmobi" in j["company"].lower()]
loc_cnt = Counter(j["location"] for j in inmobi)
for loc, cnt in loc_cnt.most_common():
    is_in = any(j["is_india"] for j in inmobi if j["location"] == loc)
    m = "PASS" if is_in else "FAIL"
    print(f'  [{m}] {cnt:>3}x "{loc}"')

print("\n=== Glance: ALL unique locations ===")
glance = [j for j in data if "glance" in j["company"].lower()]
loc_cnt = Counter(j["location"] for j in glance)
for loc, cnt in loc_cnt.most_common():
    is_in = any(j["is_india"] for j in glance if j["location"] == loc)
    m = "PASS" if is_in else "FAIL"
    print(f'  [{m}] {cnt:>3}x "{loc}"')

print("\n=== Coupang: ALL unique locations ===")
coupang = [j for j in data if "coupang" in j["company"].lower()]
loc_cnt = Counter(j["location"] for j in coupang)
for loc, cnt in loc_cnt.most_common():
    is_in = any(j["is_india"] for j in coupang if j["location"] == loc)
    m = "PASS" if is_in else "FAIL"
    print(f'  [{m}] {cnt:>3}x "{loc}"')

print("\n=== Stripe: ALL unique locations ===")
stripe = [j for j in data if "stripe" in j["company"].lower()]
loc_cnt = Counter(j["location"] for j in stripe)
for loc, cnt in loc_cnt.most_common():
    is_in = any(j["is_india"] for j in stripe if j["location"] == loc)
    m = "PASS" if is_in else "FAIL"
    print(f'  [{m}] {cnt:>3}x "{loc}"')

# Capco (biggest board)
print("\n=== Capco: ALL unique locations ===")
capco = [j for j in data if "capco" in j["company"].lower()]
loc_cnt = Counter(j["location"] for j in capco)
for loc, cnt in loc_cnt.most_common():
    is_in = any(j["is_india"] for j in capco if j["location"] == loc)
    m = "PASS" if is_in else "FAIL"
    print(f'  [{m}] {cnt:>3}x "{loc}"')

# All PASS locations
print("\n=== ALL unique PASS locations ===")
passed = [j for j in data if j["is_india"]]
pass_locs = Counter(j["location"] for j in passed)
for loc, cnt in pass_locs.most_common():
    print(f'  {cnt:>3}x "{loc}"')

# All FAIL locations
print(f"\n=== ALL unique FAIL locations ({len(set(j['location'] for j in data if not j['is_india']))} unique) ===")
failed = [j for j in data if not j["is_india"]]
fail_locs = Counter(j["location"] for j in failed)
for loc, cnt in fail_locs.most_common():
    print(f'  {cnt:>3}x "{loc}"')
