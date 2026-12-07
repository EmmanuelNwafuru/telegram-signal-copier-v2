"""Replay tests for the AI intent schema.

Each case is a real-shaped model output plus the actions the bot is allowed
to execute from it. This runs without network or a live Gemini key, so every
prompt/model change can be evaluated against the same labeled set before it
is trusted with money.
"""
import json
from pathlib import Path

import pytest

import ai_intent

CASES_FILE = (Path(__file__).parent / "fixtures" / "ai_intent"
              / "replay_cases.jsonl")


def _load_cases():
    cases = []
    for line in CASES_FILE.read_text(encoding="utf-8").splitlines():
        if line.strip():
            cases.append(json.loads(line))
    return cases


CASES = _load_cases()


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_replay_case(case):
    parsed = ai_intent._parse_json(case["model_output"])
    out = ai_intent._normalize(parsed)

    assert [i["action"] for i in out] == case["expected_actions"]

    if "expected_rejected" in case:
        assert [i.get("_rejected") for i in out if i.get("_rejected")] \
            == case["expected_rejected"]
    if "expected_price" in case:
        assert out[0]["price"] == pytest.approx(case["expected_price"])
    if "expected_fraction" in case:
        assert out[0]["fraction"] == case["expected_fraction"]


def test_prompt_file_exists_for_active_version():
    path = ai_intent._PROMPTS_DIR / f"{ai_intent.PROMPT_VERSION}.txt"
    assert path.exists(), f"active prompt version {ai_intent.PROMPT_VERSION} missing"
    assert ai_intent.PROMPT.strip(), "prompt loaded empty"
