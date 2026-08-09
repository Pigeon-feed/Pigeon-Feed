"""Regenerate every user's `interest_vector` with the CURRENT embedding model.

WHY THIS EXISTS. Job vectors and user vectors are compared by cosine similarity, so they have to
come from the same model. Job vectors self-heal when the model changes -- jobs age out in ~10
days and are re-embedded on the way in. **User vectors never do.** A user who onboarded a year
ago keeps whatever model was current that day, forever, and the mismatch does not raise: the
cosine still returns a plausible number that means nothing.

That happened on 2026-08-09. The feed moved to bge-small while the bot still wrote MiniLM user
vectors, and semantic matching -- 40% of the match score -- was silently comparing two unrelated
vector spaces.

    python tools/reembed_user_vectors.py            # dry run: report, change nothing
    python tools/reembed_user_vectors.py --apply    # rewrite the vectors

NOTHING IS HARDCODED HERE. The model comes from Config.EMBEDDING_MODEL, and the profile text
comes from the bot's own `build_profile_text`, loaded from the bot repo. Re-implementing either
in this file would let the tool drift from the thing it is supposed to repair -- which is the
same class of bug it exists to fix.

The bot module is loaded BY FILE PATH on purpose. Importing `telegram_service.user_vector`
normally would execute the package's `__init__`, which imports `telegram` and every other bot
dependency; this tool runs from the feed's venv and does not have them. Loading the one file
directly needs only `core.config`, which is dependency-free.
"""
import argparse
import importlib.util
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from src.config import Config, logger          # noqa: E402
from src.database.db import Database           # noqa: E402

DEFAULT_BOT_PATH = pathlib.Path(__file__).resolve().parents[2] / "bot"


def load_bot_user_vector(bot_path: pathlib.Path):
    """Load the bot's user_vector module by path, without importing the bot package."""
    target = bot_path / "telegram_service" / "user_vector.py"
    if not target.exists():
        raise SystemExit(f"bot user_vector.py not found at {target}\n"
                         f"Pass --bot-path if the bot repo is somewhere else.")
    # `user_vector` does `from core.config import ...`, so the bot ROOT must be importable.
    sys.path.insert(0, str(bot_path))
    spec = importlib.util.spec_from_file_location("bot_user_vector", target)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true",
                    help="actually write. Without it this is a dry run.")
    ap.add_argument("--bot-path", default=str(DEFAULT_BOT_PATH),
                    help="path to the bot repo (default: the sibling ../bot)")
    ap.add_argument("--batch", type=int, default=50, help="progress print interval")
    a = ap.parse_args()

    uv = load_bot_user_vector(pathlib.Path(a.bot_path).resolve())

    # The guard that makes this tool safe to run at any time: if the two repos disagree about
    # the model, re-embedding would write vectors in a space the feed does not use, which is the
    # very failure being repaired. Refuse rather than make it worse.
    if uv.MODEL_NAME != Config.EMBEDDING_MODEL:
        raise SystemExit(
            f"MODEL MISMATCH -- refusing to run.\n"
            f"  feed Config.EMBEDDING_MODEL : {Config.EMBEDDING_MODEL}\n"
            f"  bot  user_vector.MODEL_NAME : {uv.MODEL_NAME}\n"
            f"Align both configs first, then re-run.")
    if uv.EMBED_DIM != Config.EMBEDDING_DIM:
        raise SystemExit(f"DIM MISMATCH: feed {Config.EMBEDDING_DIM} vs bot {uv.EMBED_DIM}")

    print(f"  model      : {Config.EMBEDDING_MODEL}  ({Config.EMBEDDING_DIM}-dim)")
    print(f"  query prefix used for user profiles: {Config.EMBEDDING_QUERY_PREFIX!r}")
    print(f"  bot repo   : {a.bot_path}")
    print(f"  mode       : {'APPLY (writing)' if a.apply else 'DRY RUN (no writes)'}\n")

    # `telegram_users` is the BOT's collection in the shared database, so it is reached through
    # the raw handle rather than a feed accessor -- the feed has no business owning a helper for
    # someone else's collection.
    db = Database()
    users_col = db.db["telegram_users"]
    users = list(users_col.find({}))
    print(f"  {len(users)} user(s) found\n")

    done = skipped = failed = 0
    t0 = time.perf_counter()
    for i, user in enumerate(users, 1):
        chat_id = user.get("_id")
        text = uv.build_profile_text(user)
        if not text:
            # Nothing to embed. Leaving the old vector would keep a stale-space vector in play,
            # so clear it and let the scorer fall back to rules-only matching, which is honest.
            skipped += 1
            print(f"   [skip] {chat_id}: empty profile "
                  f"(categories/experience/locations all unset)")
            if a.apply and user.get("interest_vector") is not None:
                users_col.update_one({"_id": chat_id},
                                     {"$set": {"interest_vector": None}})
            continue
        try:
            vec, _ = uv.build_user_vector(user)
        except Exception as e:
            failed += 1
            print(f"   [FAIL] {chat_id}: {type(e).__name__}: {e}")
            continue
        if vec is None:
            failed += 1
            print(f"   [FAIL] {chat_id}: embedding returned nothing")
            continue
        if a.apply:
            users_col.update_one({"_id": chat_id},
                                 {"$set": {"interest_vector": vec}})
        done += 1
        if i % a.batch == 0 or i == len(users):
            print(f"   {i}/{len(users)} processed ({time.perf_counter()-t0:.0f}s)")

    print(f"\n  re-embedded {done} | skipped {skipped} | failed {failed} "
          f"in {time.perf_counter()-t0:.0f}s")
    if not a.apply:
        print("\n  DRY RUN -- nothing was written. Re-run with --apply.")
    else:
        logger.info("User vectors re-embedded", extra={
            "event": "user_vectors_reembedded", "service": "Tools",
            "model": Config.EMBEDDING_MODEL, "done": done,
            "skipped": skipped, "failed": failed})


if __name__ == "__main__":
    main()
