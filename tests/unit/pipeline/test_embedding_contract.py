"""The FEED half of the feed<->bot EMBEDDING contract.

The feed embeds every job. The bot embeds every user's profile into `interest_vector`. The two
are compared by cosine similarity in the bot's scorer, and semantic similarity is 40% of the
match score.

**A cosine between vectors from two different models is meaningless, and it does not fail
loudly.** It returns a perfectly plausible number in [-1, 1]. Nothing raises, nothing logs, and
the only symptom is that matching quietly gets worse.

That is not hypothetical. On 2026-08-09 the feed moved to `bge-small-en-v1.5` while the bot's
`user_vector.py` still had `all-MiniLM-L6-v2` hardcoded, and every semantic score was computed
across two unrelated vector spaces until it was caught by an audit.

So there are two halves to pin. This half says "the feed embeds with the agreed model, in the
agreed dimension, with the agreed query prefix". The other half lives in the bot repo as
tests/unit/test_embedding_contract.py. The values are duplicated ON PURPOSE, so that changing
one side alone fails a test instead of silently degrading every match.

Changing the model is a THREE-part change, and all three must land together:
  1. `EMBEDDING_MODEL` in feed/src/config.py
  2. `EMBEDDING_MODEL` in bot/core/config.py
  3. re-run `feed/tools/reembed_user_vectors.py --apply`

Job vectors self-heal (jobs age out in ~10 days and are re-embedded on the way in). User vectors
NEVER do -- a user who onboarded once keeps that model forever unless step 3 is run.
"""
import pathlib
import re

import pytest

from src.config import Config
from src.pipeline import embed

# The agreed values. Keep in step with bot/core/config.py.
EXPECTED_MODEL = "BAAI/bge-small-en-v1.5"
EXPECTED_DIM = 384
EXPECTED_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "

BOT_CONFIG = pathlib.Path(__file__).resolve().parents[4] / "bot" / "core" / "config.py"


def _capture():
    """Install a fake embedder that records the exact strings handed to the model.

    The point of these two tests is WHICH TEXT reaches the model, not the vector, so the fake
    returns zeros and keeps the inputs.
    """
    seen = {}

    def fake(texts):
        seen["texts"] = list(texts)
        return [[0.0] * EXPECTED_DIM for _ in seen["texts"]]

    embed.set_embedder(fake)
    return seen


class TestTheFeedHalf:
    def test_model_is_the_agreed_one(self):
        assert Config.EMBEDDING_MODEL == EXPECTED_MODEL

    def test_dimension_is_the_agreed_one(self):
        assert Config.EMBEDDING_DIM == EXPECTED_DIM

    def test_query_prefix_is_the_agreed_one(self):
        assert Config.EMBEDDING_QUERY_PREFIX == EXPECTED_QUERY_PREFIX

    def test_the_module_reads_config_rather_than_holding_a_literal(self):
        """A hardcoded model name in the module is exactly how the two halves drifted."""
        assert embed.MODEL_NAME == Config.EMBEDDING_MODEL
        assert embed.EMBED_DIM == Config.EMBEDDING_DIM
        assert embed.QUERY_PREFIX == Config.EMBEDDING_QUERY_PREFIX

    def test_a_job_is_embedded_as_a_PASSAGE_with_no_prefix(self):
        """BGE is asymmetric. Jobs are the corpus; only the searching side is prefixed.
        Prefixing a job would put it in the wrong role and match worse, silently."""
        seen = _capture()
        try:
            embed.embed_texts(["Senior Backend Engineer"])
            assert seen["texts"] == ["Senior Backend Engineer"]
            assert not seen["texts"][0].startswith(EXPECTED_QUERY_PREFIX)
        finally:
            embed.set_embedder(None)

    def test_a_query_IS_prefixed(self):
        seen = _capture()
        try:
            embed.embed_query("python backend")
            assert seen["texts"] == [EXPECTED_QUERY_PREFIX + "python backend"]
        finally:
            embed.set_embedder(None)


class TestTheOtherHalfAgrees:
    """Reads the bot's config directly when the sibling repo is checked out.

    The literal assertions above catch a careless change. THIS catches genuine drift -- one repo
    edited without the other, which is the failure that actually happened. Skipped when the bot
    repo is not present (CI runs the repos separately), so it is a local safety net rather than a
    build dependency.
    """

    @pytest.mark.skipif(not BOT_CONFIG.exists(), reason="bot repo not checked out alongside")
    def test_bot_declares_the_same_model_dim_and_prefix(self):
        src = BOT_CONFIG.read_text(encoding="utf-8")

        def declared(name):
            m = re.search(rf'^\s*{name}\s*=\s*(.+?)\s*$', src, re.M)
            assert m, f"{name} not found in bot/core/config.py"
            return m.group(1).strip()

        assert declared("EMBEDDING_MODEL").strip('"\'') == Config.EMBEDDING_MODEL, (
            "feed and bot disagree about the embedding model. Every semantic score is "
            "currently a cosine between two different vector spaces.")
        assert declared("EMBEDDING_DIM") == str(Config.EMBEDDING_DIM)
        assert declared("EMBEDDING_QUERY_PREFIX").strip('"\'') == Config.EMBEDDING_QUERY_PREFIX
