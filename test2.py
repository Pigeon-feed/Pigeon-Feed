# from utils.extract_alerts_from_html import extract_and_store_alerts_from_html

# extract_and_store_alerts_from_html("temp_files/alerts.html")

import asyncio
from src.services.job_discoverer import JobDiscovererService

jobs = JobDiscovererService()

asyncio.run(
    jobs.run_once()
)

"""
2025-11-08 17:31:55,010 - INFO - ✅ Database ping successful.
2025-11-08 17:31:55,537 - INFO - ✅ Database initialized and indexes ensured.
2025-11-08 17:31:55,537 - INFO - ✅ JobDiscovererService initialized.
2025-11-08 17:31:55,539 - INFO - 🚀 Starting Job discoverer service run...
2025-11-08 17:31:55,666 - INFO - get_all_active_rss_feeds: found 42 active feeds.
2025-11-08 17:31:55,673 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/3893445825036438777 (Category: Data & AI)
2025-11-08 17:31:55,674 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/3893445825036438777
2025-11-08 17:31:55,677 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/2980088060801573798 (Category: Data & AI)
2025-11-08 17:31:55,677 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/2980088060801573798
2025-11-08 17:31:55,677 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/7976544783211589433 (Category: Data & AI)
2025-11-08 17:31:55,677 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/7976544783211589433
2025-11-08 17:31:55,678 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/3098653664811598471 (Category: Data & AI)
2025-11-08 17:31:55,678 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/3098653664811598471
2025-11-08 17:31:55,678 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/7976544783211587331 (Category: Data & AI)
2025-11-08 17:31:55,678 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/7976544783211587331
2025-11-08 17:31:55,678 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/2705108687112279242 (Category: Data & AI)
2025-11-08 17:31:55,678 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/2705108687112279242
2025-11-08 17:31:55,678 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/3893445825036435726 (Category: Data & AI)
2025-11-08 17:31:55,678 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/3893445825036435726
2025-11-08 17:31:55,678 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/3938497539374979617 (Category: Data & AI)
2025-11-08 17:31:55,678 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/3938497539374979617
2025-11-08 17:31:55,679 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/12029340761879808251 (Category: Data & AI)
2025-11-08 17:31:55,679 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/12029340761879808251
2025-11-08 17:31:55,679 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/11605518742979569057 (Category: Data & AI)
2025-11-08 17:31:55,679 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/11605518742979569057
2025-11-08 17:31:55,679 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/2778213361952934130 (Category: Data & AI)
2025-11-08 17:31:55,679 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/2778213361952934130
2025-11-08 17:31:55,679 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/17407010379332564123 (Category: Data & AI)
2025-11-08 17:31:55,679 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/17407010379332564123
2025-11-08 17:31:55,679 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/11767775444922804630 (Category: Data & AI)
2025-11-08 17:31:55,679 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/11767775444922804630
2025-11-08 17:31:55,679 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/2705108687112278983 (Category: Cloud & DevOps)
2025-11-08 17:31:55,679 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/2705108687112278983
2025-11-08 17:31:55,680 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/18149840022015593139 (Category: Cloud & DevOps)
2025-11-08 17:31:55,680 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/18149840022015593139
2025-11-08 17:31:55,680 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/4578463435006130793 (Category: Data & AI)
2025-11-08 17:31:55,680 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/4578463435006130793
2025-11-08 17:31:55,680 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/799380997627847544 (Category: Development)
2025-11-08 17:31:55,680 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/799380997627847544
2025-11-08 17:31:55,680 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/7976544783211586258 (Category: Development)
2025-11-08 17:31:55,680 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/7976544783211586258
2025-11-08 17:31:55,680 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/4068558626416437851 (Category: Development)
2025-11-08 17:31:55,680 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/4068558626416437851
2025-11-08 17:31:55,680 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/2333772621057090962 (Category: Development)
2025-11-08 17:31:55,680 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/2333772621057090962
2025-11-08 17:31:55,680 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/3098653664811600863 (Category: Development)
2025-11-08 17:31:55,680 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/3098653664811600863
2025-11-08 17:31:55,680 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/6187555789567863354 (Category: Internships / Ent
ry Level)                                                                                                                                                  2025-11-08 17:31:55,680 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/6187555789567863354
2025-11-08 17:31:55,680 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/16696054385369096347 (Category: Internships / En
try Level)                                                                                                                                                 2025-11-08 17:31:55,680 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/16696054385369096347
2025-11-08 17:31:55,680 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/15830421816523777529 (Category: Internships / En
try Level)                                                                                                                                                 2025-11-08 17:31:55,681 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/15830421816523777529
2025-11-08 17:31:55,681 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/8552718512450977351 (Category: Internships / Ent
ry Level)                                                                                                                                                  2025-11-08 17:31:55,681 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/8552718512450977351
2025-11-08 17:31:55,681 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/12415366218513514757 (Category: Internships / En
try Level)                                                                                                                                                 2025-11-08 17:31:55,681 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/12415366218513514757
2025-11-08 17:31:55,681 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/16814833011956167414 (Category: Internships / En
try Level)                                                                                                                                                 2025-11-08 17:31:55,681 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/16814833011956167414
2025-11-08 17:31:55,681 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/7976544783211589090 (Category: Internships / Ent
ry Level)                                                                                                                                                  2025-11-08 17:31:55,681 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/7976544783211589090
2025-11-08 17:31:55,682 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/12485802860060038602 (Category: Internships / En
try Level)                                                                                                                                                 2025-11-08 17:31:55,682 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/12485802860060038602
2025-11-08 17:31:55,682 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/18149840022015593959 (Category: Data & AI)
2025-11-08 17:31:55,682 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/18149840022015593959
2025-11-08 17:31:55,682 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/8293181657642325548 (Category: Development)
2025-11-08 17:31:55,682 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/8293181657642325548
2025-11-08 17:31:55,682 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/3289854208919349698 (Category: Data & AI)
2025-11-08 17:31:55,682 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/3289854208919349698
2025-11-08 17:31:55,683 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/8331691328320062980 (Category: Internships / Ent
ry Level)                                                                                                                                                  2025-11-08 17:31:55,683 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/8331691328320062980
2025-11-08 17:31:55,683 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/4679488057537570072 (Category: Internships / Ent
ry Level)                                                                                                                                                  2025-11-08 17:31:55,683 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/4679488057537570072
2025-11-08 17:31:55,683 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/1725568295927396927 (Category: Internships / Ent
ry Level)                                                                                                                                                  2025-11-08 17:31:55,683 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/1725568295927396927
2025-11-08 17:31:55,683 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/11767775444922802963 (Category: Development)
2025-11-08 17:31:55,683 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/11767775444922802963
2025-11-08 17:31:55,683 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/3938497539374978597 (Category: Development)
2025-11-08 17:31:55,683 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/3938497539374978597
2025-11-08 17:31:55,683 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/11269697418951203853 (Category: Development)
2025-11-08 17:31:55,683 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/11269697418951203853
2025-11-08 17:31:55,684 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/5193561100521985290 (Category: Development)
2025-11-08 17:31:55,684 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/5193561100521985290
2025-11-08 17:31:55,684 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/3098653664811601535 (Category: Development)
2025-11-08 17:31:55,684 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/3098653664811601535
2025-11-08 17:31:55,684 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/2428879106696953865 (Category: Development)
2025-11-08 17:31:55,684 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/2428879106696953865
2025-11-08 17:31:55,684 - INFO - Processing feed: https://www.google.com/alerts/feeds/04970812001629636310/14294102254806345104 (Category: Development)
2025-11-08 17:31:55,684 - INFO - Fetching RSS feed: https://www.google.com/alerts/feeds/04970812001629636310/14294102254806345104
2025-11-08 17:31:56,281 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/6187555789567863354 concurrently...
2025-11-08 17:31:56,294 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/11767775444922804630 concurrently...
2025-11-08 17:31:56,668 - INFO - No new entries for feed: https://www.google.com/alerts/feeds/04970812001629636310/3938497539374978597
2025-11-08 17:31:56,704 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/2333772621057090962 concurrently...
2025-11-08 17:31:56,705 - INFO - No new entries for feed: https://www.google.com/alerts/feeds/04970812001629636310/8331691328320062980
2025-11-08 17:31:56,720 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/7976544783211589433 concurrently...
2025-11-08 17:31:56,723 - INFO - Processing 7 entries from https://www.google.com/alerts/feeds/04970812001629636310/2980088060801573798 concurrently...
2025-11-08 17:31:56,727 - INFO - Processing 1 entries from https://www.google.com/alerts/feeds/04970812001629636310/4578463435006130793 concurrently...
2025-11-08 17:31:56,750 - INFO - Processing 5 entries from https://www.google.com/alerts/feeds/04970812001629636310/1725568295927396927 concurrently...
2025-11-08 17:31:56,754 - INFO - Processing 9 entries from https://www.google.com/alerts/feeds/04970812001629636310/2778213361952934130 concurrently...
2025-11-08 17:31:56,763 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/7976544783211587331 concurrently...
2025-11-08 17:31:56,788 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/2428879106696953865 concurrently...
2025-11-08 17:31:56,796 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/12485802860060038602 concurrently...
2025-11-08 17:31:56,799 - INFO - Processing 7 entries from https://www.google.com/alerts/feeds/04970812001629636310/12029340761879808251 concurrently...
2025-11-08 17:31:56,831 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/8293181657642325548 concurrently...
2025-11-08 17:31:56,876 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/5193561100521985290 concurrently...
2025-11-08 17:31:56,902 - INFO - Processing 12 entries from https://www.google.com/alerts/feeds/04970812001629636310/15830421816523777529 concurrently...
2025-11-08 17:31:56,928 - INFO - Processing 4 entries from https://www.google.com/alerts/feeds/04970812001629636310/12415366218513514757 concurrently...
2025-11-08 17:31:56,953 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/7976544783211589090 concurrently...
2025-11-08 17:31:56,954 - INFO - No new entries for feed: https://www.google.com/alerts/feeds/04970812001629636310/3893445825036435726
2025-11-08 17:31:56,962 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/7976544783211586258 concurrently...
2025-11-08 17:31:56,971 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/18149840022015593139 concurrently...
2025-11-08 17:31:56,979 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/18149840022015593959 concurrently...
2025-11-08 17:31:56,985 - INFO - Processing 19 entries from https://www.google.com/alerts/feeds/04970812001629636310/11605518742979569057 concurrently...
2025-11-08 17:31:56,989 - INFO - Processing 11 entries from https://www.google.com/alerts/feeds/04970812001629636310/4068558626416437851 concurrently...
2025-11-08 17:31:56,995 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/16814833011956167414 concurrently...
2025-11-08 17:31:57,001 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/8552718512450977351 concurrently...
2025-11-08 17:31:57,024 - INFO - Processing 16 entries from https://www.google.com/alerts/feeds/04970812001629636310/4679488057537570072 concurrently...
2025-11-08 17:31:57,025 - INFO - Processing 2 entries from https://www.google.com/alerts/feeds/04970812001629636310/3289854208919349698 concurrently...
2025-11-08 17:31:57,030 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/2705108687112279242 concurrently...
2025-11-08 17:31:57,035 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/11767775444922802963 concurrently...
2025-11-08 17:31:57,041 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/17407010379332564123 concurrently...
2025-11-08 17:31:57,041 - INFO - No new entries for feed: https://www.google.com/alerts/feeds/04970812001629636310/3938497539374979617
2025-11-08 17:31:57,042 - INFO - No new entries for feed: https://www.google.com/alerts/feeds/04970812001629636310/3893445825036438777
2025-11-08 17:31:57,047 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/3098653664811601535 concurrently...
2025-11-08 17:31:57,052 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/3098653664811600863 concurrently...
2025-11-08 17:31:57,053 - INFO - Processing 1 entries from https://www.google.com/alerts/feeds/04970812001629636310/799380997627847544 concurrently...
2025-11-08 17:31:57,059 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/2705108687112278983 concurrently...
2025-11-08 17:31:57,059 - INFO - No new entries for feed: https://www.google.com/alerts/feeds/04970812001629636310/16696054385369096347
2025-11-08 17:31:57,064 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/11269697418951203853 concurrently...
2025-11-08 17:31:57,068 - INFO - Processing 14 entries from https://www.google.com/alerts/feeds/04970812001629636310/14294102254806345104 concurrently...
2025-11-08 17:31:57,073 - INFO - Processing 20 entries from https://www.google.com/alerts/feeds/04970812001629636310/3098653664811598471 concurrently...
2025-11-08 17:31:58,493 - INFO - Found 20 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/6187555789567863354
2025-11-08 17:31:58,748 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/java-fullstack-developer-at-sidram-technologies-4321197348
2025-11-08 17:31:58,749 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/hiring-a-full-stack-freelancer-node-js-react-angular-ai-integr
ation-at-tripetrip-4321257295                                                                                                                              2025-11-08 17:31:58,870 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/front-end-developer-intern-at-webboost-solution-it-services-43
34763699                                                                                                                                                   2025-11-08 17:31:58,946 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/full-stack-developer-at-criclive-in-4321136541
2025-11-08 17:31:59,009 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/javascript-developer-at-hirewalks-academy-4321256179
2025-11-08 17:31:59,103 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/futures-technology-engineer-at-clarivate-4334700979
2025-11-08 17:31:59,109 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/full-stack-developer-rust-generative-ai-at-cortex-consultants-
llc-4334766584                                                                                                                                             2025-11-08 17:31:59,152 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/senior-software-engineer-at-intellistaff-services-pvt-ltd-4338
024317                                                                                                                                                     2025-11-08 17:31:59,294 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/databricks-developer-at-growel-softech-pvt-ltd-4338153490
2025-11-08 17:31:59,306 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/full-stack-engineer-at-prosapiens-hr-4320767764
2025-11-08 17:31:59,620 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/full-stack-developer-backend-focused-at-academigo-tm-432118724
6                                                                                                                                                          2025-11-08 17:31:59,676 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/mlops-engineer-go-jc-1567-2025-at-golden-opportunities-4337983
516                                                                                                                                                        2025-11-08 17:31:59,691 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/software-engineer-at-cozzera-4334674115
2025-11-08 17:31:59,705 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/guidewire-developer-claim-center-at-h3-technologies-llc-433479
5374                                                                                                                                                       2025-11-08 17:31:59,727 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/net-core-developer-at-randstad-digital-4321086500
2025-11-08 17:31:59,734 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/full-stack-engineer-at-tata-consultancy-services-4321286213
2025-11-08 17:31:59,740 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/mern-stack-developer-4334623777
2025-11-08 17:31:59,776 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/full-stack-developer-mern-at-marblex-4334813878
2025-11-08 17:31:59,872 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/full-stack-developer-at-tata-consultancy-services-4321106227
2025-11-08 17:31:59,895 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/back-end-developer-at-yayati-4334744380
2025-11-08 17:31:59,896 - INFO - Found 0 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/2333772621057090962
2025-11-08 17:31:59,925 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-software-engineer-indus-valley-partners-india-pvt-ltd-noida-
2-to-4-years-071125035286                                                                                                                                  2025-11-08 17:32:00,265 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-senior-product-manager-database-core-exasol-chennai-5-to-9-y
ears-061125503255                                                                                                                                          2025-11-08 17:32:00,266 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-my-sql-dba-ericsson-noida-bengaluru-3-to-6-years-07112502711
3                                                                                                                                                          2025-11-08 17:32:00,530 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-azure-devops-engineer-triveni-global-consulting-ahmedabad-su
rat-2-to-4-years-071125026351                                                                                                                              2025-11-08 17:32:00,602 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-aws-database-migration-specialist-tata-consultancy-services-
kolkata-pune-bengaluru-6-to-8-years-071125034550                                                                                                           2025-11-08 17:32:00,603 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-backend-developer-net-bizbrolly-solutions-noida-2-to-10-year
s-071125502643                                                                                                                                             2025-11-08 17:32:00,603 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-application-developer-sap-abap-hana-ibm-india-pvt-limited-gu
rugram-3-to-7-years-071125924831                                                                                                                           2025-11-08 17:32:00,603 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-technology-lead-java-backend-developer-clarity-consulting-hy
derabad-bengaluru-5-to-10-years-071125031559                                                                                                               2025-11-08 17:32:00,603 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-chief-architect-database-cyient-hyderabad-16-to-24-years-071
125019304                                                                                                                                                  2025-11-08 17:32:00,624 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-senior-devops-engineer-zymr-systems-pune-ahmedabad-4-to-8-ye
ars-071125503781                                                                                                                                           2025-11-08 17:32:00,625 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-senior-ai-engineer-developer-happiest-minds-technologies-ben
galuru-3-to-5-years-071125034910                                                                                                                           2025-11-08 17:32:00,655 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-network-engineer-3-tata-consultancy-services-chennai-8-to-10
-years-071125034666                                                                                                                                        2025-11-08 17:32:00,861 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-database-administrator-freelancer-catalys-mumbai-delhi-ncr-b
engaluru-5-to-9-years-071125929052                                                                                                                         2025-11-08 17:32:00,971 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-senior-azure-data-architect-and-performance-engineer-ionixx-
technologies-chennai-12-to-20-years-071125034545                                                                                                           2025-11-08 17:32:01,008 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-devops-engineer-accenture-solutions-pvt-ltd-hyderabad-3-to-8
-years-071125932204                                                                                                                                        2025-11-08 17:32:01,216 - INFO - Found 5 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/1725568295927396927
2025-11-08 17:32:01,217 - INFO - Found 20 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/11767775444922804630
2025-11-08 17:32:01,230 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-devops-engineer-l4-wipro-limited-hyderabad-5-to-8-years-0711
25922479                                                                                                                                                   2025-11-08 17:32:01,255 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-it-technology-services-specialist-hana-database-administrati
on-sap-india-pvt-ltd-bengaluru-7-to-12-years-071125503585                                                                                                  2025-11-08 17:32:01,271 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-sql-developer-m-r-consultants-corporation-noida-4-to-5-years
-071125014041                                                                                                                                              2025-11-08 17:32:01,325 - INFO - Found 1 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/4578463435006130793
2025-11-08 17:32:01,328 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-database-administrator-adani-group-noida-8-to-12-years-07112
5029163                                                                                                                                                    2025-11-08 17:32:01,337 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-supervisor-backend-developer-rsm-us-integrated-services-indi
a-private-limited-hyderabad-gachibowli-3-to-6-years-071125916229                                                                                           2025-11-08 17:32:01,338 - INFO - Found 0 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/7976544783211589433
2025-11-08 17:32:01,498 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-big-data-gcp-engineer-impetus-technologies-india-pvt-ltd-gur
ugram-bengaluru-7-to-12-years-161025021960                                                                                                                 2025-11-08 17:32:01,535 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-data-engineer-accenture-solutions-pvt-ltd-bengaluru-3-to-8-y
ears-071125931762                                                                                                                                          2025-11-08 17:32:01,542 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-senior-business-analyst-ai-projects-8-allianz-pune-8-to-10-y
ears-071125500360                                                                                                                                          2025-11-08 17:32:01,589 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-business-analyst-sutherland-bengaluru-7-to-12-years-07112502
1931                                                                                                                                                       2025-11-08 17:32:01,707 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-applied-ai-ml-associate-jp-morgan-chase-hyderabad-ahmedabad-
bengaluru-6-to-11-years-071125501833                                                                                                                       2025-11-08 17:32:01,762 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-machine-learning-scientist-uplers-bengaluru-1-to-5-years-061
125035033                                                                                                                                                  2025-11-08 17:32:01,763 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-business-analyst-projects-assistant-manager-level-apollo-hos
pitals-chennai-6-to-11-years-200525015312                                                                                                                  2025-11-08 17:32:01,812 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-data-scientist-medblue-innovations-private-limited-lucknow-3
-to-7-years-061125500552                                                                                                                                   2025-11-08 17:32:01,929 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-traditional-ai-ml-developer-pwc-india-mumbai-bengaluru-delhi
-ncr-5-to-10-years-071125022776                                                                                                                            2025-11-08 17:32:01,977 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-artificial-intelligence-engineer-pune-ahmedabad-3-to-6-years
-061125900527                                                                                                                                              2025-11-08 17:32:01,981 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-gen-ai-llm-ml-professional-golden-opportunities-chennai-3-to
-5-years-071125913469                                                                                                                                      2025-11-08 17:32:02,054 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-associate-business-analyst-data-engineering-cloud-data-engin
eering-exl-services-com-i-pvt-ltd-gurugram-1-to-5-years-071125503391                                                                                       2025-11-08 17:32:02,178 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-business-analyst-anz-banking-group-bengaluru-8-to-13-years-0
71125500485                                                                                                                                                2025-11-08 17:32:02,229 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-walk-in-aiml-genai-mlops-data-science-hyderabad-gar-capgemin
i-hyderabad-6-to-11-years-081025024122                                                                                                                     2025-11-08 17:32:02,268 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-data-engineer-food-cargill-india-pvt-ltd-bengaluru-2-to-7-ye
ars-071125501049                                                                                                                                           2025-11-08 17:32:02,287 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-azure-data-engineer-mnc-chennai-bangalore-hyderabad-kolkata-
sp-staffing-hyderabad-chennai-bengaluru-5-to-10-years-071125012097                                                                                         2025-11-08 17:32:02,388 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-gcp-data-engineer-architect-mnc-pan-india-sp-staffing-hydera
bad-pune-bengaluru-7-to-12-years-071125010201                                                                                                              2025-11-08 17:32:02,482 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-aws-devops-data-analyst-ai-engineer-fresher-only-hirelyz-bus
iness-solutions-madurai-tiruchirapalli-coimbatore-0-to-1-years-071125018907                                                                                2025-11-08 17:32:02,559 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-sr-data-engineer-ml-knowledge-mastercard-india-services-priv
ate-limited-pune-3-to-7-years-071125913022                                                                                                                 2025-11-08 17:32:02,584 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-python-spark-developer-3-12yrs-f2f-interview-chennai-bangalo
re-skyonn-technologies-chennai-bengaluru-7-to-12-years-200825012446                                                                                        2025-11-08 17:32:02,586 - INFO - Found 0 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/7976544783211587331
2025-11-08 17:32:03,753 - INFO - Found 7 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/2980088060801573798
2025-11-08 17:32:04,477 - INFO - Found 9 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/2778213361952934130
2025-11-08 17:32:06,676 - INFO - Found 20 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/2428879106696953865
2025-11-08 17:32:06,791 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/business-development-associate-hybrid-fresh-graduate-pri
mus-knowledge-specialists-inc-JV_IC2363574_KO0,52_KE53,85.htm?jl=1009889507187                                                                             2025-11-08 17:32:06,809 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/graduate-trainee-male-only-s2s-expert-solutions-pvt-ltd-
JV_IC2851180_KO0,26_KE27,55.htm?jl=1009874474258                                                                                                           2025-11-08 17:32:06,821 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/capital-markets-operations-associate-accenture-JV_IC2940
587_KO0,36_KE37,46.htm?jl=1009881702632                                                                                                                    2025-11-08 17:32:06,828 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/sales-development-representative-sdr-%E2%80%93-entry-lev
el-twopir-consulting-JV_KO0,50_KE51,68.htm?jl=1009929724431                                                                                                2025-11-08 17:32:06,867 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/stargazing-and-travel-experience-associate-astroden-obse
rvatory-JV_IC2895275_KO0,42_KE43,63.htm?jl=1009930279998                                                                                                   2025-11-08 17:32:06,900 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/junior-designer-glassesusa-JV_IC2421096_KO0,15_KE16,26.h
tm?jl=1009923835017                                                                                                                                        2025-11-08 17:32:06,911 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/business-development-trainee-softtrix-tech-solutions-pvt
-ltd-JV_IC4469455_KO0,28_KE29,60.htm?jl=1009873263746                                                                                                      2025-11-08 17:32:06,937 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/e-commerce-trainee-digixito-services-pvt-ltd-JV_IC447746
8_KO0,18_KE19,44.htm?jl=1009868674427                                                                                                                      2025-11-08 17:32:06,968 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/digital-marketing-and-seo-trainee-technowave-global-solu
tions-JV_IC2939907_KO0,33_KE34,61.htm?jl=1009899648716                                                                                                     2025-11-08 17:32:06,992 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/accounts-and-audit-trainee-sindhu-t-s-and-associates-cha
rtered-accountant-JV_KO0,26_KE27,73.htm?jl=1009899463176                                                                                                   2025-11-08 17:32:07,035 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/it-associate-waltermart-supermarket-inc-JV_IC2324589_KO0
,12_KE13,39.htm?jl=1009907629774                                                                                                                           2025-11-08 17:32:07,105 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/jr-business-consultant-fresher-zenerom-creative-lab-pvt-
ltd-JV_IC2887994_KO0,30_KE31,59.htm?jl=1009900520153                                                                                                       2025-11-08 17:32:07,135 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/business-development-executive-trainee-webeaz-technologi
es-pvt-ltd-JV_IC2868442_KO0,38_KE39,66.htm?jl=1009899584448                                                                                                2025-11-08 17:32:07,232 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/digital-marketing-internship-smart-hrms-smarthrmscloud-J
V_IC2833209_KO0,28_KE29,54.htm?jl=1009840866765                                                                                                            2025-11-08 17:32:07,310 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/tourism-sales-intern-fytrips-india-private-limited-JV_KO
0,20_KE21,50.htm?jl=1009899479671                                                                                                                          2025-11-08 17:32:07,373 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/junior-flutter-developer-sbg-industries-pvt-ltd-JV_KO0,2
4_KE25,47.htm?jl=1009900604315                                                                                                                             2025-11-08 17:32:07,428 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/content-creator-intern-factorhuman-resources-pvt-ltd-JV_
IC2887994_KO0,22_KE23,52.htm?jl=1009899398235                                                                                                              2025-11-08 17:32:07,457 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/qc-engineer-or-qc-get-trainee-icemake-refrigeration-ltd-
JV_IC2935226_KO0,29_KE30,55.htm?jl=1009840865527                                                                                                           2025-11-08 17:32:07,734 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-senior-software-engineer-walmart-labs-bengaluru-7-to-12-year
s-071125500563                                                                                                                                             2025-11-08 17:32:07,810 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-application-developer-accenture-solutions-pvt-ltd-kolkata-2-
to-5-years-071125931645                                                                                                                                    2025-11-08 17:32:07,812 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-software-engineer-natwest-digital-services-india-pvt-ltd-gur
ugram-bengaluru-2-to-5-years-071125927352                                                                                                                  2025-11-08 17:32:07,814 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-senior-software-engineer-sky-systems-inc-pune-7-to-12-years-
071125500477                                                                                                                                               2025-11-08 17:32:07,815 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-java-full-stack-developer-infosys-infosys-hyderabad-pune-ben
galuru-5-to-10-years-071125034384                                                                                                                          2025-11-08 17:32:07,828 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-senior-software-engineer-java-angular-clarivate-analytics-in
dia-private-limited-bengaluru-2-to-7-years-071125916236                                                                                                    2025-11-08 17:32:07,831 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-sr-software-engineer-backend-hdfc-bank-navi-mumbai-8-to-11-y
ears-071125029220                                                                                                                                          2025-11-08 17:32:07,831 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-lead-software-engineer-python-react-nec-software-solutions-i
ndia-mumbai-2-to-4-years-071125503629                                                                                                                      2025-11-08 17:32:07,842 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-senior-software-engineer-crisil-mumbai-4-to-6-years-07112550
0667                                                                                                                                                       2025-11-08 17:32:07,857 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-application-developer-accenture-solutions-pvt-ltd-bengaluru-
12-to-15-years-071125932075                                                                                                                                2025-11-08 17:32:07,868 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-software-engineer-uplers-delhi-ncr-2-to-5-years-071125029100
2025-11-08 17:32:08,034 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-sr-software-engineer-hyderabad-secunderabad-pune-chennai-ban
galore-bengaluru-dubai-5-to-8-years-041023902031                                                                                                           2025-11-08 17:32:08,150 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-bilingual-software-engineer-nec-corporation-chennai-0-to-0-y
ears-071125030291                                                                                                                                          2025-11-08 17:32:08,150 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-senior-software-engineer-test-philips-india-limited-bengalur
u-2-to-7-years-071125501240                                                                                                                                2025-11-08 17:32:08,158 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-associate-software-engineer-finstart-program-finastra-bengal
uru-0-to-3-years-071125503417                                                                                                                              2025-11-08 17:32:08,162 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-android-associate-programmer-uffizio-india-software-consulta
nt-pvt-ltd-valsad-0-to-2-years-071125503042                                                                                                                2025-11-08 17:32:08,188 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-mern-full-stack-developer-5-years-max-bhubaneswar-bengaluru-
7-to-12-years-071125021729                                                                                                                                 2025-11-08 17:32:08,188 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-sap-abap-full-stack-consultant-cmaa-advisors-bengaluru-6-to-
10-years-071125503722                                                                                                                                      2025-11-08 17:32:08,189 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-lead-full-stack-software-engineer-cigna-medical-group-bengal
uru-8-to-13-years-071125502693                                                                                                                             2025-11-08 17:32:08,230 - INFO - Found 2 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/12485802860060038602
2025-11-08 17:32:08,240 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-sr-software-engineer-wipro-ge-healthcare-private-limited-ben
galuru-6-to-11-years-071125500515                                                                                                                          2025-11-08 17:32:08,240 - INFO - Found 0 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/8293181657642325548
2025-11-08 17:32:09,485 - INFO - Found 7 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/12029340761879808251
2025-11-08 17:32:10,166 - INFO - Found 20 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/5193561100521985290
2025-11-08 17:32:10,326 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-oncogenomics-intern-non-stipend-lifecell-chennai-0-to-0-year
s-071125029912                                                                                                                                             2025-11-08 17:32:10,329 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-client-success-manager-it-recruiter-fresher-hirelyz-business
-solutions-salem-namakkal-coimbatore-0-to-1-years-071125034829                                                                                             2025-11-08 17:32:10,332 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-gujarat-graduate-engineer-trainee-mechanical-uflex-ltd-sanan
d-0-to-1-years-071125500262                                                                                                                                2025-11-08 17:32:10,336 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-international-voice-process-night-shift-28kctc-ahmedabad-fre
sher-arise-solutions-ahmedabad-0-to-3-years-071125034009                                                                                                   2025-11-08 17:32:10,381 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-social-media-intern-jodopay-com-bengaluru-0-to-6-years-07112
5503621                                                                                                                                                    2025-11-08 17:32:10,382 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-ca-intern-taxation-payu-india-gurugram-0-to-1-years-07112550
3617                                                                                                                                                       2025-11-08 17:32:10,382 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-engineer-trainee-trikaal-tech-enterprises-chennai-0-to-1-yea
rs-071125024101                                                                                                                                            2025-11-08 17:32:10,406 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-hiring-for-fresher-experience-healthcare-mumbai-airoli-the-c
areer-artist-thane-navi-mumbai-pune-0-to-4-years-071125034837                                                                                              2025-11-08 17:32:10,432 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-hr-intern-se-mentor-solutions-p-ltd-kochi-0-to-1-years-07112
5500782                                                                                                                                                    2025-11-08 17:32:10,433 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-trainee-parts-coordinator-wartsila-india-ltd-mumbai-navi-mum
bai-4-to-8-years-071125503150                                                                                                                              2025-11-08 17:32:10,436 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-trainee-it-support-vijaya-diagnostic-centre-limited-hyderaba
d-0-to-1-years-071125928804                                                                                                                                2025-11-08 17:32:10,436 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-pre-sales-intern-nagoba-electronics-bengaluru-0-to-1-years-0
71125030404                                                                                                                                                2025-11-08 17:32:10,476 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-hiring-for-graduate-fresher-voice-process-international-bpo-
wsne-consulting-gurugram-0-to-0-years-071125019861                                                                                                         2025-11-08 17:32:10,477 - INFO - Found 12 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/15830421816523777529
2025-11-08 17:32:10,478 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-enterprise-sales-executive-enterprise-sales-intern-stablx-ko
lkata-hyderabad-0-to-5-years-071125929070                                                                                                                  2025-11-08 17:32:10,546 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-intern-electrical-design-aerotec-bengaluru-0-to-1-years-0711
25501150                                                                                                                                                   2025-11-08 17:32:10,592 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-it-recruiter-fresher-to-2-years-zenbyte-technologies-chennai
-0-to-1-years-071125029126                                                                                                                                 2025-11-08 17:32:10,610 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-trainee-pierian-services-bengaluru-0-to-1-years-071125503481
2025-11-08 17:32:10,611 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-medical-coding-trainee-achievers-spot-karaikkudi-chennai-tho
othukudi-0-to-2-years-071125034478                                                                                                                         2025-11-08 17:32:10,619 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-network-engineering-intern-info-origin-nagpur-gondiya-raipur
-0-to-1-years-071125035003                                                                                                                                 2025-11-08 17:32:10,620 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-trainee-all-cad-services-private-limited-jaipur-0-to-1-years
-071125501552                                                                                                                                              2025-11-08 17:32:10,622 - INFO - Found 0 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/7976544783211589090
2025-11-08 17:32:10,649 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-in-senior-associate-angular-developer-data-analytics-pricewa
terhouse-coopers-service-delivery-center-kolkata-kolkata-5-to-10-years-071125502978                                                                        2025-11-08 17:32:10,661 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-sr-ios-developer-meritus-management-service-ahmedabad-5-to-1
0-years-071125035048                                                                                                                                       2025-11-08 17:32:10,665 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-android-developer-datamatics-bengaluru-2-to-7-years-07112503
4589                                                                                                                                                       2025-11-08 17:32:10,687 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-ios-developer-wattmonk-technologies-gurugram-1-to-4-years-07
1125027081                                                                                                                                                 2025-11-08 17:32:10,711 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-android-developer-firstatom-technologies-new-delhi-2-to-5-ye
ars-071125501585                                                                                                                                           2025-11-08 17:32:10,711 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-react-developer-refex-green-mobility-chennai-refex-industrie
s-chennai-2-to-4-years-071125030477                                                                                                                        2025-11-08 17:32:10,711 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-ui-developer-tekskills-india-private-limited-hyderabad-chenn
ai-bengaluru-4-to-8-years-071125923287                                                                                                                     2025-11-08 17:32:10,726 - INFO - Found 4 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/12415366218513514757
2025-11-08 17:32:10,726 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-ios-developer-kambaa-incorporation-coimbatore-2-to-3-years-0
71125034386                                                                                                                                                2025-11-08 17:32:10,726 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-angular-developer-tekskills-india-private-limited-hyderabad-
5-to-10-years-071125925160                                                                                                                                 2025-11-08 17:32:10,729 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-android-developer-novastrid-it-ventures-hyderabad-5-to-10-ye
ars-071125022123                                                                                                                                           2025-11-08 17:32:10,729 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-ios-developer-objective-c-swift-vintronics-consulting-bengal
uru-4-to-8-years-071125927443                                                                                                                              2025-11-08 17:32:10,731 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-android-developer-techno-kryon-chennai-2-to-3-years-07112550
1687                                                                                                                                                       2025-11-08 17:32:10,777 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-android-developer-v-d-global-solutions-coimbatore-1-to-4-yea
rs-071125501567                                                                                                                                            2025-11-08 17:32:10,822 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-ios-developer-playablo-bengaluru-0-to-5-years-071125501166
2025-11-08 17:32:10,847 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-frontend-developer-react-js-zensar-hyderabad-7-to-12-years-2
91025015615                                                                                                                                                2025-11-08 17:32:10,848 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-ios-developer-playablo-bengaluru-1-to-3-years-071125501584
2025-11-08 17:32:10,863 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-senior-associate-android-developer-with-kotlin-jetpack-compo
se-pricewaterhouse-coopers-service-delivery-center-kolkata-bengaluru-5-to-10-years-071125500944                                                            2025-11-08 17:32:10,864 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-ios-developer-tekskills-india-private-limited-pune-chennai-b
engaluru-10-to-15-years-071125917646                                                                                                                       2025-11-08 17:32:10,865 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-net-with-react-developer-techno-facts-solutions-hyderabad-2-
to-4-years-071125019530                                                                                                                                    2025-11-08 17:32:10,893 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-senior-mobile-developer-react-native-expo-invezza-technologi
es-pune-3-to-8-years-061125031964                                                                                                                          2025-11-08 17:32:10,894 - INFO - Found 0 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/7976544783211586258
2025-11-08 17:32:11,527 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/aws-devops-engineer-5-12-yrs-bengaluru-at-innova-esi-433466409
5                                                                                                                                                          2025-11-08 17:32:11,777 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/azure-devops-engineer-at-vagaro-4338123201
2025-11-08 17:32:11,945 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/mobile-application-developer-at-photojaanic-4338053614
2025-11-08 17:32:12,161 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/chief-information-security-officer-at-acies-4334716602
2025-11-08 17:32:12,162 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/android-kotlin-developer-automotive-domain-at-candy-code-techn
ologies-4337758589                                                                                                                                         2025-11-08 17:32:12,190 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/cybersecurity-intern-at-unified-mentor-private-limited-4321277
144                                                                                                                                                        2025-11-08 17:32:12,407 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/test-engineer-l3-at-wipro-4334776607
2025-11-08 17:32:12,499 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/android-developer-i-at-meesho-4334675965
2025-11-08 17:32:12,501 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/sr-information-security-engineer-network-and-endpoint-security
-at-servicenow-4334765534                                                                                                                                  2025-11-08 17:32:12,527 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/android-developer-at-parishram-resources-i-pvt-ltd-4338093455
2025-11-08 17:32:12,527 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/android-aaos-developer-at-cyient-4338043554
2025-11-08 17:32:12,527 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/guidewire-test-engineer-insurance-at-people-prime-worldwide-43
21196249                                                                                                                                                   2025-11-08 17:32:12,527 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/lead-mobile-engineer-at-sourcingxpress-4334855023
2025-11-08 17:32:12,528 - INFO - Found 18 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/18149840022015593139
2025-11-08 17:32:12,555 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/cyber-security-analyst-l2-at-wipro-4334665681
2025-11-08 17:32:12,555 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/security-engineer-at-accenture-in-india-4334715258
2025-11-08 17:32:12,612 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/information-security-officer-amei-gdds-at-air-liquide-43347247
16                                                                                                                                                         2025-11-08 17:32:12,685 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/mobile-application-developer-at-coregenx-it-solutions-and-busi
ness-consultancy-4338132962                                                                                                                                2025-11-08 17:32:12,801 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/technical-architect-security-at-wipro-4334705475
2025-11-08 17:32:12,815 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/cybersecurity-manager-at-applied-materials-india-4338101570
2025-11-08 17:32:12,987 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/infrastructure-security-analyst-at-isecurion-4321276019
2025-11-08 17:32:12,988 - INFO - Found 2 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/18149840022015593959
2025-11-08 17:32:16,002 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/marketing-internship-pan-india-fresher-mba-at-nobrokerhood-432
1156136                                                                                                                                                    2025-11-08 17:32:16,004 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/human-resources-intern-at-inventory-masters-4296532709
2025-11-08 17:32:16,085 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/college-intern-at-nutrithy-wellness-4337997752
2025-11-08 17:32:16,213 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/intern-saas-sales-human-resource-recruitment-at-recruitq-servi
ces-4334247715                                                                                                                                             2025-11-08 17:32:16,249 - INFO - Found 11 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/4068558626416437851
2025-11-08 17:32:16,344 - WARNING - Job page returned 403: https://www.naukri.com/job-listings-ui-ux-designer-intern-memat-digi-new-delhi-0-to-1-years-3110
25016670                                                                                                                                                   2025-11-08 17:32:16,380 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/human-resources-intern-at-cook-n-klean-4334526482
2025-11-08 17:32:16,426 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/human-resources-intern-at-octoloom-4334753523
2025-11-08 17:32:16,486 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/human-resources-intern-at-naukripoint-4321461799
2025-11-08 17:32:16,529 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/intern-at-redsky-technologies-4334564505
2025-11-08 17:32:16,568 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/ppc-intern-at-litlabs-4337879794
2025-11-08 17:32:16,569 - INFO - Found 10 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/16814833011956167414
2025-11-08 17:32:17,379 - INFO - Found 20 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/8552718512450977351
2025-11-08 17:32:17,829 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=4df00b3de1a908c1
2025-11-08 17:32:18,652 - INFO - Found 2 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/3289854208919349698
2025-11-08 17:32:19,107 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=a4d8e2a51876f6d6
2025-11-08 17:32:19,143 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=e07cda90ae9b9f20
2025-11-08 17:32:19,147 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=024c925ba4d48631
2025-11-08 17:32:19,228 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=74eba7e31898f142
2025-11-08 17:32:19,281 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=c825c80346fe753d
2025-11-08 17:32:19,344 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=e36fef2a3539e2c7
2025-11-08 17:32:19,466 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=ed52452aa5ec6053
2025-11-08 17:32:19,467 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=d8d4675b4a2ae87b
2025-11-08 17:32:19,580 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=16044375359bc2fa
2025-11-08 17:32:19,588 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=99c2446425717ae5
2025-11-08 17:32:19,609 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=24b19471420a27b7
2025-11-08 17:32:19,675 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=040c07b31d52360e
2025-11-08 17:32:19,758 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=5887722625fab5ec
2025-11-08 17:32:19,842 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=10e28442c3aa4497
2025-11-08 17:32:20,016 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=acb84040ea47f970
2025-11-08 17:32:20,400 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=298d10608de1a096
2025-11-08 17:32:20,469 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=ced94173ce56f8bc
2025-11-08 17:32:20,547 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=49afcca8de8237e9
2025-11-08 17:32:20,553 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=1508c4cd4082e7b2
2025-11-08 17:32:20,554 - INFO - Found 0 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/2705108687112279242
2025-11-08 17:32:20,820 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/lead-machine-learning-engineer-at-ups-4321167411
2025-11-08 17:32:20,821 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/data-analyst-at-exl-4338004373
2025-11-08 17:32:20,849 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/data-science-intern-at-um-it-solutions-4321066791
2025-11-08 17:32:20,861 - INFO - Found 20 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/11767775444922802963
2025-11-08 17:32:20,862 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/data-analyst-at-natwest-group-4334497382
2025-11-08 17:32:20,886 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/data-analyst-at-cozzera-4321068247
2025-11-08 17:32:21,063 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/artificial-intelligence-engineer-at-enerture-technologies-pvt-
ltd-4338052937                                                                                                                                             2025-11-08 17:32:21,092 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/data-analyst-intern-remote-flexible-duration-at-skillfied-ment
or-4334735265                                                                                                                                              2025-11-08 17:32:21,104 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=32700ef53717b1fc
2025-11-08 17:32:21,243 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/data-analyst-intern-at-webboost-solution-it-services-433466408
5                                                                                                                                                          2025-11-08 17:32:21,245 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/data-analyst-intern-at-unified-mentor-private-limited-43381416
01                                                                                                                                                         2025-11-08 17:32:21,249 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/machine-learning-intern-at-infrabyte-consulting-4334725690
2025-11-08 17:32:21,346 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=99839f62be70eb17
2025-11-08 17:32:21,514 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=2b656e453541f5d1
2025-11-08 17:32:21,662 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/lead-insight-at-analytics-vidhya-4321206105
2025-11-08 17:32:21,697 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=ca8abd400eaeeab1
2025-11-08 17:32:21,751 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/data-analytics-role-at-one-guardian-brands-4338032635
2025-11-08 17:32:21,754 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/artificial-intelligence-intern-at-swarmlens-4321226238
2025-11-08 17:32:21,756 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/data-analyst-trainer-intern-%E2%80%93-remote-at-zylentrix-4334
765299                                                                                                                                                     2025-11-08 17:32:21,757 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/machine-learning-intern-at-webs-it-solution-4334844397
2025-11-08 17:32:21,758 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/artificial-intelligence-intern-at-kaiva-4334631078
2025-11-08 17:32:21,758 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/data-analyst-wfh-at-analytics-training-hub-4321066888
2025-11-08 17:32:21,783 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/data-analyst-at-transunion-4334823531
2025-11-08 17:32:21,784 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=bad688bbafba118a
2025-11-08 17:32:21,784 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/analyst-at-dentsu-global-services-4321144156
2025-11-08 17:32:21,785 - WARNING - Job page returned 429: https://in.linkedin.com/jobs/view/data-analysis-trainee-at-medtoureasy-hyderabad-4338122380
2025-11-08 17:32:21,786 - INFO - Found 0 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/17407010379332564123
2025-11-08 17:32:21,840 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=bed12f38910d7d15
2025-11-08 17:32:21,888 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=9e5756af6b5b5cc6
2025-11-08 17:32:22,215 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=a2ff513d7ab1d11a
2025-11-08 17:32:22,332 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=5bcdac43f3984d7c
2025-11-08 17:32:22,372 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=d3b3145e7192d3d3
2025-11-08 17:32:22,404 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=2ab6a34b02e0bdf1
2025-11-08 17:32:22,424 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=bc2a6af3cdd27d7e
2025-11-08 17:32:22,457 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=e82f031aeb12a5fe
2025-11-08 17:32:22,473 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=c0739815d06b62d0
2025-11-08 17:32:22,480 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=f08365a0c78adc92
2025-11-08 17:32:22,485 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=e27557caefaf6227
2025-11-08 17:32:22,568 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=25a0298f485f6c70
2025-11-08 17:32:22,576 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=68266aa23cced297
2025-11-08 17:32:22,643 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=922fa6ffdf7c3acc
2025-11-08 17:32:22,644 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=c55ab2f5b4a9eee8
2025-11-08 17:32:22,669 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=14cee21200188a8f
2025-11-08 17:32:22,670 - INFO - Found 0 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/3098653664811601535
2025-11-08 17:32:22,728 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=ba77188444c2b8c3
2025-11-08 17:32:22,774 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=886d530517b4577b
2025-11-08 17:32:22,890 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=deb95909915b0de6
2025-11-08 17:32:22,957 - INFO - Found 19 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/11605518742979569057
2025-11-08 17:32:22,988 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=e7c1c95cc6769823
2025-11-08 17:32:23,087 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=969ec699be945de1
2025-11-08 17:32:23,108 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=4ab864159a619f1e
2025-11-08 17:32:23,120 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=e3fbcbf11e07d6c2
2025-11-08 17:32:23,124 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=d468a2a8b77865b1
2025-11-08 17:32:23,184 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=c95d4f4080e8092d
2025-11-08 17:32:23,185 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=e5b311c931b0dc26
2025-11-08 17:32:23,260 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=9e5756af6b5b5cc6
2025-11-08 17:32:23,296 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=76409e82ebfd5c7f
2025-11-08 17:32:23,313 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=0637e0c0277e8736
2025-11-08 17:32:23,344 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=d3b25769ff9e2a3d
2025-11-08 17:32:23,372 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=a348d6246a81c000
2025-11-08 17:32:23,420 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=5bd1d9e4b3f01e59
2025-11-08 17:32:23,449 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=025350d1741b967c
2025-11-08 17:32:23,492 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=b6c0d2b7236a1227
2025-11-08 17:32:23,535 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=558e9e725c4a881b
2025-11-08 17:32:23,536 - INFO - Found 0 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/3098653664811600863
2025-11-08 17:32:23,607 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=5a9ed94ceb31c91d
2025-11-08 17:32:23,691 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=2e2daad4c082509d
2025-11-08 17:32:23,822 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=8291f3bcd3aa1e22
2025-11-08 17:32:23,830 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=00c85e21d660b783
2025-11-08 17:32:23,836 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=f239b0215c691355
2025-11-08 17:32:23,937 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=bf3a4a14923209e1
2025-11-08 17:32:23,937 - INFO - Found 1 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/799380997627847544
2025-11-08 17:32:23,941 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=389fa129db1ee18d
2025-11-08 17:32:24,009 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=012d26a2a0ba398f
2025-11-08 17:32:24,080 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=9877220a1120501f
2025-11-08 17:32:24,110 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=8a6bc7cdd597abad
2025-11-08 17:32:24,147 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=cbb39e77d202a8b6
2025-11-08 17:32:24,175 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=83d68f77e3cfa1ba
2025-11-08 17:32:24,187 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=52a45ffb17e13e15
2025-11-08 17:32:24,217 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=3340cfb5b0609c45
2025-11-08 17:32:24,232 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=90a7489d7152dc87
2025-11-08 17:32:24,244 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=e54a11997d61afb0
2025-11-08 17:32:24,264 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=e3dc16a33cf85900
2025-11-08 17:32:24,285 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=b4ba96001ff3bd49
2025-11-08 17:32:24,362 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=f8664715f6324c7d
2025-11-08 17:32:24,409 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=49dc265f30847bbd
2025-11-08 17:32:24,409 - INFO - Found 0 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/2705108687112278983
2025-11-08 17:32:24,966 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/testing-senior-software-engineer-hsbc-JV_IC2856202_KO0,3
2_KE33,37.htm?jl=1009930586511                                                                                                                             2025-11-08 17:32:25,050 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/software-engineer-in-test-ssc-JV_IC2865319_KO0,25_KE26,2
9.htm?jl=1009866648935                                                                                                                                     2025-11-08 17:32:25,089 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/senior-software-engineer-i-lexisnexis-risk-solutions-JV_
IC2833209_KO0,26_KE27,52.htm?jl=1009929604034                                                                                                              2025-11-08 17:32:25,102 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/software-development-engineer-accenture-JV_IC2940587_KO0
,29_KE30,39.htm?jl=1009930820351                                                                                                                           2025-11-08 17:32:25,178 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/senior-software-engineer-product-security-and-vulnerabil
ity-management-dell-technologies-JV_IC2940587_KO0,70_KE71,88.htm?jl=1009930159287                                                                          2025-11-08 17:32:25,211 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/software-development-engineer-accenture-JV_IC5021997_KO0
,29_KE30,39.htm?jl=1009930820463                                                                                                                           2025-11-08 17:32:25,280 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/application-developer-accenture-JV_IC2921225_KO0,21_KE22
,31.htm?jl=1009914202969                                                                                                                                   2025-11-08 17:32:25,313 - WARNING - Job page returned 403: https://www.glassdoor.co.in/job-listing/junior-web-developer-netsterz-infotech-JV_IC4469455_KO0,
20_KE21,38.htm?jl=1009932364472                                                                                                                            2025-11-08 17:32:25,355 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=de085835b91715b3
2025-11-08 17:32:25,356 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=ebd010c168138dc0
2025-11-08 17:32:25,505 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=1c98ddaa310926de
2025-11-08 17:32:25,524 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=d7d013da9dbf28bf
2025-11-08 17:32:25,525 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=2db594a2fa258793
2025-11-08 17:32:25,563 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=f7ea09c47f8368c3
2025-11-08 17:32:25,563 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=312ce0dd850b1c63
2025-11-08 17:32:25,597 - INFO - Found 20 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/11269697418951203853
2025-11-08 17:32:25,597 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=9f6ff29991075ee5
2025-11-08 17:32:25,608 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=8d5a7e73c60f1421
2025-11-08 17:32:25,609 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=0968cfff3717fc1b
2025-11-08 17:32:25,744 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=9d0497e1c39beaf1
2025-11-08 17:32:25,823 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=fbfad144b611c096
2025-11-08 17:32:25,851 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=8dac59dcb556f9bc
2025-11-08 17:32:25,901 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=f4d744aa1fa39de2
2025-11-08 17:32:26,110 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=127b7c705047b3c6
2025-11-08 17:32:26,110 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=5d04c2cfa38fdc79
2025-11-08 17:32:26,111 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=16044375359bc2fa
2025-11-08 17:32:26,133 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=1c3ee996ab30c1e4
2025-11-08 17:32:26,203 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=6868749a68d5f0b0
2025-11-08 17:32:26,217 - WARNING - Job page returned 403: https://in.indeed.com/viewjob?jk=827f7e142ef45ed6
2025-11-08 17:32:26,217 - INFO - Found 0 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/3098653664811598471
2025-11-08 17:32:27,149 - INFO - Found 6 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/14294102254806345104
2025-11-08 17:32:28,014 - INFO - Found 16 valid new jobs from https://www.google.com/alerts/feeds/04970812001629636310/4679488057537570072
2025-11-08 17:32:34,011 - INFO - 🆕 Added 223 new jobs.
2025-11-08 17:32:34,012 - INFO - Saved 223 new jobs to the database.
2025-11-08 17:32:34,012 - INFO - Triggering Telegram Bot to send new jobs...
2025-11-08 17:32:34,012 - INFO - 
🎉 Job discoverer run complete.

"""