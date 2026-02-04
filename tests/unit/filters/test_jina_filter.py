import pytest
from src.extractors.jina_filter import Filter

def test_jina_filter_removes_noise():
    f = Filter()
    raw_text = """Title: 4,000+ Information Technology Recruiter jobs in United States

URL Source: https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/

Markdown Content:
4,000+ Information Technology Recruiter jobs in United States
===============

[Skip to main content](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/#main-content)[LinkedIn](https://www.linkedin.com/?trk=public_jobs_nav-header-logo)

 Information Technology Recruiter in United States 

Expand search

This button displays the currently selected search type. When expanded it provides a list of search options that will switch the search inputs to match the current selection. 

* Jobs 
* People 
* Learning 

Clear text Clear text 

Clear text 

Clear text Clear text 

[Sign in](https://www.linkedin.com/login?emailAddress=&fromSignIn=&fromSignIn=true&session_redirect=https%3A%2F%2Fwww.linkedin.com%2Fjobs%2Finformation-technology-recruiter-jobs%3Ftrk%3Dexpired_jd_redirect&trk=public_jobs_nav-header-signin)[Join now](https://www.linkedin.com/signup/cold-join?source=jobs_registration&session_redirect=https%3A%2F%2Fwww.linkedin.com%2Fjobs%2Finformation-technology-recruiter-jobs%3Ftrk%3Dexpired_jd_redirect&trk=public_jobs_nav-header-join)

* Any time  Any time (4,427)     Past month (3,665)     Past week (1,616)     Past 24 hours (365)       Done    
* Company 

 

Clear text 

- [x]  Netflix (2)  

- [x]  Cohere (2)  

- [x]  Roku (2)  

- [x]  Thom Browne, Inc. (1)  

- [x]  Chantecaille (1)  

 Done 

* Job type - [x]  Full-time (3,709)   - [x]  Part-time (151)   - [x]  Contract (443)   - [x]  Temporary (67)   - [x]  Volunteer (15)       Done    
* Experience level - [x]  Internship (264)   - [x]  Entry level (1,780)   - [x]  Associate (366)   - [x]  Mid-Senior level (1,725)   - [x]  Director (34)       Done    
* Location 

 

Clear text 

- [x]  New York, NY (226)  

- [x]  San Francisco, CA (127)  

- [x]  Austin, TX (77)  

- [x]  Los Angeles, CA (52)  

- [x]  Palo Alto, CA (25)  

 Done 

* Salary  $40,000+ (353)     $60,000+ (319)     $80,000+ (212)     $100,000+ (139)     $120,000+ (100)       Done    
* Remote - [x]  On-site (3,244)   - [x]  Hybrid (938)   - [x]  Remote (426)       Done    

Get notified about new Information Technology Recruiter jobs in **United States**.

[Sign in to create job alert](https://www.linkedin.com/login?emailAddress=&fromSignIn=&session_redirect=https%3A%2F%2Fwww.linkedin.com%2Fjobs%2Finformation-technology-recruiter-jobs%3Ftrk%3Dexpired_jd_redirect&trk=public_jobs_job-alert-guest-redirect-cta)

4,000+Information Technology Recruiter Jobs in United States
============================================================

* [Human Resources Specialist](https://www.linkedin.com/jobs/view/human-resources-specialist-at-thom-browne-inc-4330734638?position=1&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=UbJfe5Upf%2FTrINA6MnO%2FRA%3D%3D)![Image 1](https://media.licdn.com/dms/image/v2/D4E0BAQEFfNR0ZGs_qg/company-logo_100_100/company-logo_100_100/0/1732050634887/thom_browne_inc__logo?e=2147483647&v=beta&t=TCqaBiwCORDE6zBFOZC21Z7jmkBbS2hoFx7N8k5of2s) ### Human Resources Specialist

#### [Thom Browne, Inc.](https://www.linkedin.com/company/thom-browne-inc-?trk=public_jobs_jserp-result_job-search-card-subtitle)

 New York, NY  Actively Hiring +8 benefits   3 weeks ago    
* [Specialist, Talent Acquisition](https://www.linkedin.com/jobs/view/specialist-talent-acquisition-at-sol-de-janeiro-4367286755?position=2&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=aY0Oe5xcpLPcDt68kt412Q%3D%3D)![Image 2](https://media.licdn.com/dms/image/v2/C560BAQHxZBVDG20bdg/company-logo_100_100/company-logo_100_100/0/1672933713773/sol_de_janeiro_body_care_logo?e=2147483647&v=beta&t=a3s6IySRoC09mca-6-JH63VDRCtZG7oRRg4lEo9U9iQ) ### Specialist, Talent Acquisition

#### [Sol de Janeiro](https://www.linkedin.com/company/sol-de-janeiro-body-care?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Buffalo-Niagara Falls Area  4 days ago    
* [Human Resources Specialist](https://www.linkedin.com/jobs/view/human-resources-specialist-at-chantecaille-4330188132?position=3&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=Z0Gq7O9mtevyEFDRDrRaWg%3D%3D)![Image 3](https://media.licdn.com/dms/image/v2/D4E0BAQGnjQqrvEGSkw/company-logo_100_100/B4EZrgJVoXKgAU-/0/1764697136086/chantecaillebeaut_logo?e=2147483647&v=beta&t=iEQpid6TyhzYDGycGTRm7mHvDEc9ujUxbio12fQdBc0) ### Human Resources Specialist

#### [Chantecaille](https://www.linkedin.com/company/chantecaillebeaut%C3%A9?trk=public_jobs_jserp-result_job-search-card-subtitle)

 New York City Metropolitan Area  Actively Hiring   1 day ago    
* [Talent Acquisition Partner - Tech Recruiter](https://www.linkedin.com/jobs/view/talent-acquisition-partner-tech-recruiter-at-cohere-4330023739?position=4&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=o8P5y4NINF4fdfHaP9%2Feqw%3D%3D)![Image 4](https://media.licdn.com/dms/image/v2/C560BAQGI_GYoDekJsQ/company-logo_100_100/company-logo_100_100/0/1680024442682/cohere_ai_logo?e=2147483647&v=beta&t=GL0uS14OHiPljvdy8O-3ybc3sYYKvIO3GmXG9F3UmV4) ### Talent Acquisition Partner - Tech Recruiter

#### [Cohere](https://ca.linkedin.com/company/cohere-ai?trk=public_jobs_jserp-result_job-search-card-subtitle)

 New York, NY  Actively Hiring   1 week ago    
* [HR Specialist](https://www.linkedin.com/jobs/view/hr-specialist-at-haystack-4367976163?position=5&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=8Y6cgOu%2F3E10UsaEmubBQQ%3D%3D)![Image 5](https://media.licdn.com/dms/image/v2/D4E0BAQFq9pcJGgSIpw/company-logo_100_100/company-logo_100_100/0/1661435358398/wearehaystack_logo?e=2147483647&v=beta&t=rujfUADbjJfzHP5KvyRjFwVpiCqcmuXrLF36sSaB1m8) ### HR Specialist

#### [Haystack](https://uk.linkedin.com/company/wearehaystack?trk=public_jobs_jserp-result_job-search-card-subtitle)

 United States  Actively Hiring   3 days ago    
* [Creative Talent Engagement & Development, Intern (Summer 2026)](https://www.linkedin.com/jobs/view/creative-talent-engagement-development-intern-summer-2026-at-netflix-4355670328?position=6&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=mmEwCiD%2Fi%2B%2FvX%2FyvWsg7Gg%3D%3D)![Image 6](https://media.licdn.com/dms/image/v2/D4E0BAQGMva5_E8pUjw/company-logo_100_100/company-logo_100_100/0/1736276678240/netflix_logo?e=2147483647&v=beta&t=OSlCcMLJmlXo79qPS59zP_IX873LK5R4FGYeUAWXdiQ) ### Creative Talent Engagement & Development, Intern (Summer 2026)

#### [Netflix](https://www.linkedin.com/company/netflix?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Los Angeles, CA  Actively Hiring   1 week ago    
* [Technical Recruiter](https://www.linkedin.com/jobs/view/technical-recruiter-at-wing-4344418834?position=7&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=OVTJ%2Bt2wbTNI1nwXlf8Hrg%3D%3D)![Image 7](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Technical Recruiter

#### [Wing](https://www.linkedin.com/company/wing?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Palo Alto, CA  Actively Hiring   19 hours ago    
* [People Specialist](https://www.linkedin.com/jobs/view/people-specialist-at-roku-4344083765?position=8&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=6UYsaXFeNr4Pdh%2F7Au9nMQ%3D%3D)![Image 8](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### People Specialist

#### [Roku](https://www.linkedin.com/company/roku?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Austin, TX  Actively Hiring   6 days ago    
* [Senior Training Specialist](https://www.linkedin.com/jobs/view/senior-training-specialist-at-zara-4353655226?position=9&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=Emz3IoQduUhrQT3gF9lbRQ%3D%3D)![Image 9](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Senior Training Specialist

#### [ZARA](https://es.linkedin.com/company/zara?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Manhattan, NY  Actively Hiring +7 benefits   2 weeks ago    
* [Talent Acquisition Partner - Tech Recruiter](https://www.linkedin.com/jobs/view/talent-acquisition-partner-tech-recruiter-at-cohere-4329837792?position=10&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=NX1aEMfG3l%2FiHW5vqIKfrQ%3D%3D)![Image 10](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Partner - Tech Recruiter

#### [Cohere](https://ca.linkedin.com/company/cohere-ai?trk=public_jobs_jserp-result_job-search-card-subtitle)

 San Francisco, CA  Actively Hiring   1 week ago    
* [Talent Acquisition and Operations Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-and-operations-specialist-at-mulberry-talent-partners-4368267374?position=11&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=FlVgxBcopvLHIURC8VWPOg%3D%3D)![Image 11](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition and Operations Specialist

#### [Mulberry Talent Partners](https://www.linkedin.com/company/mulberrytalentpartners?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Portland, Oregon Metropolitan Area  Actively Hiring   12 hours ago    
* [Program Manager, Talent Acquisition](https://www.linkedin.com/jobs/view/program-manager-talent-acquisition-at-netflix-4353677270?position=12&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=b7YZi82%2Fc2mXujIZiCOdbw%3D%3D)![Image 12](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Program Manager, Talent Acquisition

#### [Netflix](https://www.linkedin.com/company/netflix?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Los Gatos, CA  Actively Hiring   2 weeks ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-randstad-4355818647?position=13&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=MPZ%2FS%2Bnh2HImrZ0LKSoE3w%3D%3D)![Image 13](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [Randstad](https://nl.linkedin.com/company/randstad?trk=public_jobs_jserp-result_job-search-card-subtitle)

 United States  Actively Hiring   1 week ago    
* [Technical Recruiter](https://www.linkedin.com/jobs/view/technical-recruiter-at-patreon-4321363237?position=14&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=761UfD8RE%2FOC%2Bv8B1%2FlYjA%3D%3D)![Image 14](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Technical Recruiter

#### [Patreon](https://www.linkedin.com/company/patreon?trk=public_jobs_jserp-result_job-search-card-subtitle)

 New York, NY  Actively Hiring   1 week ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-the-ritz-carlton-yacht-collection-4075207354?position=15&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=%2FVdo4gghlmogLgHVOuGAbg%3D%3D)![Image 15](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [The Ritz-Carlton Yacht Collection](https://www.linkedin.com/company/the-ritz-carlton-yacht-collection?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Fort Lauderdale, FL  1 week ago    
* [People Operations Support](https://www.linkedin.com/jobs/view/people-operations-support-at-grubhub-4368420289?position=16&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=QuowUM52x%2B8vx5GVzGC%2B4g%3D%3D)![Image 16](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### People Operations Support

#### [Grubhub](https://www.linkedin.com/company/grubhub-seamless?trk=public_jobs_jserp-result_job-search-card-subtitle)

 New York, NY  Actively Hiring   1 day ago    
* [Human Resources Specialist](https://www.linkedin.com/jobs/view/human-resources-specialist-at-the-sociable-society-4368246996?position=17&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=%2F38LHb6kB6ArDKfAmGuMxQ%3D%3D)![Image 17](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Human Resources Specialist

#### [The Sociable Society](https://www.linkedin.com/company/the-sociable-society?trk=public_jobs_jserp-result_job-search-card-subtitle)

 United States  13 hours ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-dolarapp-4358397479?position=18&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=q%2BX3Ul7PjMJNcaBo3iGezg%3D%3D)![Image 18](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [DolarApp](https://mx.linkedin.com/company/dolarapp?trk=public_jobs_jserp-result_job-search-card-subtitle)

 New York, United States  3 weeks ago    
* [Senior Technical Recruiter](https://www.linkedin.com/jobs/view/senior-technical-recruiter-at-giga-4318583501?position=19&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=%2Fb7rkFJgNS091mMHQ0D0ng%3D%3D)![Image 19](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Senior Technical Recruiter

#### [Giga](https://www.linkedin.com/company/gigaml?trk=public_jobs_jserp-result_job-search-card-subtitle)

 San Francisco, CA  Medical insurance +6 benefits   1 week ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-mlabs-4368197432?position=20&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=XSqCIYiEAccKEW85%2Baukvg%3D%3D)![Image 20](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [MLabs](https://uk.linkedin.com/company/mlabsconsulting?trk=public_jobs_jserp-result_job-search-card-subtitle)

 New York, NY  Be an early applicant   1 week ago    
* [General Resume Submission](https://www.linkedin.com/jobs/view/general-resume-submission-at-blanchard-4308909575?position=21&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=qub1rVqG7O1QE%2Bq6noSjfw%3D%3D)![Image 21](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### General Resume Submission

#### [Blanchard](https://www.linkedin.com/company/blanchardleadership?trk=public_jobs_jserp-result_job-search-card-subtitle)

 United States  4 months ago    
* [Talent Acquisition Technical Recruiter](https://www.linkedin.com/jobs/view/talent-acquisition-technical-recruiter-at-fanduel-4352246023?position=22&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=y0AvllmDUr7g%2Bpqs%2FAe%2FEw%3D%3D)![Image 22](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Technical Recruiter

#### [FanDuel](https://www.linkedin.com/company/fanduel?trk=public_jobs_jserp-result_job-search-card-subtitle)

 New York, NY  Actively Hiring   3 days ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-affirmed-home-care-4356680790?position=23&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=YV6eOyb2aIVQlwiHsaGk7w%3D%3D)![Image 23](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [Affirmed Home Care](https://www.linkedin.com/company/affirmed-home-care?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Rochelle Park, NY  Be an early applicant   5 days ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-dramabox-4354637134?position=24&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=3On0CcVaJQFjxWBuEqp3Kg%3D%3D)![Image 24](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [DramaBox](https://www.linkedin.com/company/dramabox?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Glendale, CA  Medical insurance +3 benefits   4 weeks ago    
* [Don't see a good fit? Apply here!](https://www.linkedin.com/jobs/view/don-t-see-a-good-fit%3F-apply-here%21-at-ai-fund-3883408448?position=25&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=S%2FPyQRLUMIn52Vdc4azFqg%3D%3D)![Image 25](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Don't see a good fit? Apply here!

#### [AI Fund](https://www.linkedin.com/company/aifund?trk=public_jobs_jserp-result_job-search-card-subtitle)

 San Francisco, CA  Actively Hiring   2 weeks ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-apiiro-4366719328?position=26&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=AlUB39%2FiW63dkj6O3hiT4g%3D%3D)![Image 26](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [Apiiro](https://www.linkedin.com/company/apiiro?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Boston, MA  Be an early applicant   6 days ago    
* [Senior Technical Recruiter, Engineering](https://www.linkedin.com/jobs/view/senior-technical-recruiter-engineering-at-decagon-4368630000?position=27&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=HKdRSf8LnHO8bR6nQx%2Fnrg%3D%3D)![Image 27](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Senior Technical Recruiter, Engineering

#### [Decagon](https://www.linkedin.com/company/decagon-ai?trk=public_jobs_jserp-result_job-search-card-subtitle)

 New York, NY  Be an early applicant   21 hours ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-commercial-bank-of-california-4330576897?position=28&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=BGxyy1lgR%2F7jdzrnawIG6w%3D%3D)![Image 28](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [Commercial Bank of California](https://www.linkedin.com/company/commercial-bank-of-california?trk=public_jobs_jserp-result_job-search-card-subtitle)

 San Francisco Bay Area   4 weeks ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-nexien-inc-4365865707?position=29&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=1Wlnyt22GIfUt98Cg%2F5i%2Fw%3D%3D)![Image 29](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [Nexien Inc.](https://www.linkedin.com/company/nexien-inc?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Hampton Roads, Virginia Metropolitan Area  Actively Hiring   1 week ago    
* [Talent Acquisition Specialist (Contract)](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-contract-at-legend-biotech-4366039946?position=30&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=TaBSA40PBoS8zUHgrO1n2w%3D%3D)![Image 30](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist (Contract)

#### [Legend Biotech](https://www.linkedin.com/company/legendbiotechco.?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Somerset, NJ  Actively Hiring   1 week ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-tradebe-4356442571?position=31&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=ef0yv4vV7xMIinsDv8FBvg%3D%3D)![Image 31](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [TRADEBE](https://es.linkedin.com/company/tradebe?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Greater Chicago Area  Actively Hiring +7 benefits   6 days ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-new-american-funding-4366626130?position=32&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=T7A3hqDBOOctgPn2aEHCpg%3D%3D)![Image 32](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [New American Funding](https://www.linkedin.com/company/new-american-funding?trk=public_jobs_jserp-result_job-search-card-subtitle)

 United States  Actively Hiring   1 week ago    
* [Technical Recruiter & HR Generalist](https://www.linkedin.com/jobs/view/technical-recruiter-hr-generalist-at-bellwood-4368384068?position=33&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=hJU49nWI1IgxWMiW8HQA0g%3D%3D)![Image 33](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Technical Recruiter & HR Generalist

#### [Bellwood](https://www.linkedin.com/company/bellwoodconsulting?trk=public_jobs_jserp-result_job-search-card-subtitle)

 United States  1 day ago    
* [Recruiter, Technical](https://www.linkedin.com/jobs/view/recruiter-technical-at-hadrian-4357731416?position=34&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=WhMOzWR86LpZJVTV3%2FfHiA%3D%3D)![Image 34](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Recruiter, Technical

#### [Hadrian](https://www.linkedin.com/company/hadrianautomation?trk=public_jobs_linkster_link)

 Los Angeles, CA  Be an early applicant   20 hours ago    
* [Talent Acquisition](https://www.linkedin.com/jobs/view/talent-acquisition-at-innova-solutions-4368321680?position=35&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=nHs2TH1tZ8lfc%2Fgxhc%2BaPQ%3D%3D)![Image 35](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition

#### [Innova Solutions](https://www.linkedin.com/company/innova-solutions?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Alabama, United States  Actively Hiring   1 day ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-agility-partners-4331353127?position=36&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=4V2XmJmwvlpGZjEfi4CODw%3D%3D)![Image 36](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [Agility Partners](https://www.linkedin.com/company/agilitypartners?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Columbus, Ohio Metropolitan Area  Actively Hiring +7 benefits   1 week ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-acquire-talent-partners-llc-4365994785?position=37&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=pmFkVa7VJ%2FWklPlUoQLU9A%3D%3D)![Image 37](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [Acquire Talent Partners LLC](https://www.linkedin.com/company/acquire-talent-partners-llc?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Brooklyn, NY  Medical insurance +5 benefits   1 week ago    
* [People Team Specialist](https://www.linkedin.com/jobs/view/people-team-specialist-at-insomnia-cookies-4342213978?position=38&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=0wqtXYzLs%2FMOcKqYeRzV6w%3D%3D)![Image 38](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### People Team Specialist

#### [Insomnia Cookies](https://www.linkedin.com/company/insomnia-cookies?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Philadelphia, PA  Be an early applicant   2 months ago    
* [University Relations Partner - Early Careers, AMS](https://www.linkedin.com/jobs/view/university-relations-partner-early-careers-ams-at-tiktok-4330891734?position=39&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=3H%2BIHUNX%2B%2F6i4WYVPDkK%2FA%3D%3D)![Image 39](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### University Relations Partner - Early Careers, AMS

#### [TikTok](https://www.linkedin.com/company/tiktok?trk=public_jobs_jserp-result_job-search-card-subtitle)

 New York, United States  Actively Hiring   3 weeks ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-mint-cannabis-4353920846?position=40&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=fx72fMFOLLIC6LfTPrITGw%3D%3D)![Image 40](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [Mint Cannabis](https://www.linkedin.com/company/mintcannabis?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Phoenix, AZ   2 weeks ago    
* [Onboarding Specialist](https://www.linkedin.com/jobs/view/onboarding-specialist-at-equiliem-4321506898?position=41&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=%2FyO9eF0Hm0BM4BiPTc%2BT2Q%3D%3D)![Image 41](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Onboarding Specialist

#### [Equiliem](https://www.linkedin.com/company/equiliem?trk=public_jobs_jserp-result_job-search-card-subtitle)

 United States  Actively Hiring +6 benefits   1 week ago    
* [Senior Technical Recruiter, Engineering](https://www.linkedin.com/jobs/view/senior-technical-recruiter-engineering-at-decagon-4368603988?position=42&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=ame5PPx0hgZ0jJlrz1CcIA%3D%3D)![Image 42](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Senior Technical Recruiter, Engineering

#### [Decagon](https://www.linkedin.com/company/decagon-ai?trk=public_jobs_jserp-result_job-search-card-subtitle)

 San Francisco, CA   21 hours ago    
* [Tech Executive Recruiter](https://www.linkedin.com/jobs/view/tech-executive-recruiter-at-google-4365979149?position=43&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=h03V777l1D8hxZ%2BiYn7Mxg%3D%3D)![Image 43](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Tech Executive Recruiter

#### [Google](https://www.linkedin.com/company/google?trk=public_jobs_jserp-result_job-search-card-subtitle)

 New York, NY  Actively Hiring   1 week ago    
* [![Image 44](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Emirates Group Vacancy Open Positions -113 Jobs Available Multiple Jobs Position - Apply Now #### AVIATION JOBS Indiana, United States 5 months ago](https://www.linkedin.com/jobs/view/emirates-group-vacancy-open-positions-113-jobs-available-multiple-jobs-position-apply-now-at-aviation-jobs-4290761529?position=44&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=%2BHr7OxZm%2BZykhqdoPAY96A%3D%3D&trk=public_jobs_jserp-result_search-card)
* [Talent Acquisition Operations Manager](https://www.linkedin.com/jobs/view/talent-acquisition-operations-manager-at-fanduel-4343729617?position=45&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=CIMVZp9FtWBpkhkQyNPj1Q%3D%3D)![Image 45](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Operations Manager

#### [FanDuel](https://www.linkedin.com/company/fanduel?trk=public_jobs_jserp-result_job-search-card-subtitle)

 New York, NY  Actively Hiring   1 week ago    
* [Talent Acquisition Specialist - Nearshore](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-nearshore-at-avicado-4356501797?position=46&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=jqhQ%2FUN3D%2BX%2B9AwD%2BIgNgQ%3D%3D)![Image 46](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist - Nearshore

#### [Avicado](https://www.linkedin.com/company/goavicado?trk=public_jobs_jserp-result_job-search-card-subtitle)

 United States  Be an early applicant   1 month ago    
* [Human Resources Specialist](https://www.linkedin.com/jobs/view/human-resources-specialist-at-mckinsey-company-4365160467?position=47&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=QHbbq860M8FoKO3IvlhAEQ%3D%3D)![Image 47](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Human Resources Specialist

#### [McKinsey & Company](https://www.linkedin.com/company/mckinsey?trk=public_jobs_jserp-result_job-search-card-subtitle)

 California, United States  Actively Hiring   1 week ago    
* [Human Resources](https://www.linkedin.com/jobs/view/human-resources-at-walmart-4359915553?position=48&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=4%2ByfS7JgdZiJb0k9ROj9wQ%3D%3D)![Image 48](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Human Resources

#### [Walmart](https://www.linkedin.com/company/walmart?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Pflugerville, TX  Actively Hiring   2 days ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-ga-telesis-4366214984?position=49&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=LaDrmsZDS8Lhtcab6Bl%2FRA%3D%3D)![Image 49](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [GA Telesis](https://www.linkedin.com/company/gatelesis?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Miami-Fort Lauderdale Area  Actively Hiring   1 week ago    
* [Human Resources Specialist](https://www.linkedin.com/jobs/view/human-resources-specialist-at-polaris-staffing-group-4359197039?position=50&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=t5mPHHHAijvPIizjBKZBOg%3D%3D)![Image 50](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Human Resources Specialist

#### [Polaris Staffing Group](https://www.linkedin.com/company/polaris-staffing-group?trk=public_jobs_jserp-result_job-search-card-subtitle)

 New York, NY   2 weeks ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-amazing-care-home-health-services-4365600694?position=51&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=3evlTVe%2B8R%2FquYYG4%2FNd%2Bw%3D%3D)![Image 51](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [Amazing Care Home Health Services](https://www.linkedin.com/company/amazing-care-home-health-services?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Dallas, TX   1 week ago    
* [Coordinator, Talent Acquisition](https://www.linkedin.com/jobs/view/coordinator-talent-acquisition-at-tower-research-capital-4359370263?position=52&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=M2CJZ4QhUqveiJbXCVeJ2w%3D%3D)![Image 52](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Coordinator, Talent Acquisition

#### [Tower Research Capital](https://www.linkedin.com/company/tower-research-capital?trk=public_jobs_jserp-result_job-search-card-subtitle)

 New York, United States  Actively Hiring   5 days ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-givelify-4359466230?position=53&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=QChFBlkEDBBwtLKpRGU%2Bdw%3D%3D)![Image 53](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [Givelify](https://www.linkedin.com/company/givelify?trk=public_jobs_jserp-result_job-search-card-subtitle)

 United States  Medical insurance +6 benefits   3 weeks ago    
* [Human Resources Specialist](https://www.linkedin.com/jobs/view/human-resources-specialist-at-magnify-4364958310?position=54&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=SrMyzRZssE0i774tVso6gw%3D%3D)![Image 54](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Human Resources Specialist

#### [Magnify](https://www.linkedin.com/company/magnifyyourtalent?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Charlotte Metro  Actively Hiring +4 benefits   2 weeks ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-morgan-hunter-4365857880?position=55&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=JounxWQ7GUypNXOBL3QDgw%3D%3D)![Image 55](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [Morgan Hunter](https://www.linkedin.com/company/morganhunterco?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Kansas City Metropolitan Area  Actively Hiring   1 week ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-clever-real-estate-4362951010?position=56&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=9x4vFAKGC6rHA5SS0kZL1w%3D%3D)![Image 56](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [Clever Real Estate](https://www.linkedin.com/company/cleverrealestate?trk=public_jobs_jserp-result_job-search-card-subtitle)

 United States  Medical insurance +5 benefits   2 weeks ago    
* [Talent Acquisition Specialist](https://www.linkedin.com/jobs/view/talent-acquisition-specialist-at-nyman-associates-inc-4365997571?position=57&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=aqPcxn0byi810uo%2FGvrxNA%3D%3D)![Image 57](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Talent Acquisition Specialist

#### [Nyman Associates, Inc](https://www.linkedin.com/company/nyman-associates-inc?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Fort Washington, PA  Actively Hiring +5 benefits   1 week ago    
* [HR Specialist](https://www.linkedin.com/jobs/view/hr-specialist-at-jinko-solar-co-ltd-4330246191?position=58&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=htRQpxzek8g2ehXz4GXfhg%3D%3D)![Image 58](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### HR Specialist

#### [Jinko Solar Co., Ltd.](https://cn.linkedin.com/company/jinko-solar-co-ltd-?trk=public_jobs_jserp-result_job-search-card-subtitle)

 United States  Actively Hiring   4 weeks ago    
* [Technical Recruiter, Early in Profession](https://www.linkedin.com/jobs/view/technical-recruiter-early-in-profession-at-microsoft-4359494766?position=59&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=0k84rsLR6ITKxaXd7PeE9Q%3D%3D)![Image 59](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Technical Recruiter, Early in Profession

#### [Microsoft](https://www.linkedin.com/company/microsoft?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Redmond, WA  Actively Hiring   3 days ago    
* [Recruiter (Tech & Non-Tech)](https://www.linkedin.com/jobs/view/recruiter-tech-non-tech-at-altimate-ai-4368801044?position=60&pageNum=0&refId=FoJMIRRN2h%2F4YnRSZXlsgw%3D%3D&trackingId=b%2FibXDPl5IZwiJ0xw8ExmQ%3D%3D)![Image 60](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/) ### Recruiter (Tech & Non-Tech)

#### [Altimate AI](https://www.linkedin.com/company/altimate-ai?trk=public_jobs_jserp-result_job-search-card-subtitle)

 Sunnyvale, CA  14 hours ago    

 See more jobs 

You've viewed all jobs for this search

### Search similar titles

* [Technical Recruiter jobs](https://www.linkedin.com/jobs/technical-recruiter-jobs?trk=public_jobs_similar-title)
* [Lead Technical Recruiter jobs](https://www.linkedin.com/jobs/lead-technical-recruiter-jobs?trk=public_jobs_similar-title)
* [Messaging Engineer jobs](https://www.linkedin.com/jobs/messaging-engineer-jobs?trk=public_jobs_similar-title)

 More searches  More searches 
* * [Technical Recruiter jobs](https://www.linkedin.com/jobs/technical-recruiter-jobs?trk=public_jobs_linkster_link)
    * [Lead Technical Recruiter jobs](https://www.linkedin.com/jobs/lead-technical-recruiter-jobs?trk=public_jobs_linkster_link)
    * [Messaging Engineer jobs](https://www.linkedin.com/jobs/messaging-engineer-jobs?trk=public_jobs_linkster_link)
    * [Data Warehouse Administrator jobs](https://www.linkedin.com/jobs/data-warehouse-administrator-jobs?trk=public_jobs_linkster_link)
    * [Senior Technical Recruiter jobs](https://www.linkedin.com/jobs/senior-technical-recruiter-jobs?trk=public_jobs_linkster_link)
    * [Sales Recruiter jobs](https://www.linkedin.com/jobs/sales-recruiter-jobs?trk=public_jobs_linkster_link)
    * [Alaant Workforce Solutions jobs](https://www.linkedin.com/jobs/alaant-workforce-solutions-jobs?trk=public_jobs_linkster_link)
    * [Heartland RV jobs](https://www.linkedin.com/jobs/heartland-rv-jobs?trk=public_jobs_linkster_link)
    * [LSQ Now eCapital jobs](https://www.linkedin.com/jobs/lsq-now-ecapital-jobs?trk=public_jobs_linkster_link)
    * [City of Redding jobs](https://www.linkedin.com/jobs/city-of-redding-jobs?trk=public_jobs_linkster_link)
    * [SAP Recruiter jobs](https://www.linkedin.com/jobs/sap-recruiter-jobs?trk=public_jobs_linkster_link)
    * [Staffing Recruiter jobs](https://www.linkedin.com/jobs/staffing-recruiter-jobs?trk=public_jobs_linkster_link)
    * [Senior Recruitment Executive jobs](https://www.linkedin.com/jobs/senior-recruitment-executive-jobs?trk=public_jobs_linkster_link)
    * [Technology Recruiter jobs](https://www.linkedin.com/jobs/technology-recruiter-jobs?trk=public_jobs_linkster_link)
    * [Lead Recruiter jobs](https://www.linkedin.com/jobs/lead-recruiter-jobs?trk=public_jobs_linkster_link)

    * [Data Warehouse Consultant jobs](https://www.linkedin.com/jobs/data-warehouse-consultant-jobs?trk=public_jobs_linkster_link)
    * [Recruiter jobs](https://www.linkedin.com/jobs/recruiter-jobs?trk=public_jobs_linkster_link)
    * [Talent Acquisition Executive jobs](https://www.linkedin.com/jobs/talent-acquisition-executive-jobs?trk=public_jobs_linkster_link)
    * [Freelance Recruiter jobs](https://www.linkedin.com/jobs/freelance-recruiter-jobs?trk=public_jobs_linkster_link)
    * [Talent Acquisition Specialist jobs](https://www.linkedin.com/jobs/talent-acquisition-specialist-jobs?trk=public_jobs_linkster_link)
    * [Idaho Department of Health and Welfare jobs](https://www.linkedin.com/jobs/idaho-department-of-health-and-welfare-jobs?trk=public_jobs_linkster_link)
    * [Human Resources Executive jobs](https://www.linkedin.com/jobs/human-resources-executive-jobs?trk=public_jobs_linkster_link)
    * [Engineering Recruiter jobs](https://www.linkedin.com/jobs/engineering-recruiter-jobs?trk=public_jobs_linkster_link)
    * [PRIMUS Global Services jobs](https://www.linkedin.com/jobs/primus-global-services-jobs?trk=public_jobs_linkster_link)
    * [Pei Wei jobs](https://www.linkedin.com/jobs/pei-wei-jobs?trk=public_jobs_linkster_link)
    * [Senior Human Resources Recruiter jobs](https://www.linkedin.com/jobs/senior-human-resources-recruiter-jobs?trk=public_jobs_linkster_link)
    * [Senior Consulting Project Manager jobs](https://www.linkedin.com/jobs/senior-consulting-project-manager-jobs?trk=public_jobs_linkster_link)
    * [Computer Science Teacher jobs](https://www.linkedin.com/jobs/computer-science-teacher-jobs?trk=public_jobs_linkster_link)
    * [Contract Technical Recruiter jobs](https://www.linkedin.com/jobs/contract-technical-recruiter-jobs?trk=public_jobs_linkster_link)
    * [Marketing Research Consultant jobs](https://www.linkedin.com/jobs/marketing-research-consultant-jobs?trk=public_jobs_linkster_link)

    * [Talent Acquisition Recruiter jobs](https://www.linkedin.com/jobs/talent-acquisition-recruiter-jobs?trk=public_jobs_linkster_link)
    * [Recruiting Team Lead jobs](https://www.linkedin.com/jobs/recruiting-team-lead-jobs?trk=public_jobs_linkster_link)
    * [Interim Recruiter jobs](https://www.linkedin.com/jobs/interim-recruiter-jobs?trk=public_jobs_linkster_link)
    * [Sourcer jobs](https://www.linkedin.com/jobs/sourcer-jobs?trk=public_jobs_linkster_link)
    * [Healthcare Recruiter jobs](https://www.linkedin.com/jobs/healthcare-recruiter-jobs?trk=public_jobs_linkster_link)
    * [International Recruiter jobs](https://www.linkedin.com/jobs/international-recruiter-jobs?trk=public_jobs_linkster_link)
    * [SAP Security Consultant jobs](https://www.linkedin.com/jobs/sap-security-consultant-jobs?trk=public_jobs_linkster_link)
    * [Services Sales Executive jobs](https://www.linkedin.com/jobs/services-sales-executive-jobs?trk=public_jobs_linkster_link)
    * [Senior Talent Acquisition Specialist jobs](https://www.linkedin.com/jobs/senior-talent-acquisition-specialist-jobs?trk=public_jobs_linkster_link)
    * [Clinical Informatics Specialist jobs](https://www.linkedin.com/jobs/clinical-informatics-specialist-jobs?trk=public_jobs_linkster_link)
    * [Senior Executive Human Resources jobs](https://www.linkedin.com/jobs/senior-executive-human-resources-jobs?trk=public_jobs_linkster_link)
    * [Nexwave jobs](https://www.linkedin.com/jobs/nexwave-jobs?trk=public_jobs_linkster_link)
    * [Senior Recruitment Specialist jobs](https://www.linkedin.com/jobs/senior-recruitment-specialist-jobs?trk=public_jobs_linkster_link)
    * [Resourcing Consultant jobs](https://www.linkedin.com/jobs/resourcing-consultant-jobs?trk=public_jobs_linkster_link)
    * [Talent Specialist jobs](https://www.linkedin.com/jobs/talent-specialist-jobs?trk=public_jobs_linkster_link)

    * [Associate Recruiter jobs](https://www.linkedin.com/jobs/associate-recruiter-jobs?trk=public_jobs_linkster_link)
    * [Human Resources Developer jobs](https://www.linkedin.com/jobs/human-resources-developer-jobs?trk=public_jobs_linkster_link)
    * [Junior Recruiter jobs](https://www.linkedin.com/jobs/junior-recruiter-jobs?trk=public_jobs_linkster_link)
    * [Acquisition Specialist jobs](https://www.linkedin.com/jobs/acquisition-specialist-jobs?trk=public_jobs_linkster_link)
    * [Talent Acquisition Lead jobs](https://www.linkedin.com/jobs/talent-acquisition-lead-jobs?trk=public_jobs_linkster_link)
    * [Information Assurance Consultant jobs](https://www.linkedin.com/jobs/information-assurance-consultant-jobs?trk=public_jobs_linkster_link)
    * [Sourcing Specialist jobs](https://www.linkedin.com/jobs/sourcing-specialist-jobs?trk=public_jobs_linkster_link)
    * [Senior Sales Recruiter jobs](https://www.linkedin.com/jobs/senior-sales-recruiter-jobs?trk=public_jobs_linkster_link)
    * [Student Web Developer jobs](https://www.linkedin.com/jobs/student-web-developer-jobs?trk=public_jobs_linkster_link)
    * [Network Consulting Engineer jobs](https://www.linkedin.com/jobs/network-consulting-engineer-jobs?trk=public_jobs_linkster_link)
    * [Network Support Manager jobs](https://www.linkedin.com/jobs/network-support-manager-jobs?trk=public_jobs_linkster_link)
    * [Psychoanalyst jobs](https://www.linkedin.com/jobs/psychoanalyst-jobs?trk=public_jobs_linkster_link)
    * [Hire Velocity jobs](https://www.linkedin.com/jobs/hire-velocity-jobs?trk=public_jobs_linkster_link)
    * [Human Resources Department jobs](https://www.linkedin.com/jobs/human-resources-department-jobs?trk=public_jobs_linkster_link)
    * [Voip Network Engineer jobs](https://www.linkedin.com/jobs/voip-network-engineer-jobs?trk=public_jobs_linkster_link)

* LinkedIn© 2026
* [About](https://about.linkedin.com/?trk=public_jobs_footer-about)
* [Accessibility](https://www.linkedin.com/accessibility?trk=public_jobs_footer-accessibility)
* [User Agreement](https://www.linkedin.com/legal/user-agreement?trk=public_jobs_footer-user-agreement)
* [Privacy Policy](https://www.linkedin.com/legal/privacy-policy?trk=public_jobs_footer-privacy-policy)
* [Your California Privacy Choices](https://www.linkedin.com/legal/california-privacy-disclosure?trk=public_jobs_footer-california-privacy-rights-act)
* [Cookie Policy](https://www.linkedin.com/legal/cookie-policy?trk=public_jobs_footer-cookie-policy)
* [Copyright Policy](https://www.linkedin.com/legal/copyright-policy?trk=public_jobs_footer-copyright-policy)
* [Brand Policy](https://brand.linkedin.com/policies?trk=public_jobs_footer-brand-policy)
* [Guest Controls](https://www.linkedin.com/psettings/guest-controls?trk=public_jobs_footer-guest-controls)
* [Community Guidelines](https://www.linkedin.com/legal/professional-community-policies?trk=public_jobs_footer-community-guide)
* * العربية (Arabic) 
    * বাংলা (Bangla) 
    * Čeština (Czech) 
    * Dansk (Danish) 
    * Deutsch (German) 
    * Ελληνικά (Greek) 
    * **English (English)**
    * Español (Spanish) 
    * فارسی (Persian) 
    * Suomi (Finnish) 
    * Français (French) 
    * हिंदी (Hindi) 
    * Magyar (Hungarian) 
    * Bahasa Indonesia (Indonesian) 
    * Italiano (Italian) 
    * עברית (Hebrew) 
    * 日本語 (Japanese) 
    * 한국어 (Korean) 
    * मराठी (Marathi) 
    * Bahasa Malaysia (Malay) 
    * Nederlands (Dutch) 
    * Norsk (Norwegian) 
    * ਪੰਜਾਬੀ (Punjabi) 
    * Polski (Polish) 
    * Português (Portuguese) 
    * Română (Romanian) 
    * Русский (Russian) 
    * Svenska (Swedish) 
    * తెలుగు (Telugu) 
    * ภาษาไทย (Thai) 
    * Tagalog (Tagalog) 
    * Türkçe (Turkish) 
    * Українська (Ukrainian) 
    * Tiếng Việt (Vietnamese) 
    * 简体中文 (Chinese (Simplified)) 
    * 正體中文 (Chinese (Traditional)) 

 Language 

Agree & Join LinkedIn

By clicking Continue to join or sign in, you agree to LinkedIn’s [User Agreement](https://www.linkedin.com/legal/user-agreement?trk=linkedin-tc_auth-button_user-agreement), [Privacy Policy](https://www.linkedin.com/legal/privacy-policy?trk=linkedin-tc_auth-button_privacy-policy), and [Cookie Policy](https://www.linkedin.com/legal/cookie-policy?trk=linkedin-tc_auth-button_cookie-policy).

[](https://www.linkedin.com/jobs/view/student-intern-at-oracle-4337757983/)

![Image 61](https://static.licdn.com/aero-v1/sc/h/7e5r1tyag1womwdkqzon9r2ib)
Sign in to view more jobs
-------------------------

 Email or phone  

 Password  

Show

[Forgot password?](https://www.linkedin.com/uas/request-password-reset?trk=csm-v2_forgot_password) Sign in 

Sign in with Email

or

New to LinkedIn? [Join now](https://www.linkedin.com/signup/cold-join?source=jobs_registration&trk=public_jobs_contextual-sign-in-modal_join-link)

By clicking Continue to join or sign in, you agree to LinkedIn’s [User Agreement](https://www.linkedin.com/legal/user-agreement?trk=linkedin-tc_auth-button_user-agreement), [Privacy Policy](https://www.linkedin.com/legal/privacy-policy?trk=linkedin-tc_auth-button_privacy-policy), and [Cookie Policy](https://www.linkedin.com/legal/cookie-policy?trk=linkedin-tc_auth-button_cookie-policy).
"""

    filtered = f.filter_text(raw_text, platform="others")
    
    assert "Information Technology Recruiter" in filtered
    # These terms should hit your 'trash' regex or score low enough to be removed
    assert "Unsubscribe" not in filtered
    assert "View in Browser" not in filtered

def test_jina_filter_character_limit():
    f = Filter()
    # Verified: your code uses len(final_text) > 4000
    huge_text = "A" * 5000 
    filtered = f.filter_text(huge_text, platform="others")
    assert len(filtered) <= 4000