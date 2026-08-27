"""Classifier rules added from the 2026-08-27 production audit.

Every title in this file is a REAL row read out of production `content_pipeline.jobs` during
the 10-day window 2026-08-16..26 (39,242 jobs, 49,462 deliveries to 7 users). Each one was
kept by the classifier, filed under a tech category, and delivered to a user's Telegram feed.

The audit is written up in .plan/LOG.md (2026-08-27) with the counts.
"""
import pytest

from src.pipeline.categorize import (classify_category, TECH_NAME_RE, WEAK_BUCKET_KEYWORDS,
                                     _specific_tech_signal, _compile_keyword, _norm)


class TestAbbreviationsAreNoLongerBareSubstrings:
    """Bucket keywords were matched with `k in title_norm`. A short abbreviation is a
    substring of ordinary words, and guardrail #3 (word-bounded, never substring) had a hole
    exactly there. Left-anchored on \\b, may only be followed by a NON-LETTER."""

    @pytest.mark.parametrize("title", [
        "Senior Cutting Master / Pattern Master - Premium Menswear",   # 'swe' inside menswear
        "Head Designer - Womenswear - Buying Office",                  # 'swe' inside womenswear
        "Employee Engagement & Feedback Landscape",                    # 'dba' inside feedback
    ])
    def test_an_abbreviation_hiding_inside_a_word_no_longer_buckets(self, title):
        assert classify_category(title) is None, title

    @pytest.mark.parametrize("title,expected", [
        ("SDE 2", "software engineering and development"),
        ("SDE-2 Backend", "software engineering and development"),
        ("SDE2", "software engineering and development"),   # trailing DIGIT still matches
        ("DBA Consultant", "it support and administration"),
        ("Senior SDET", "qa and testing"),
    ])
    def test_the_real_abbreviation_still_matches(self, title, expected):
        assert classify_category(title) == expected, title

    def test_a_stem_keyword_still_matches_its_inflections(self):
        """Only SHORT single-token keywords became boundary-anchored. Multi-word and longer
        keywords stay substring matches, which is what lets 'cryptograph' find Cryptography."""
        assert classify_category("Cryptography Engineer") == "cybersecurity and infosec"
        assert classify_category("Product Designer") == "ui/ux and product design"
        assert classify_category("Automation Testing Lead") == "qa and testing"

    def test_the_compiler_only_anchors_short_single_tokens(self):
        assert _compile_keyword("dba")[0](" feedback ") is False
        assert _compile_keyword("dba")[0](" dba consultant ") is True
        assert _compile_keyword("cryptograph")[0](" cryptography engineer ") is True


class TestAGenericRoleKeywordLosesToTheNonTechVeto:
    """Step 1 runs before the veto, which is right for a keyword that names SOFTWARE and wrong
    for one that names only a role. 690 production jobs were kept this way."""

    @pytest.mark.parametrize("title", [
        "Sales & Application Engineer",              # 'application engineer' beat 'sales'
        "Construction Project Manager",              # 'project manager'     beat 'construction project'
        "Business Development Engineer (BDE)",       # 'development engineer' beat 'business development'
        "Civil Engineer QA/QC",                      # ' qa '                beat 'civil engineer'
        "Product Design Engineer",                   # 'product design'      beat 'design engineer'
        "Digital Marketing Analytics Consultant",    # 'analytics'           beat 'marketing'
        "Sales Executive & Sales Engineer-IT Infrastructure",   # 'infrastructure' beat 'sales'
        "Supplier Quality Assurance Engineer",       # 'quality assurance'   beat 'supplier quality'
        "Sales Quality Analyst",                     # 'quality analyst'     beat 'sales'
    ])
    def test_weak_keyword_drops(self, title):
        assert classify_category(title) is None, title

    @pytest.mark.parametrize("title,expected", [
        # A STRONG keyword names software or a software platform, so it still beats the veto.
        ("Package Consultant-SAP HR", "software engineering and development"),
        ("Lead Data Scientist- Marketing", "data science and ai"),
        ("Senior Embedded Developer (Device Driver)", "software engineering and development"),
        ("Wordpress Developer + SEO", "software engineering and development"),
        ("CISO (Chief Information & Security Officer)", "cybersecurity and infosec"),
        ("Senior Product Manager (Insurance)", "product and project management"),
    ])
    def test_a_strong_keyword_still_beats_the_veto(self, title, expected):
        assert classify_category(title) == expected, title

    @pytest.mark.parametrize("title,expected", [
        # A weak keyword is exempt when the title also NAMES a technology -- otherwise the
        # domain word standing next to the platform would drop a real job.
        ("Salesforce Marketing Cloud (SFMC) Technical Lead",
         "software engineering and development"),
        # "data warehouse" is now a data-science bucket keyword, so the rescue lands it in
        # the right domain rather than merely keeping it.
        ("Tech Lead - Data Warehouse", "data science and ai"),
        ("Senior IT Engineer - Salesforce Sales Cloud", "it support and administration"),
        ("Practice / Delivery Manager - Warehouse Management System",
         "product and project management"),
        ("Technical Lead I - VLSI ML BD", "software engineering and development"),
        ("Tech Lead ASIC Design Engineer", "software engineering and development"),
    ])
    def test_a_technology_name_in_the_title_is_an_exemption(self, title, expected):
        assert classify_category(title) == expected, title

    def test_every_weak_keyword_is_a_real_rule_keyword(self):
        """A typo here would silently disable the rule, so pin the join."""
        from src.pipeline.categorize import CATEGORY_RULES
        known = {_compile_keyword(k)[1] for _, kws in CATEGORY_RULES for k in kws if _norm(k)}
        assert WEAK_BUCKET_KEYWORDS <= known, WEAK_BUCKET_KEYWORDS - known


class TestNonSoftwareEngineerTitles:
    """A bare '<word> Engineer' title carries no domain word the veto knew, so BROAD_TECH_RE
    saw 'engineer' and filed it as software. 3,446 production jobs were kept on that one word."""

    @pytest.mark.parametrize("title", [
        "Quality Control Engineer", "QC Engineer (Welded Tube)", "Maintenance Engineer",
        "Production or Maintenance Engineers", "Planning Engineer", "Purchase Engineer",
        "Junior Purchase Engineer", "Procurement Engineer", "Proposal Engineer",
        "Commissioning Engineer", "Calibration Engineer", "Instrumentation Engineer",
        "Electronics Engineer", "Tool Room Engineer", "Mep Engineer",
        "MEP Engineer - Electrical", "Senior Engineer- PHE(MEP)", "BIM Engineer- ELV",
        "Cctv Installation Engineer", "Engineer-Plumbing & Fire Fighting",
        "Project Manager (Civil)", "Senior Engineer (Civil)", "Civil Project Engineer",
        "Lead Engineer(Structural Analysis)", "Metallurgical Testing Engineer",
    ])
    def test_dropped(self, title):
        assert classify_category(title) is None, title

    @pytest.mark.parametrize("title", [
        # Neighbouring titles that must survive -- the point of the audit was precision, and a
        # rule that also took these would be worse than the noise it removes.
        "Site Reliability Engineer", "Forward Deployed Engineer", "Founding Engineer",
        "Principal Engineer", "Staff Engineer", "Support Engineer", "Product Engineer",
        "Integrations Engineer", "Deployment Engineer", "Release Train Engineer",
        "Storage Engineer", "Performance Engineer", "Quality Assurance Engineer",
        "Data Center Quality Assurance Engineer",
    ])
    def test_kept(self, title):
        assert classify_category(title) is not None, title


class TestClericalCreativeAndHealthcare:
    @pytest.mark.parametrize("title", [
        "Graphic Designer", "Senior Graphic Designer", "Graphics Designer", "Graphic Design",
        "Video Editor", "AI Video Editor", "Video Editor Intern", "AI Video Creator",
        "Gen AI video producer", "Motion Graphic Designer", "3D Visualizer", "AI Artist",
        "Interior Designer", "Fashion Designer", "AI Content Creator",
        "Mis Executive", "Data Entry Operator", "Back Office Operations Executive",
        "Front Office Executive", "Office Assistant / Office Boy",
        "Medical Coding Team Lead", "Wanted BDS/MDS, Dentist For Medical Coding Jobs",
        "Merchandiser", "Product Merchandiser", "Lead Generation Specialist",
        "AI-Based Lead Generation Specialist", "Telesales Executive", "Presales Consultant",
        "Central Model School Amtala Recruitement of Faculties",
    ])
    def test_dropped(self, title):
        assert classify_category(title) is None, title

    @pytest.mark.parametrize("title,expected", [
        # "product design" stays a tech bucket; only the graphic/video/interior trades go.
        ("Product Designer", "ui/ux and product design"),
        ("Senior UX Designer", "ui/ux and product design"),
        ("Design System Designer", "ui/ux and product design"),
        ("User Interface Designer", "ui/ux and product design"),
    ])
    def test_real_design_roles_survive(self, title, expected):
        assert classify_category(title) == expected, title


class TestAmbiguousEnglishWordsAreNotTechSignals:
    """`\\bagent\\b` and `\\bmodel\\b` were in BROAD_TECH_RE for AI work and were reading as
    ordinary English instead."""

    @pytest.mark.parametrize("title", [
        "Customer Service Agent", "Patent Agent", "Senior Customs Brokerage Agent",
        "Cargo Operations Agent- Ahmedabad, India", "Travel Agent",
        "Model Risk Management", "FRTB Model Validation - Market Risk",
        "Associate Model Validation (Market Risk Models)",
    ])
    def test_dropped(self, title):
        assert classify_category(title) is None, title

    @pytest.mark.parametrize("title,expected", [
        # "agentic" / "ai agent" are deliberately NOT bucket keywords -- "Agentic AI" is
        # appended to titles whose real domain is something else. They route to AI only when
        # the title names no other stack (see test_agentic_does_not_hijack_the_real_bucket).
        ("AI Agent Engineer", "data science and ai"),
        ("Senior Engineer, Back End Agentic Systems", "software engineering and development"),
        # "data model" IS precise enough to name a bucket.
        ("Data Model Architect", "data science and ai"),
        ("ML Model Deployment Engineer", "data science and ai"),
    ])
    def test_the_ai_work_those_words_were_there_for_is_still_kept(self, title, expected):
        assert classify_category(title) == expected, title

    @pytest.mark.parametrize("title,expected", [
        # ...and the buzzword must not steal the bucket from the real domain.
        ("Senior ServiceNow Developer - Agentic AI", "software engineering and development"),
        ("Senior DevOps Engineer - Python Full Stack & Agentic Apps",
         "cloud, devops and infrastructure"),
        ("Selenium Tester - Agentic AI", "qa and testing"),
        ("Product Manager - AI Agents (Healthcare)", "product and project management"),
    ])
    def test_agentic_does_not_hijack_the_real_bucket(self, title, expected):
        assert classify_category(title) == expected, title


class TestProseMayVetoARoleWordTitle:
    """Step 2p shields a title that 'carries a tech signal of its own' from its own
    description. That test used to accept the bare word `engineer`, so every campus and
    shop-floor engineer title was shielded from a description that said mechanical."""

    JD_MECH = ("Responsible for preventive maintenance of the plant machinery and shop floor "
               "production lines. Diploma in mechanical engineering required.")
    JD_SOFT = ("You will build and ship REST services in Java and Spring Boot, deploy to AWS "
               "and work with the platform team.")

    @pytest.mark.parametrize("title", [
        "Graduate Engineer Trainee", "Quality Engineer", "Planning Engineer",
        "Trainee Engineer", "Associate Engineer",
    ])
    def test_prose_now_vetoes_a_role_word_title(self, title):
        assert classify_category(title, self.JD_MECH, extra_is_prose=True) is None, title

    @pytest.mark.parametrize("title", [
        "Graduate Engineer Trainee", "Associate Engineer", "Engineer",
    ])
    def test_the_same_title_with_software_prose_is_kept(self, title):
        assert classify_category(title, self.JD_SOFT, extra_is_prose=True) is not None, title

    @pytest.mark.parametrize("title", [
        # A SPECIFIC signal in the title still outranks the prose, which is the behaviour the
        # 2,879-job Indeed measurement bought and must not be undone.
        "Jr. Software Dev Engineer", "PHP Developer", "Zoho Developer", "Tech Lead-Java",
        "Engineer I Software Development", "Flutter Developer Intern",
    ])
    def test_a_specific_title_signal_still_outranks_the_prose(self, title):
        jd = "Work with the compliance and retail teams on manufacturing reporting."
        assert classify_category(title, jd, extra_is_prose=True) is not None, title

    def test_specific_tech_signal_ignores_role_words(self):
        assert _specific_tech_signal(" graduate engineer trainee ") is False
        assert _specific_tech_signal(" senior technical lead ") is False
        assert _specific_tech_signal(" php developer ") is True
        assert _specific_tech_signal(" tech lead java ") is True


class TestTechNameRe:
    @pytest.mark.parametrize("text,hit", [
        (" s 4hana finance architect ", True),      # \bhana\b missed "S/4HANA"
        (" ghana operations manager ", False),      # ...but the lookbehind refuses Ghana
        (" oracle fusion finance ", True),
        (" dynamics 365 consultant ", True),
        (" bim modeller ", False),                  # construction tech is NOT a tech name
        (" autocad draughtsman ", False),
        (" it is a full time role in our office ", False),   # the pronoun is not a signal
    ])
    def test_membership(self, text, hit):
        assert bool(TECH_NAME_RE.search(text)) is hit, text


class TestProseStrictIsOffByDefault:
    """CATEGORY_PROSE_STRICT ships OFF (guardrail #1) and is shadow-counted first, because
    `extra` is only the first 400 chars of a description and that is often boilerplate."""

    JD_NO_TECH = ("We are a fast growing company in Noida. It is a full time role. The "
                  "candidate should be a graduate with good communication skills.")

    def test_off_by_default_keeps_the_job(self):
        from src.config import Config
        assert getattr(Config, "CATEGORY_PROSE_STRICT", False) is False
        assert classify_category("Assistant Manager", self.JD_NO_TECH, extra_is_prose=True) == \
            "software engineering and development"

    def test_on_it_drops_a_description_that_names_no_technology(self, monkeypatch):
        from src.config import Config
        monkeypatch.setattr(Config, "CATEGORY_PROSE_STRICT", True, raising=False)
        assert classify_category("Assistant Manager", self.JD_NO_TECH,
                                 extra_is_prose=True) is None

    def test_on_it_keeps_a_description_that_does(self, monkeypatch):
        from src.config import Config
        monkeypatch.setattr(Config, "CATEGORY_PROSE_STRICT", True, raising=False)
        jd = "You will maintain our Java services and the PostgreSQL cluster."
        assert classify_category("Assistant Manager", jd, extra_is_prose=True) is not None

    def test_the_shadow_counters_move_while_it_is_off(self):
        from src.pipeline import categorize
        categorize.take_prose_counters()          # reset
        classify_category("Assistant Manager", self.JD_NO_TECH, extra_is_prose=True)
        classify_category("Senior Analyst", "You will write SQL and Python for our reporting.",
                          extra_is_prose=True)
        keeps, no_name = categorize.take_prose_counters()
        assert (keeps, no_name) == (2, 1)
        assert categorize.take_prose_counters() == (0, 0)   # reset is real


class TestTheDefaultIsRoutedNotDumped:
    """Step 4 kept any job with a tech signal and filed ALL of it under software engineering.
    Measured 2026-08-27: 10,553 of the 23,338 jobs in that bucket (45%) were there by default,
    and the token that saved them frequently named a domain -- `azure` 150, `snowflake` 45,
    `cyber` 75, `testing` 87, `informatica` 56. Software was the dumping ground and the other
    seven buckets were starved."""

    @pytest.mark.parametrize("title,expected", [
        ("Azure API / Integration Developer", "cloud, devops and infrastructure"),
        ("AWS Glue Developer", "cloud, devops and infrastructure"),
        ("Citrix VDI Specialist", "cloud, devops and infrastructure"),
        ("Microsoft Security Solution Engineer", "cybersecurity and infosec"),
        ("T&T | Cyber - DTP | Consultant | Data Privacy", "cybersecurity and infosec"),
        ("SailPoint IIQ/ISC", "cybersecurity and infosec"),
        ("Snowflake Developer", "data science and ai"),
        ("Azure Databricks Developer", "data science and ai"),
        ("Tableau Developer", "data science and ai"),
        ("Data Architect", "data science and ai"),
        ("PL/SQL ETL Developer", "data science and ai"),
        ("Talend Developer", "data science and ai"),
        ("Pyspark Developer", "data science and ai"),
        ("Data Modeler", "data science and ai"),
        ("Manual Testing", "qa and testing"),
        ("Mobile Testing - Appium", "qa and testing"),
        ("Testing Lead", "qa and testing"),
        ("System Engineer", "cloud, devops and infrastructure"),
    ])
    def test_routed_to_its_own_domain(self, title, expected):
        assert classify_category(title) == expected, title

    @pytest.mark.parametrize("title", [
        # A bare role word or an enterprise platform that could be anything: software is the
        # honest answer for a job we cannot place, and that behaviour is unchanged.
        "Forward Deployed Engineer", "Oracle Developer", "ServiceNow Developer",
        "Workday Integration Specialist", "SAP ABAP Consultant", "Java Developer",
        "Technical Architect", "Programmer Analyst",
    ])
    def test_an_unplaceable_job_still_defaults_to_software(self, title):
        assert classify_category(title) == "software engineering and development", title

    @pytest.mark.parametrize("title", [
        # A language or framework names the CRAFT, not the domain: these are Java/Python jobs
        # that happen to run on a cloud, and 69 live titles of this shape were routed to cloud
        # on the provider name alone.
        "Java AWS Developer", "Python AWS Developer", "Java Springboot Microservices + AWS",
        "Senior Developer - Java with Azure", "Java API Developer | AWS",
    ])
    def test_a_language_in_the_title_keeps_it_in_software(self, title):
        assert classify_category(title) == "software engineering and development", title

    @pytest.mark.parametrize("title,expected", [
        # ...but a second word that names the WORK still wins over the language.
        ("Python Data Engineer", "data science and ai"),
        ("Java Security Engineer", "cybersecurity and infosec"),
        ("Python Selenium Tester", "qa and testing"),
    ])
    def test_the_domain_still_beats_the_language(self, title, expected):
        assert classify_category(title) == expected, title

    def test_a_tester_beats_the_technology_they_test(self):
        """QA is read before the technology-heavy buckets. A testing ROLE word says what the
        person does; a technology name only says what they do it with."""
        assert classify_category("ETL Tester") == "qa and testing"
        assert classify_category("Gen AI Test Engineer") == "qa and testing"
        assert classify_category("Data QA - Snowflake") == "qa and testing"
        assert classify_category("Selenium Tester - Agentic AI") == "qa and testing"


class TestAMajorEmployerIsNotAStaffingShell:
    """`BLOCKLIST_NAME` matches company-name substrings. Measured 2026-08-27 over 39,242 live
    jobs it flagged 2,272 rows, and the single largest hit was **Tata Consultancy Services with
    708 jobs**, caught on the substring "consultancy". A candidate competes to get into TCS;
    marking its postings as pipeline padding is exactly backwards."""

    @pytest.mark.parametrize("company", [
        "Tata Consultancy Services", "TATA CONSULTANCY SERVICES LTD",
        "T-Systems ICT India Pvt Ltd", "Dentsu Global Services",
        "Boston Consulting Group (BCG)", "Infosys Consulting",
        "KPMG Assurance and Consulting Services LLP", "Deloitte Consulting India",
        "Accenture Solutions", "Capgemini Technology Services",
    ])
    def test_a_real_employer_is_not_flagged(self, company):
        from src.pipeline.categorize import _is_blocked
        assert _is_blocked(company) is False, company

    @pytest.mark.parametrize("company", [
        "Orcapod Consulting Services", "CareerXperts Consulting", "Techila Global Services",
        "Quik Hire Staffing", "Talent Corner Hr Services", "Albireo Recruiters",
        "Randstad", "Adecco India", "TeamLease", "Jobgether", "Saaki Argus And Averil Consulting",
    ])
    def test_a_real_shell_is_still_flagged(self, company):
        from src.pipeline.categorize import _is_blocked
        assert _is_blocked(company) is True, company
