"""Keep Gemini setup guidance consistent with the measured Free Tier limits."""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def words(path: str) -> str:
    text = (ROOT / path).read_text(encoding="utf-8")
    return " ".join(text.replace("**", "").replace("\n# ", " ").split()).lower()


@pytest.mark.parametrize("path", [
    "README.md",
    "docs/getting-started.md",
    "docs/local-setup.md",
    "docs/model-configuration.md",
    "docs/cli-reference.md",
    "factory_app/AGENTS.md",
    ".env.example",
])
def test_free_setup_explains_quota_and_paid_opt_in(path: str) -> None:
    copy = words(path)
    assert "free tier" in copy and "quota" in copy
    assert "paid project only if" in copy
    assert "free tier key runs out" not in copy


def test_full_build_evidence_stays_scoped_to_the_observed_quota() -> None:
    copy = words("docs/model-configuration.md")
    assert "december 12, 2026, one free tier project" in copy
    assert "20 requests for `gemini-3.8-flash`" in copy
    assert "13 validated factory builds logged 26–48" in copy
    assert "lower bounds" in copy
    assert "not been verified within that 20-request quota" in copy
    assert "#issuecomment-7657169359" in copy
