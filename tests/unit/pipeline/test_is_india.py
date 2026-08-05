"""Comprehensive tests for is_india() — the location gate used by ATS/Workday adapters.

Multi-pattern approach covering 150+ Indian city names (Tier 1-3 + legacy names +
abbreviations), all 28 states + 8 UTs, 80+ IT neighborhoods, 50+ tech parks/SEZs,
and India keywords.  Word-boundary matching prevents false positives (Indiana, etc.).
"""
import pytest
from src.pipeline.categorize import is_india


# =========================================================================
# 1. EXPLICIT INDIA KEYWORDS
# =========================================================================
class TestIndiaKeywords:
    @pytest.mark.parametrize("loc", [
        "India", "Bharat", "india", "INDIA",
        "Pan India", "Pan-India", "PanIndia",
        "Remote - India", "India - Remote",
        "Remote India", "India Remote",
        "India (Remote)", "Remote: India",
        "Remote - India", "MFA India, Remote",
        "Multiple Locations - India",
        "Any Location in India",
        "India WFH", "WFH India",
    ])
    def test_india_keywords_pass(self, loc):
        assert is_india(loc) is True, f"Expected PASS for '{loc}'"


# =========================================================================
# 2. TIER 1 CITIES — official + legacy + abbreviations
# =========================================================================
class TestTier1Cities:
    # NOTE: bare 2-3 letter airport codes (BLR/HYD/DEL/AMD/MAS/PAT/MER/...) were dropped from
    # the gate — as \b-bounded tokens they false-match non-India strings. Full city names only.
    @pytest.mark.parametrize("loc", [
        "Mumbai", "Bombay",
        "Bengaluru", "Bangalore",
        "Hyderabad", "Secunderabad", "Sec-bad", "Cyberabad",
        "Chennai", "Madras",
        "Delhi", "New Delhi",
        "Ahmedabad",
        "Kolkata", "Calcutta",
        "Pune", "Poona", "Puna",
        "Surat",
        "Jaipur",
        "Lucknow",
        "Kanpur", "Cawnpore",
        "Nagpur",
        "Indore",
        "Bhopal",
        "Visakhapatnam", "Vizag",
        "Patna",
        "Vadodara", "Baroda",
        "Ghaziabad",
        "Ludhiana",
        "Agra",
        "Nashik", "Nasik",
        "Faridabad",
        "Meerut",
        "Rajkot",
        "Varanasi", "Benares", "Kashi",
        "Srinagar",
        "Amritsar",
        "Prayagraj", "Allahabad",
        "Ranchi", "Coimbatore", "Kovai",
        "Vijayawada", "Bezawada",
        "Madurai", "Raipur", "Dhanbad",
        "Aurangabad", "Chhatrapati Sambhaji Nagar",
        "Navi Mumbai", "New Bombay",
        "Greater Noida",
    ])
    def test_tier1_passes(self, loc):
        assert is_india(loc) is True, f"Expected PASS for '{loc}'"


# =========================================================================
# 3. TIER 2 CITIES — common in job postings
# =========================================================================
class TestTier2Cities:
    @pytest.mark.parametrize("loc", [
        "Mysore", "Mysuru",
        "Hubli", "Hubballi", "Dharwad",
        "Mangalore", "Mangaluru",
        "Belgaum", "Belagavi",
        "Gulbarga", "Kalaburagi",
        "Davangere",
        "Kochi", "Cochin",
        "Kozhikode", "Calicut",
        "Thrissur", "Trichur",
        "Kollam", "Quilon",
        "Kannur", "Malappuram",
        "Warangal", "Hanamkonda",
        "Nizamabad", "Karimnagar",
        "Tiruchirappalli", "Trichy",
        "Tirunelveli",
        "Thanjavur", "Tanjore",
        "Salem", "Erode", "Vellore",
        "Tiruvannamalai", "Kumbakonam",
        "Jalandhar", "Patiala", "Hoshiarpur",
        "Udaipur", "Ajmer", "Bikaner", "Alwar",
        "Sri Ganganagar",
        "Cuttack", "Bhubaneswar",
        "Siliguri", "Durgapur", "Asansol",
        "Bardhaman", "Burdwan",
        "Jamshedpur", "Tatanagar", "Bokaro",
        "Guwahati",
        "Dehradun", "Haridwar",
        "Goa", "Panaji",
        "Thane", "Mohali", "Chandigarh", "Howrah",
        "Tirupati", "Tirupathi",
        "Guntur", "Nellore", "Kurnool", "Kakinada",
        "Rajahmundry", "Anantapur",
        "Sonipat", "Sonepat", "Rohtak", "Panipat",
        "Panchkula", "Ambala", "Karnal", "Hisar",
        "Gorakhpur", "Bareilly", "Aligarh",
        "Moradabad", "Saharanpur", "Jhansi", "Mathura",
        "Gaya", "Muzaffarpur",
        "Bhilai", "Durg", "Bilaspur",
        "Ujjain", "Sagar",
        "Solapur", "Kolhapur", "Sangli", "Nanded",
        "Amravati", "Bhiwandi",
        "Vasai", "Virar", "Satara", "Latur",
        "Jamnagar", "Bhavnagar", "Anand", "Nadiad",
        "Gwalior", "Jabalpur",
        "Noida", "Gurgaon", "Gurugram",
    ])
    def test_tier2_passes(self, loc):
        assert is_india(loc) is True, f"Expected PASS for '{loc}'"


# =========================================================================
# 4. ALL 28 STATES + 8 UTs
# =========================================================================
class TestStatesAndUTs:
    @pytest.mark.parametrize("loc", [
        "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar",
        "Chhattisgarh", "Goa", "Gujarat", "Haryana",
        "Himachal Pradesh", "Jharkhand", "Karnataka", "Kerala",
        "Madhya Pradesh", "Maharashtra", "Manipur", "Meghalaya",
        "Mizoram", "Nagaland", "Odisha", "Orissa",
        "Punjab", "Rajasthan", "Sikkim",
        "Tamil Nadu", "Telangana", "Tripura",
        "Uttar Pradesh", "Uttarakhand", "Uttaranchal", "West Bengal",
        # Union Territories
        "Chandigarh", "Pondicherry", "Puducherry",
        "Jammu", "Kashmir", "Ladakh",
    ])
    def test_states_pass(self, loc):
        assert is_india(loc) is True, f"Expected PASS for '{loc}'"


# =========================================================================
# 5. TECH PARKS / SEZs
# =========================================================================
class TestTechParks:
    @pytest.mark.parametrize("loc", [
        "Electronic City, Bangalore",
        "HITEC City, Hyderabad",
        "Manyata Tech Park, Bangalore",
        "ITPL, Bangalore",
        "Embassy TechVillage",
        "Bagmane Tech Park",
        "TIDEL Park, Chennai",
        "SIPCOT IT Park, Siruseri",
        "Rajiv Gandhi Infotech Park, Hinjewadi",
        "EON IT Park, Kharadi",
        "Magarpatta City, Pune",
        "Salt Lake Sector V, Kolkata",
        "Technopark, Trivandrum",
        "Infopark, Kochi",
        "SEEPZ, Andheri",
        "DLF Cyber City, Gurgaon",
        "Millennium Business Park, Navi Mumbai",
        "RMZ Ecospace",
        "Brigade Tech Gardens",
        "Prestige Tech Park",
        "Embassy Golf Links",
        "Olympia Tech Park, Guindy",
        "Crystal IT Park, Indore",
    ])
    def test_tech_parks_pass(self, loc):
        assert is_india(loc) is True, f"Expected PASS for '{loc}'"


# =========================================================================
# 6. NEIGHBORHOODS / AREAS
# =========================================================================
class TestNeighborhoods:
    @pytest.mark.parametrize("loc", [
        "Whitefield, Bangalore",
        "Koramangala, Bangalore",
        "HSR Layout, Bangalore",
        "Marathahalli, Bangalore",
        "Bellandur, Bangalore",
        "Sarjapur Road, Bangalore",
        "Electronic City Phase 1",
        "Andheri East, Mumbai",
        "Goregaon, Mumbai",
        "Powai, Mumbai",
        "BKC, Mumbai",
        "Lower Parel, Mumbai",
        "Navi Mumbai, CBD Belapur",
        "DLF Phase 2, Gurgaon",
        "Udyog Vihar, Gurgaon",
        "Sohna Road, Gurgaon",
        "Sector 62, Noida",
        "HITEC City, Hyderabad",
        "Madhapur, Hyderabad",
        "Gachibowli, Hyderabad",
        "Financial District, Hyderabad",
        "Kondapur, Hyderabad",
        "Kukatpally, Hyderabad",
        "Banjara Hills, Hyderabad",
        "OMR, Chennai",
        "Sholinganallur, Chennai",
        "Taramani, Chennai",
        "Porur, Chennai",
        "Velachery, Chennai",
        "Hinjewadi, Pune",
        "Kharadi, Pune",
        "Viman Nagar, Pune",
        "Baner, Pune",
        "Hadapsar, Pune",
        "Salt Lake Sector V, Kolkata",
        "New Town, Kolkata",
    ])
    def test_neighborhoods_pass(self, loc):
        assert is_india(loc) is True, f"Expected PASS for '{loc}'"


# =========================================================================
# 7. REAL-WORLD ATS FORMATS
# =========================================================================
class TestRealWorldFormats:
    @pytest.mark.parametrize("loc", [
        "Bengaluru, India",
        "Hyderabad, Telangana, India",
        "Pune, Maharashtra, India",
        "Mumbai, Maharashtra, India",
        "New Delhi, Delhi, India",
        "Gurgaon, Haryana, India",
        "Chennai, Tamil Nadu, India",
        "Kolkata, West Bengal, India",
        "Bangalore, Karnataka, India",
        "Navi Mumbai, Maharashtra, India",
        "Greater Noida, UP, India",
        "Secunderabad, Telangana, India",
        "Bengaluru Urban, Karnataka, India",
        "Hyderabad / Secunderabad",
        "NCR (Gurgaon)",
        "Delhi NCR",
        "Mumbai Metropolitan Region",
        "Pune - Hinjewadi Phase 3",
        "Bengaluru, Karnataka, India (APAC)",
        "Bengaluru, Karnataka, India (Hybrid)",
        "Bengaluru, Karnataka, India | Hybrid",
        "Bangalore, Hybrid",
        "Coimbatore/Bangalore/Remote",
        "Coimbatore, Hybrid",
        "Bangalore, Coimbatore",
        "Gurgaon/ Pune, India",
        "Gurgaon, Bangkok, Pune & Kuala Lumpur",
    ])
    def test_ats_formats_pass(self, loc):
        assert is_india(loc) is True, f"Expected PASS for '{loc}'"


# =========================================================================
# 8. MULTI-LOCATION STRINGS
# =========================================================================
class TestMultiLocation:
    @pytest.mark.parametrize("loc", [
        "Hyderabad, Bangalore",
        "Mumbai, Pune, Delhi",
        "Bangalore, Remote",
        "Remote, Hyderabad",
        "Pune, Mumbai, India",
        "Bengaluru / Pune / Hyderabad (Remote)",
        "India - Bengaluru; India - Pune",
        "India - Bengaluru; India - Chennai ; India - Gurugram; India - Hyderabad; India - Mumbai; India - Pune",
        "India - Bengaluru; India - Mumbai",
        "Mumbai, Pune",
        "Bangalore, Coimbatore",
    ])
    def test_multi_location_with_india_passes(self, loc):
        assert is_india(loc) is True, f"Expected PASS for '{loc}'"

    def test_multi_location_without_india_fails(self):
        assert is_india("San Francisco, New York") is False


# =========================================================================
# 9. REMOTE / HYBRID VARIANTS
# =========================================================================
class TestRemoteAndHybrid:
    @pytest.mark.parametrize("loc", [
        "Remote - India",
        "India - Remote",
        "Remote India",
        "India Remote",
        "India (Remote)",
        "Remote: India",
        "India - Remote",
    ])
    def test_remote_with_india_passes(self, loc):
        assert is_india(loc) is True, f"Expected PASS for '{loc}'"

    @pytest.mark.parametrize("loc", [
        "Hybrid - Bangalore",
        "Hybrid, Pune",
        "Bangalore (Hybrid)",
        "Hyderabad/Hybrid",
        "Bengaluru, Karnataka, India (Hybrid)",
    ])
    def test_hybrid_with_india_passes(self, loc):
        assert is_india(loc) is True, f"Expected PASS for '{loc}'"


# =========================================================================
# 10. FALSE POSITIVE PROTECTION
# =========================================================================
class TestFalsePositiveProtection:
    @pytest.mark.parametrize("loc", [
        "Indianapolis, IN",
        "Indiana, US",
        "Indiana",
        "Indiana, PA",
        "Indiana, USA",
    ])
    def test_indiana_not_false_positive(self, loc):
        assert is_india(loc) is False, f"False positive for '{loc}'"

    @pytest.mark.parametrize("loc", [
        "San Francisco, CA",
        "New York, NY",
        "Seattle, WA",
        "Austin, TX",
        "Chicago, IL",
        "London, UK",
        "Berlin, Germany",
        "Singapore",
        "Toronto, Canada",
        "Dubai, UAE",
        "Seoul, South Korea",
        "Tokyo, Japan",
        "Bangkok, Thailand",
        "São Paulo, Brazil",
        "Montréal, Quebec, Canada",
        "Malmö",
    ])
    def test_non_indian_locations_fail(self, loc):
        assert is_india(loc) is False, f"Expected FAIL for '{loc}'"

    @pytest.mark.parametrize("loc", [
        # confirmed leaks from the old bare airport-code tokens (del/amd/mas/pat/mer):
        "Del Mar, CA", "Del Rio, Texas", "Del Norte, CO", "Del Valle, TX",
        "AMD",                          # chip company, not Ahmedabad (amd)
        "Pat, France",                  # not Patna (pat)
        "Boulogne-sur-Mer, France",     # would have hit bare 'mer'
        "Mas, Catalonia",               # would have hit bare 'mas'
    ])
    def test_airport_code_tokens_not_false_positive(self, loc):
        assert is_india(loc) is False, f"False positive for '{loc}'"


# =========================================================================
# 11. EMPTY / NULL / SPECIAL
# =========================================================================
class TestEmptyAndSpecial:
    def test_empty_string(self):
        assert is_india("") is False

    def test_none(self):
        assert is_india(None) is False

    def test_whitespace_only(self):
        assert is_india("   ") is False


# =========================================================================
# 12. ACCENTED / UNICODE LOCATIONS
# =========================================================================
class TestAccentedLocations:
    @pytest.mark.parametrize("loc", [
        "São Paulo",
        "Montréal",
        "Malmö",
        "Zürich",
        "München",
        "Brasília",
        "México City",
    ])
    def test_accented_non_indian_fails(self, loc):
        assert is_india(loc) is False, f"Expected FAIL for '{loc}'"


# =========================================================================
# 13. EDGE CASES — ambiguous names
# =========================================================================
class TestAmbiguousNames:
    def test_salem_standalone(self):
        """'Salem' is a city in Tamil Nadu. Passes (Indian city)."""
        assert is_india("Salem") is True

    def test_go_standalone(self):
        """'Goa' passes (Indian state)."""
        assert is_india("Goa") is True

    def test_indore_standalone(self):
        assert is_india("Indore") is True

    def test_chicago_fails(self):
        """Not an Indian city."""
        assert is_india("Chicago") is False

    def test_aurangabad_both_names(self):
        """Both old and new names should pass."""
        assert is_india("Aurangabad") is True
        assert is_india("Chhatrapati Sambhaji Nagar") is True


# =========================================================================
# 14. COMPOUND / COMPLEX FORMATS
# =========================================================================
class TestCompoundFormats:
    @pytest.mark.parametrize("loc", [
        "Bangalore, India (Hybrid)",
        "Hyderabad (Hybrid)",
        "Pune (Remote)",
        "MFA India, Remote",
        "Mitratech India",
        "India - Bengaluru; India - Hyderabad; India - Pune",
        "Coimbatore/Bangalore/Remote",
        "Gurgaon, Bangkok, Pune & Kuala Lumpur",
        "Bucharest, Romania; Mumbai, India",
    ])
    def test_compound_formats_pass(self, loc):
        assert is_india(loc) is True, f"Expected PASS for '{loc}'"

    @pytest.mark.parametrize("loc", [
        "San Francisco, New York, Seattle",
        "Dublin, Ireland",
        "London, Dublin",
        "New York, San Francisco, Seattle, Chicago, US-Remote",
    ])
    def test_non_india_compound_fails(self, loc):
        assert is_india(loc) is False, f"Expected FAIL for '{loc}'"


# =========================================================================
# 10. GLOBAL REMOTE — jobs with no location barrier are India-eligible
# =========================================================================
class TestGlobalRemote:
    @pytest.mark.parametrize("loc", [
        "Global Remote",
        "Remote - Anywhere",
        "Remote, Anywhere",
        "Remote, Worldwide",
        "Remote, Global",
        "Anywhere in the world",
        "Anywhere in World",
        "Fully Remote - Worldwide",
        "Fully Remote, Global",
        "Remote - No Location",
        "Location: Anywhere",
        "Location: Global",
    ])
    def test_global_remote_passes(self, loc):
        assert is_india(loc) is True, f"Expected PASS for '{loc}'"

    @pytest.mark.parametrize("loc", [
        "US Remote",
        "Remote - US",
        "Remote, Europe",
        "Remote - UK",
        "EMEA Remote",
    ])
    def test_region_specific_remote_fails(self, loc):
        assert is_india(loc) is False, f"Expected FAIL for '{loc}'"


# =========================================================================
# INDEED'S STATE-CODE FORM  ("KA, IN")
# =========================================================================
class TestIndeedStateCodeLocations:
    """Indeed writes "KA, IN" when a posting carries no city. Measured 2026-08-05: none of the
    city, state or keyword patterns matched that shape, so is_india("KA, IN") was False.

    Nothing routes Indeed through this gate today, but ATS and Workday do, and any source that
    began emitting this shape would have had every job dropped as non-India -- the quietest
    possible way to lose an entire board.
    """

    @pytest.mark.parametrize("loc", ["KA, IN", "TN, IN", "MH, IN", "TS, IN", "DL, IN",
                                     "UP, IN", "WB, IN", "ka, in", "KL,IN", "GJ , IN"])
    def test_state_code_with_country_is_india(self, loc):
        assert is_india(loc) is True, f"Expected PASS for '{loc}'"

    @pytest.mark.parametrize("loc", ["KA", "TN", "OR", "CH", "LA", "AP"])
    def test_a_bare_code_is_not_enough(self, loc):
        """OR is Oregon, LA is Los Angeles, CH is Switzerland's ISO code. The ", IN" suffix is
        the only thing that makes a two-letter token safe to read as an Indian state -- the same
        reason bare airport codes were removed from the city list."""
        assert is_india(loc) is False, f"Expected FAIL for '{loc}'"

    @pytest.mark.parametrize("loc", ["CA, US", "TX, US", "NY, US", "ON, CA", "NSW, AU"])
    def test_foreign_state_codes_still_fail(self, loc):
        assert is_india(loc) is False, f"Expected FAIL for '{loc}'"

    def test_the_city_form_still_wins(self):
        assert is_india("Bengaluru, KA, IN") is True
