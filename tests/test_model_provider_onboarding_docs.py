"""Onboarding says a build needs a billing-enabled Gemini key, never a Free Tier one.

Live batch 7 (mozaiks#1198, 2026-12-12): a Google AI Studio Free Tier project
allowed 20 ``gemini-3.8-flash`` requests a day, and every validated build
recorded from December 7 to 9, 2026 made at least 26. A user who followed the
old advice to test with a Free Tier key could not finish a single build.
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

# Every surface a new user reads before the first build.
ONBOARDING_FILES = (
    "README.md",
    "docs/getting-started.md",
    "docs/local-setup.md",
    "docs/model-configuration.md",
    "docs/cli-reference.md",
    ".env.example",
    "mozaiks_cli/commands/init.py",
    "mozaiks_cli/agent_guidance/templates/AGENTS.md",
    "factory_app/workflows/extended_orchestration/ui/transitions/AppTypeSelector.js",
)

# Phrases of the retired advice that sent users to a Free Tier key for builds.
RETIRED_ADVICE = (
    "for no-cost testing",
    "for free quota",
    "stay within its quota",
    "check your free tier project",
    "free quota depends",
    "free quota on eligible free tier projects",
)


def _words(relative_path: str) -> str:
    # Comment markers are dropped so that a sentence wrapped across commented
    # lines, as in .env.example, still reads as one sentence.
    lines = (REPO_ROOT / relative_path).read_text(encoding="utf-8").splitlines()
    return " ".join(" ".join(line.strip().lstrip("#").split()) for line in lines).lower()


@pytest.mark.parametrize("relative_path", ONBOARDING_FILES)
def test_onboarding_says_builds_need_a_billing_enabled_key(relative_path: str) -> None:
    words = _words(relative_path)

    assert "project with billing enabled" in words, f"{relative_path} does not say builds need billing"
    assert "free tier" in words and "partway through" in words, (
        f"{relative_path} does not say a Free Tier key runs out partway through a build"
    )


@pytest.mark.parametrize("relative_path", ONBOARDING_FILES)
def test_onboarding_never_recommends_a_free_tier_key_for_builds(relative_path: str) -> None:
    words = _words(relative_path)

    for phrase in RETIRED_ADVICE:
        assert phrase not in words, f"{relative_path} still says {phrase!r}"
