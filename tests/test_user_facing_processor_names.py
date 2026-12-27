"""Public text names MozaiksPay, never the payment processor behind it.

ADR 0029 ("Naming and honesty") makes the public repository user-facing: its
Markdown, the reference build prompts and the subscription policy table name
MozaiksPay only. A processor may be named in exactly one docs region, the
"Legal and disclosure limits" section of ADR 0029, for text counsel requires.

Matching is case-insensitive on letter boundaries rather than ``\\b``: an
underscore or digit next to the name still matches (an environment variable or
a module name), while a longer word that merely contains a name, such as a
fabric pattern, does not.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

# A fixed list: a processor missing from it is not caught, so review of the
# exact head remains the guard for any other name (ADR 0029). Processors whose
# names are ordinary words (square, paddle, a person's name) match only in
# forms that point at the processor, such as its domain, package or product,
# so a paddle board rental or a user called Mollie is not a hit.
_PROCESSOR_WORDS = "|".join(
    (
        "stripe",
        "paypal",
        "braintree",
        "adyen",
        "razorpay",
        "lemon ?squeezy",
        "worldpay",
        "klarna",
        "gocardless",
        r"checkout\.com",
        r"authorize\.net",
        "squareup",
        "square,? inc",
        r"paddle[ _.-]?(?:billing|checkout|js|com|api)",
        r"mollie[ _.-]?(?:api|payments|com)",
    )
)
PROCESSOR_NAME = re.compile(
    rf"(?<![a-z])(?:{_PROCESSOR_WORDS})(?![a-z])|@(?:paddle|mollie)/",
    re.IGNORECASE,
)

SCOPE_PATHSPECS = (
    "*.md",
    "scripts/journeys/*.json",
    "mozaiksai/core/subscriptions/policy_table.yaml",
)

# The only regions where a processor may be named, by exact path and heading.
LEGAL_SECTIONS = {
    "docs/adr/0029-deterministic-subscriptions.md": "## Legal and disclosure limits",
}


def _scoped_files() -> list[str]:
    output = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *SCOPE_PATHSPECS],
        cwd=REPO_ROOT,
    ).decode("utf-8")
    return sorted({entry for entry in output.split("\0") if entry})


def _legal_line_numbers(relative: str, lines: list[str]) -> set[int]:
    heading = LEGAL_SECTIONS.get(relative)
    if heading is None:
        return set()
    starts = [index for index, line in enumerate(lines) if line.rstrip() == heading]
    assert len(starts) == 1, f"{relative} must contain {heading!r} exactly once"
    allowed: set[int] = set()
    for index in range(starts[0] + 1, len(lines)):
        if lines[index].startswith("## "):
            break
        allowed.add(index + 1)
    return allowed


def test_scope_covers_public_text() -> None:
    files = set(_scoped_files())
    for expected in (
        "README.md",
        "CLAUDE.md",
        "AGENTS.md",
        "CHANGELOG.md",
        "docs/adr/0029-deterministic-subscriptions.md",
        "mozaiksai/core/subscriptions/policy_table.yaml",
        "scripts/journeys/tool-lending-library.json",
    ):
        assert expected in files, expected
    for relative in LEGAL_SECTIONS:
        assert relative in files, relative


def test_public_text_names_no_payment_processor() -> None:
    hits: list[str] = []
    for relative in _scoped_files():
        path = REPO_ROOT / relative
        if not path.is_file():
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        allowed = _legal_line_numbers(relative, lines)
        for number, line in enumerate(lines, start=1):
            if number in allowed:
                continue
            if PROCESSOR_NAME.search(line):
                hits.append(f"{relative}:{number}:{line.strip()}")
    assert not hits, (
        "Public text must name MozaiksPay, not the payment processor behind it "
        "(ADR 0029). Rewrite these lines, or move counsel-required text into the "
        "ADR's legal section:\n" + "\n".join(hits)
    )


@pytest.mark.parametrize(
    "text",
    [
        "Stripe",
        "STRIPE_SECRET_KEY",
        "@stripe/stripe-js",
        "stripe_client",
        "Stripe's dashboard",
        "pay with PayPal",
        "Lemon Squeezy",
        "lemonsqueezy",
        "paddle_billing",
        "Paddle Billing",
        "paddle.com",
        "@paddle/paddle-js",
        "mollie_api",
        "@mollie/api-client",
        "Checkout.com",
        "Authorize.Net",
        "Worldpay",
        "pay later with Klarna",
        "GoCardless",
        "squareup.com",
        "Square, Inc.",
    ],
)
def test_processor_name_matches(text: str) -> None:
    assert PROCESSOR_NAME.search(text), text


@pytest.mark.parametrize(
    "text",
    [
        "pinstripe",
        "pinstripes",
        "a square image",
        "square up the corners",
        "paddleboard",
        "A kayak and paddle board rental shop",
        "Mollie signs in as an admin",
        "the checkout page",
        "MozaiksPay",
    ],
)
def test_processor_name_ignores_ordinary_words(text: str) -> None:
    assert not PROCESSOR_NAME.search(text), text
