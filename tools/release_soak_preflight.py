"""Development-only D04 preflight for one final integrated release soak."""
from __future__ import annotations

import json
import os


def run():
    if os.getenv("DEVELOPMENT_MODE") != "1":
        raise RuntimeError("release soak preflight requires DEVELOPMENT_MODE=1")

    from src.config import Config
    from src.maintenance import _catalog_request_scope, run_wellfound_catalog_refresh
    from src.registry import source_catalogs
    from src.sources import wellfound

    if not (Config.WELLFOUND_ENABLED or Config.WELLFOUND_FETCH_ONLY):
        raise RuntimeError("Wellfound must be enabled for the final release soak")
    if run_wellfound_catalog_refresh() is not True:
        raise RuntimeError("Wellfound catalog refresh did not complete")
    catalog = source_catalogs.load("wellfound_roles") or {}
    roles = list(catalog.get("values") or [])
    if len(roles) < 400:
        raise RuntimeError(f"Wellfound catalog is incomplete: {len(roles)} roles")
    slug = "software-engineer" if "software-engineer" in roles else roles[0]
    session = wellfound._session()
    try:
        with _catalog_request_scope("listing:wellfound", float(Config.WELLFOUND_START_GAP_S)):
            rows, result = wellfound.fetch_target(
                session, {"kind": "role", "slug": slug, "page": 1},
                lambda hashes: set(hashes),
            )
    finally:
        session.close()
    if not result.get("ok"):
        raise RuntimeError("Wellfound representative residual page did not parse")
    return {"catalog_count": len(roles), "catalog_version": catalog.get("version"),
            "representative_slug": slug, "residual_rows_seen": result.get("rows_seen", 0),
            "residual_page_count": result.get("page_count"), "emitted": len(rows)}


def main():
    try:
        print(json.dumps(run(), sort_keys=True))
    except Exception as exc:
        print(json.dumps({"status": "failed", "error_type": type(exc).__name__,
                          "error": str(exc)[:300]}, sort_keys=True))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
