"""AppGenerator's context declarations are parsed once per distinct file text.

One pack assembly checks its selected packs' workspace registration dozens of
times, and each check re-read and re-parsed AppGenerator's
context_variables.yaml: 59 parses and 23 of 47 seconds in a profiled
test_ui_registry_revision_semantics test. That file took 59 minutes of CI.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from factory_app.workflows.AppGenerator.tools import (
    resolve_managed_capability_templates as resolver,
)

ROOT = Path(__file__).resolve().parents[1]
DECLARATIONS = ROOT / "factory_app" / "workflows" / "AppGenerator" / "context_variables.yaml"


@pytest.fixture
def factory_root(tmp_path, monkeypatch):
    workflow = tmp_path / "workflows" / "AppGenerator"
    workflow.mkdir(parents=True)
    (workflow / "context_variables.yaml").write_text(DECLARATIONS.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(resolver, "resolve_factory_app_root", lambda: tmp_path)
    resolver._parsed_declarations.cache_clear()
    parses: list[str] = []
    real_load = resolver.yaml.safe_load
    monkeypatch.setattr(resolver.yaml, "safe_load", lambda text: parses.append(text) or real_load(text))
    yield workflow / "context_variables.yaml", parses
    resolver._parsed_declarations.cache_clear()


def test_unchanged_declarations_are_parsed_once(factory_root):
    _, parses = factory_root

    policies = [resolver._assembling_workflow_policy() for _ in range(5)]

    assert len(parses) == 1
    # The policy itself is still built on every call, from a private copy.
    assert len({id(policy) for policy in policies}) == 5
    assert all(policy == policies[0] for policy in policies)
    assert "capability_packs" in policies[0].build_context_keys


def test_a_policy_build_cannot_change_the_shared_parse(factory_root, monkeypatch):
    from mozaiksai.core.workflow.context import authority

    real_build = authority.build_context_authority_policy

    def build_then_mutate(**kwargs):
        policy = real_build(**kwargs)
        kwargs["definitions"].clear()
        return policy

    monkeypatch.setattr(authority, "build_context_authority_policy", build_then_mutate)
    resolver._assembling_workflow_policy()

    assert "capability_packs" in resolver._assembling_workflow_policy().build_context_keys


def test_the_policy_builder_runs_on_every_call_after_a_cached_parse(factory_root, monkeypatch):
    # A builder that refuses must refuse even when the text was parsed before
    # (test_pack_verification_regressions patches it this way).
    assert resolver._assembling_workflow_policy() is not None

    def refuse(**kwargs):
        raise ValueError("invalid declaration")

    monkeypatch.setattr("mozaiksai.core.workflow.context.authority.build_context_authority_policy", refuse)
    assert resolver._assembling_workflow_policy() is None


def test_an_edited_file_is_parsed_again(factory_root):
    path, parses = factory_root
    first = resolver._assembling_workflow_policy()

    path.write_text(path.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    second = resolver._assembling_workflow_policy()

    assert len(parses) == 2
    assert second is not first
    assert second.build_context_keys == first.build_context_keys


def test_an_alias_graph_too_deep_to_copy_still_gives_its_policy(factory_root):
    # Codex review of #1224: PyYAML parses this, but deep-copying it exceeds the
    # recursion limit; before the cache it gave a policy, so it still must.
    path, _ = factory_root
    path.write_text(
        "root: null\ndefinitions: {}\na0: &a0 []\n"
        + "".join(f"a{i}: &a{i} [*a{i - 1}]\n" for i in range(1, 600))
        + "root: *a599\n",
        encoding="utf-8",
    )

    policy = resolver._assembling_workflow_policy()

    assert policy is not None
    assert "app_id" in policy.variables


def test_unreadable_or_invalid_declarations_still_give_no_policy(factory_root):
    path, _ = factory_root

    path.write_text("definitions: [not, a, mapping", encoding="utf-8")
    assert resolver._assembling_workflow_policy() is None
    path.unlink()
    assert resolver._assembling_workflow_policy() is None
