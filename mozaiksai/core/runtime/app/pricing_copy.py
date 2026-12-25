"""Display copy for a pricing tab, shared by subscriptions.yaml groups and page config.

The same optional fields are accepted on a ``pricing_catalog`` group (one tab)
and on a ``PricingCatalog`` page section (every tab), with the same shapes as
the chat-ui ``PricingCatalog`` props: ``entry_line``, ``strip``, ``faq`` and
``compare``. They are display text only: they grant nothing and must promise
only what the plans grant.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field, field_validator

_APP_PATH = re.compile(r"^/(?!/)[^\s\\]{0,511}$")


class PricingCopyModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PricingLink(PricingCopyModel):
    """An in-app link, such as "Start free" to /signup."""

    label: str = Field(min_length=1, max_length=80)
    href: str

    @field_validator("href")
    @classmethod
    def _app_path(cls, value: str) -> str:
        if not _APP_PATH.fullmatch(value):
            raise ValueError("href must be an app path that starts with a single /")
        return value


class PricingEntryLine(PricingCopyModel):
    """One line under the cards, for example a free entry point."""

    text: str = Field(min_length=1, max_length=240)
    action: PricingLink | None = None


class PricingFaqItem(PricingCopyModel):
    question: str = Field(min_length=1, max_length=240)
    answer: str = Field(min_length=1, max_length=1200)


class PricingCompareRow(PricingCopyModel):
    label: str = Field(min_length=1, max_length=120)
    note: str | None = Field(default=None, max_length=240)
    # plan_id -> True (included), False (not included) or short text.
    values: dict[str, bool | str]


class PricingCompare(PricingCopyModel):
    """A "compare all features" table."""

    title: str | None = Field(default=None, max_length=120)
    # plan_ids in column order; defaults to the visible plans of the tab.
    columns: list[str] | None = None
    rows: list[PricingCompareRow] = Field(min_length=1, max_length=40)


STRIP_MAX = 4
FAQ_MAX = 12
