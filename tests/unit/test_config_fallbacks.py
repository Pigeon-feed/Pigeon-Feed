"""An inline fallback must never disagree with the value that actually runs.

Every one of these knobs is read as `getattr(Config, NAME, fallback)`. `Config` always defines
the attribute, so the fallback is unreachable -- which is exactly why it drifted: eight of them
still held pre-redesign values (ATS fetch workers 32 against a real 8, batch 800 against 80,
JobSpy targets 5 against 20). Nothing misbehaved, but anyone reading the adapter to answer
"how much work does a tick do?" got an answer four to ten times too large, and that question is
the one being asked about CPU on the server.
"""
import inspect
import re

import pytest

from src import orchestrator
from src.adapters import ats as ats_adapter
from src.adapters import jobspy as jobspy_adapter
from src.adapters import workday as workday_adapter
from src.config import Config

MODULES = [orchestrator, ats_adapter, jobspy_adapter, workday_adapter]

# `getattr(Config, "NAME", 123)` and `_cfg("NAME", 123)`
_PATTERNS = [
    re.compile(r'getattr\(\s*Config\s*,\s*"([A-Z0-9_]+)"\s*,\s*([0-9.]+)\s*\)'),
    re.compile(r'_cfg\(\s*"([A-Z0-9_]+)"\s*,\s*([0-9.]+)\s*\)'),
]


def _fallbacks():
    for mod in MODULES:
        src = inspect.getsource(mod)
        for pat in _PATTERNS:
            for name, literal in pat.findall(src):
                yield mod.__name__, name, float(literal)


def test_there_are_fallbacks_to_check():
    """Guards the test below against passing on an empty scan."""
    assert len(list(_fallbacks())) >= 10


@pytest.mark.parametrize("where,name,literal", sorted(set(_fallbacks())))
def test_the_fallback_matches_the_value_that_runs(where, name, literal):
    actual = getattr(Config, name, None)
    if actual is None or not isinstance(actual, (int, float)) or isinstance(actual, bool):
        pytest.skip(f"{name} is not a plain number on Config")
    assert float(actual) == literal, (
        f"{where} says {name}={literal:g} but Config says {actual:g}; the Config value is what "
        f"runs, so the literal is documentation that is wrong")
