"""India-gate coverage and locality canonicalisation. (2026-08-27 audit)

Two separate jobs, and the separation is the point:

  `is_india`           -- RECALL. It runs at FETCH time on ATS and Workday, so a city it does
                          not know is a job dropped before it is ever stored: no counter, no
                          log line, nothing in the corpus to notice it by. Measured against a
                          254-name list of India's larger cities and IT districts, it missed
                          107 of them (42%).
  `normalize_location` -- TRUTHFUL NAMING. A locality is folded to its metro because it IS
                          that metro; a separate city keeps its own name, because calling
                          Ahmedabad "Mumbai" would be a lie and the honest fix for it is an
                          onboarding option.
"""
import pytest

from src.pipeline.categorize import is_india
from src.pipeline.normalize import normalize_location


class TestIsIndiaKnowsTheCountry:
    @pytest.mark.parametrize("city", [
        # Larger cities the gate did not recognise before the audit
        "Kota", "Jodhpur", "Gandhinagar", "Tiruppur", "Rourkela", "Bellary", "Bathinda",
        "Dhule", "Firozabad", "Imphal", "Aizawl", "Agartala", "Kharagpur", "Hosur", "Vapi",
        "Sanand", "Mundra", "Chittoor", "Khammam", "Ramagundam", "Shivamogga", "Tumkur",
        "Davanagere", "Raichur", "Bidar", "Junagadh", "Ratlam", "Satna", "Korba",
        "Berhampur", "Eluru", "Ongole", "Mirzapur", "Bulandshahr", "Muzaffarnagar",
        "Begusarai", "Purnia", "Darbhanga", "Bhiwani", "Yamunanagar", "Shillong",
        "Dibrugarh", "Thoothukudi", "Nagercoil", "Dindigul", "Pallavaram", "Avadi",
        # IT districts and industrial towns that appear as the whole location string
        "Nanakramguda", "Kokapet", "Tellapur", "Pimpri-Chinchwad", "Sriperumbudur",
        "Oragadam", "Manesar", "Chakan", "Talegaon", "Greater Noida", "Gautam Budh Nagar",
    ])
    def test_recognised(self, city):
        assert is_india(city) is True, city

    @pytest.mark.parametrize("city", [
        "Bangalore", "Bengaluru", "Hyderabad", "Mumbai", "Pune", "Chennai", "Gurgaon",
        "Whitefield", "Gachibowli", "Hinjewadi", "Andheri", "India", "Karnataka",
        "KA, IN", "Global Remote",
    ])
    def test_the_ones_it_already_knew_still_pass(self, city):
        assert is_india(city) is True, city

    @pytest.mark.parametrize("loc", [
        "Indiana", "Del Mar, CA", "Boulogne-sur-Mer", "Singapore", "Dubai",
        "San Francisco, CA", "London", "Berlin, Germany", "Austin, TX",
    ])
    def test_foreign_locations_are_still_refused(self, loc):
        assert is_india(loc) is False, loc

    def test_ambiguous_town_names_are_deliberately_absent(self):
        """`bally`, `mango`, `loni`, `rajpur`, `kirari`, `nangloi`, `gopalpur`, `kulti` are
        real Indian places AND ordinary words. As \\b-bounded tokens they would let foreign and
        nonsense locations through, and a false positive here puts a non-India job in an India
        feed -- worse than the handful of postings these towns produce. Same rule the bare
        airport codes were removed under."""
        assert is_india("Mango Grove, California") is False
        assert is_india("Bally's Corporation, Rhode Island") is False


class TestALocalityIsItsMetro:
    @pytest.mark.parametrize("raw,expected", [
        ("Nanakramguda", "Hyderabad"),
        ("Gachibowli, Telangana", "Hyderabad"),
        ("Madhapur", "Hyderabad"),
        ("Whitefield", "Bangalore"),
        ("Electronic City", "Bangalore"),
        ("Indiranagar", "Bangalore"),
        ("Hinjewadi", "Pune"),
        ("Magarpatta", "Pune"),
        ("Pimpri-Chinchwad", "Pune"),
        ("Malad", "Mumbai"),
        ("Goregaon, Nirlon Knowledge Park", "Mumbai"),
        ("Sriperumbudur", "Chennai"),
        ("Rajarhat, West Bengal", "Kolkata"),
        ("Gautam Budh Nagar, Uttar Pradesh", "Noida"),
        ("Udyog Vihar", "Gurgaon"),
    ])
    def test_folded(self, raw, expected):
        assert normalize_location(raw) == expected


class TestASeparateCityKeepsItsName:
    @pytest.mark.parametrize("raw,expected", [
        # These carry real volume in the live corpus and are 500+ km from any metro. Folding
        # them onto one would be false; the honest fix is an onboarding option for them.
        ("Ahmedabad", "Ahmedabad"),
        ("Kochi", "Kochi"),
        ("Cochin", "Kochi"),
        ("Coimbatore", "Coimbatore"),
        ("Jaipur", "Jaipur"),
        ("Indore", "Indore"),
        ("Vizag", "Visakhapatnam"),
        ("Trivandrum", "Thiruvananthapuram"),
        ("Calicut, Kerala", "Kozhikode"),
        ("Mysuru, Karnataka", "Mysore"),
    ])
    def test_kept(self, raw, expected):
        assert normalize_location(raw) == expected

    @pytest.mark.parametrize("raw,expected", [
        # The STATE is dropped once the city is known. "Madurai, Tamil Nadu" used to keep its
        # state, and the bot's `tamil nadu -> chennai` fallback then matched a Madurai job to a
        # Chennai user 500 km away. Naming the city is what stops that.
        ("Madurai, Tamil Nadu", "Madurai"),
        ("Nashik, Maharashtra", "Nashik"),
        ("Mohali, Punjab", "Mohali"),
        ("Bhubaneswar, Odisha", "Bhubaneswar"),
        ("Lucknow, Uttar Pradesh", "Lucknow"),
    ])
    def test_the_state_suffix_is_dropped_once_the_city_is_known(self, raw, expected):
        assert normalize_location(raw) == expected

    def test_a_bare_state_is_left_alone(self):
        """A location that names ONLY a state has no city to prefer, so it stays a state and
        the bot's state fallback is the right thing to apply to it."""
        assert normalize_location("Karnataka") == "Karnataka"
        assert normalize_location("Andhra Pradesh") == "Andhra Pradesh"


class TestExistingBehaviourIsUnchanged:
    @pytest.mark.parametrize("raw,expected", [
        ("Bengaluru, India", "Bangalore"),
        ("Gurugram", "Gurgaon"),
        ("Remote - Anywhere", "Remote"),
        ("Hybrid", "Hybrid"),
        ("Bangalore (Hybrid)", "Bangalore (Hybrid)"),
        ("Bangalore, Mumbai", "Bangalore, Mumbai"),
        ("Pan-India", "India"),
        ("", ""),  # missing evidence must remain missing; it is not India-wide
        ("TN, IN", "Tamil Nadu"),
    ])
    def test_unchanged(self, raw, expected):
        assert normalize_location(raw) == expected


class TestForeignLocationsAreRefusedOnTheNativeTier:
    """`is_india` is the POSITIVE gate and the global adapters apply it at fetch. The
    India-native sources are exempt on purpose -- for them a bare "Remote" means India-remote.
    `is_foreign` is the other half of that pair. Measured 2026-08-27: 70 live rows (68 of them
    delivered) advertised work outside India, almost all Naukri."""

    @pytest.mark.parametrize("loc", [
        "Germany", "Oman", "Dubai", "Malaysia", "Qatar", "Saudi Arabia", "Canada",
        "Singapore", "Nigeria", "Uganda", "Tanzania", "Japan", "London", "East Africa",
        "United Arab Emirates", "Muscat,  Sultanate Of Oman",
        "Singapore, Canada, United Kingdom (Uk)", "Australia, Canada, Germany",
        "Australia, United States (Usa), United Arab Emirates", "Sweden, Germany",
    ])
    def test_refused(self, loc):
        from src.pipeline.categorize import is_foreign
        assert is_foreign(loc) is True, loc

    @pytest.mark.parametrize("loc", [
        # `is_india` wins: a string carrying both is an India job with a second office.
        "Bangalore", "Bangalore, Singapore", "Mumbai, Dubai", "India", "Remote", "Hybrid",
        "Global Remote", "Nanakramguda", "Hyderabad, Chennai, Bangalore", "Pan-India",
        "Chennai (Hybrid)", "Karnataka", "", "Bangalore Urban",
    ])
    def test_kept(self, loc):
        from src.pipeline.categorize import is_foreign
        assert is_foreign(loc) is False, loc

    def test_country_names_that_are_also_ordinary_words_are_absent(self):
        """Same rule that keeps `bally` and `mango` out of the city list -- a false positive
        here silently drops a real India job."""
        from src.pipeline.categorize import is_foreign
        for loc in ("Georgia, Bangalore", "Jordan Enterprises, Pune", "Turkey Road, Chennai"):
            assert is_foreign(loc) is False, loc
