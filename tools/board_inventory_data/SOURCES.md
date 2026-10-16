# Inventory data sources

Every redistributed source must be recorded here with its license and snapshot/revision. A row in
the inventory is candidate evidence, not a claim that the board is live.

## Latmay ATS Career Page URLs

- Source: <https://huggingface.co/datasets/latmay/ats-career-page-urls>
- Upstream revision: v1.1 (August 2026)
- License: CC BY 4.0
- Attribution: Latmay, <https://latmay.com>
- Upstream caveat: coverage is not exhaustive, liveness is not guaranteed, and platform
  proportions are not market share.

The inventory stores normalized candidate URLs and provenance derived from the upstream CSV. It
does not treat these rows as validated boards.

## LastRoundAI ATS company directory

- Source: <https://github.com/fyrosofttech/lastroundai-hiring-data>
- Pinned revision: `2816bfadd65b7bbec23701dd036bcc7496c729db`
- License: CC BY 4.0
- Imported file: `ats-directory/lastroundai-ats-company-directory-2026-08.csv`

## Open ATS Feed company directory

- Source: <https://github.com/veresk06/open-ats-feed>
- Pinned revision: `01b3908c8a8fe13bb4117cd2b2f7e2c7d489a108`
- Repository license: MIT; the directory README describes the collected URLs as public data
- Imported file: `actor/data/companies.json`

## ConorsCode Open Jobs Data

- Source: <https://github.com/ConorsCode/open-jobs-data>
- Imported revision: main snapshot fetched 2026-10-05
- License: MIT for the repository; employer feed data belongs to each employer
- Imported file: `companies.json`. The maintainer checks these boards in a daily fetch. The ten
  nested Workday rows are not representable by the generic slug import and were rejected rather
  than guessed; exact Workday evidence already comes from the production catalog and other sets.

## moonie0201 ATS directory

- Source: <https://github.com/moonie0201/ats-directory>
- Pinned revision: `055911218e6e359ef8600f2cd875932dfdfbd90b`
- License: CC0 1.0
- Imported file: `companies.jsonl.gz`

## Kaleb Confer live job-board directory

- Source: <https://kalebconfer-sys.github.io/job-board-directory/>
- Imported revision: page build dated 2026-10-02
- Upstream permission: the source page explicitly permits pulling the CSV without signup, key,
  or attribution
- Imported file: `job-board-directory.csv`

## First-party and existing local evidence

- `pigeon_prod_catalog`: read-only normalized import of Mongo `ats_boards` and `workday_boards`;
  first-party data, no raw dump or credential is tracked.
- `wayback_cdx`: existing `data/cand_wayback.json`, local snapshot dated 2026-09-22.
- `hacker_news_hiring`: existing `data/cand_hn.json`.
- `prober_*_live_hits`: positive rows from existing local `ats_prober` checkpoints. The validation
  table also retains matching negative verdicts, but failed name guesses are not added as boards.
- `company_career_pages`: public company career pages fetched with robots and request bounds;
  evidence retains only detected ATS URLs and source-page URLs. The full 2026-10-05 Wikidata
  pass checked 6,932 unique domains and 34,660 bounded pages, producing 485 findings (398
  distinct URLs) and 127 boards not already present in the inventory.
- `urlscan_search_public`: bounded public Search API results. Full result-network traces were not
  redistributed and require an operator API key.

## State of ATS 2026

- Source: <https://huggingface.co/datasets/kzahiri/state-of-ats-2026>
- Imported endpoint: <https://withresumeai.com/api/reports/state-of-ats-2026/csv>
- Imported revision: verified snapshot fetched 2026-10-05
- License: not stated on the public report page
- Filter: only rows whose `verified` field is true. The board candidate is formed from the
  platform plus `slug`, using `apply_host` for custom-domain platforms; `source_url` is only the
  report's citation and is not treated as a board. Unverified model-estimated assignments and
  non-URL one-label host values are excluded rather than guessed.

## Public SuccessFactors RMK host list

- Source: <https://gist.github.com/joergrech/c7c7415896897fc62192052c2f898209>
- Pinned revision: `055d3b63044af4b320d1e8d652fe98f50706b1b1`
- License: not stated; the inventory retains the factual public hostnames with attribution
- Filter: obvious `valhalla`, stage, test, demo, sandbox, and QA hosts are excluded. Every
  retained host remains candidate evidence until `successfactors_validate.py` proves it live or
  empty from a body-level vendor predicate.
