"""The homework benchmark: marking an answer, and the figures read from a request's record."""
import importlib.util
import math
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "homework_bench", Path(__file__).resolve().parents[3] / "scripts" / "homework_bench.py")
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)


@pytest.mark.parametrize("answer, want, right", [
    ("391", 391, True),
    ("x = 3 or 1/2.\n\n**Final answer:** 3", 3, True),
    ("Final answer: $y(\\pi)=1-\\frac{\\pi}{4}\\approx 0.2146$", 1 - math.pi / 4, True),
    ("We get 0.5 at first.\nFinal answer: 0.25", 0.5, False),  # only the final answer counts
    ("Final answer: \u22123", -3, True),  # a printed minus sign
    ("**Final answer:** \\(\\displaystyle\\frac12\\).", 0.5, True),
    ("Final answer: $\\dfrac{3}{4}$", 0.75, True),
    ("Final answer: 1/2", 0.5, True),
    ("Final answer: 1/2", 2, False),
    ("", 128, False),
    ("anything", None, None),
])
def test_marking(answer, want, right):
    assert bench.is_right(answer, want) is right


def test_figures_split_hidden_and_shown_tokens():
    f = bench.figures({"elapsed_s": 60.0, "event": {"ttft_ms": 25_000, "completion_tokens": 70, "timings": {
        "prompt_n": 12, "cache_n": 900, "prompt_ms": 1500, "predicted_n": 120, "predicted_per_token_ms": 400}}})
    assert (f["hidden_tokens"], f["shown_tokens"], f["tokens_per_s"]) == (50, 70, 2.5)
    assert (f["read_tokens"], f["reused_tokens"], f["read_s"], f["first_word_s"]) == (12, 900, 1.5, 25.0)


def test_figures_survive_a_request_without_timings():
    f = bench.figures({"elapsed_s": 1.0, "event": {}})
    assert f["total_s"] == 1.0 and f["tokens_per_s"] is None and f["hidden_tokens"] is None
