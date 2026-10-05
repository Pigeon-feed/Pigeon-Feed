# Tracked board-inventory snapshot

This directory is the Git representation of the local board inventory. The working DuckDB file
is `data/board_inventory.duckdb` and is deliberately ignored: Git stores every changed binary
database as another opaque blob, whereas these deterministic CSV shards have useful diffs and
can be merged.

Rebuild the working database after cloning:

```text
python tools/board_inventory.py restore
```

Normal `ingest`, `ingest-url`, `import-prober`, `import-catalog`, and `promote --execute` commands
refresh this snapshot automatically. Raw downloads, credentials, cookies, paid-export contact
fields, and raw Mongo dumps are never stored here; the normalized first-party catalog evidence is.

See `docs/board-inventory.md` for the workflow and data contract.
