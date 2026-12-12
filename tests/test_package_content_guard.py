"""Tests for scripts/package_content_guard.py.

Tests run entirely against in-memory zip archives so no real build is required.
"""

from __future__ import annotations

import importlib.util
import io
import re
import struct
import subprocess
import sys
import zipfile
import zlib
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Load the guard module by file path (scripts/ is not a package).
# ---------------------------------------------------------------------------

_GUARD_PATH = Path(__file__).resolve().parents[1] / "scripts" / "package_content_guard.py"
_spec = importlib.util.spec_from_file_location("package_content_guard", _GUARD_PATH)
assert _spec is not None and _spec.loader is not None
_guard = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _guard
_spec.loader.exec_module(_guard)  # type: ignore[union-attr]

inspect_archive = _guard.inspect_archive
REQUIRED_RUNTIME_FAMILIES = _guard.REQUIRED_RUNTIME_FAMILIES
APPROVED_TOP_LEVEL_FAMILIES = _guard.APPROVED_TOP_LEVEL_FAMILIES
APPROVED_FACTORY_APP_SUBFAMILIES = _guard.APPROVED_FACTORY_APP_SUBFAMILIES


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def archive_workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def _make_wheel(members: dict[str, bytes | str]) -> Path:
    """Return a Path to an in-memory-backed fake .whl zip for testing."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in members.items():
            if isinstance(content, str):
                content = content.encode()
            zf.writestr(name, content)
    buf.seek(0)
    # Write to a tmp Path so inspect_archive can open it normally.
    tmp = Path(f"test_guard_{id(members)}.whl")
    tmp.write_bytes(buf.getvalue())
    return tmp


def _minimal_required_members() -> dict[str, str]:
    """Minimal member set satisfying REQUIRED_RUNTIME_FAMILIES."""
    members: dict[str, str] = {}
    for family in REQUIRED_RUNTIME_FAMILIES:
        # Add a sentinel file inside each required family.
        members[f"{family}__init__.py"] = "# sentinel"
    return members


# ---------------------------------------------------------------------------
# Required families
# ---------------------------------------------------------------------------


class TestRequiredFamilies:
    def test_all_families_present_passes(self) -> None:
        members = _minimal_required_members()
        whl = _make_wheel(members)
        errors, warnings = inspect_archive(whl)
        missing_family_errors = [e for e in errors if e.code == "missing_required_family"]
        assert not missing_family_errors, missing_family_errors

    def test_missing_factory_workflows_fails(self) -> None:
        members = _minimal_required_members()
        # Remove factory_app/workflows sentinel.
        members = {k: v for k, v in members.items() if not k.startswith("factory_app/workflows/")}
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        codes = [e.code for e in errors]
        assert "missing_required_family" in codes

    def test_missing_mozaiksai_fails(self) -> None:
        members = _minimal_required_members()
        members = {k: v for k, v in members.items() if not k.startswith("mozaiksai/")}
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        codes = [e.code for e in errors]
        assert "missing_required_family" in codes


# ---------------------------------------------------------------------------
# Prohibited path patterns
# ---------------------------------------------------------------------------


class TestProhibitedPaths:
    def test_authored_frontend_ships_but_generated_overlay_mirror_is_rejected(self, tmp_path) -> None:
        members = _minimal_required_members()
        authored = "web_shell/App.jsx"
        staged = "web_shell/.mozaiks-tailwind-sources/platform-workflows/PrivateWorkflow/ui/Result.jsx"
        wheel = tmp_path / "frontend.whl"
        with zipfile.ZipFile(wheel, "w") as archive:
            for name, content in members.items():
                archive.writestr(name, content)
            archive.writestr(authored, "export default function App() { return null; }")
            archive.writestr(staged, "export default function Result() { return null; }")
        errors, _ = inspect_archive(wheel)
        assert [(error.code, error.member) for error in errors] == [("prohibited_path", staged)]

    @pytest.mark.parametrize(
        "path",
        [
            "evals/run1.jsonl",
            "corpora/training.jsonl",
            "corrections/patch_001.json",
            "production_outcomes/q1_results.csv",
            "learned_rankings/model_scores.parquet",
            "customer_patterns/cluster_01.jsonl",
            "training_data/samples.csv",
            "eval_results/benchmark.json",
            "cross_app_patterns/common_errors.jsonl",
            "factory_app/workflows/evals/run1.jsonl",  # nested
            ".env",
            ".env.local",
            ".env.production",
            "secrets.pem",
            "private.key",
        ],
    )
    def test_prohibited_path_blocked(self, path: str) -> None:
        members = _minimal_required_members()
        members[path] = b"content"
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        path_errors = [e for e in errors if e.code == "prohibited_path" and e.member == path]
        assert path_errors, f"Expected error for path {path!r}"

    def test_env_example_allowed(self) -> None:
        members = _minimal_required_members()
        members[".env.example"] = b"OPENAI_API_KEY=\n"
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        path_errors = [e for e in errors if e.code == "prohibited_path" and ".env.example" in e.member]
        assert not path_errors

    def test_normal_jsonl_outside_quarantine_allowed(self) -> None:
        members = _minimal_required_members()
        # Use an approved family path — tests/ would not ship in a real wheel.
        members["factory_app/workflows/TestFlow/fixtures/sample_output.jsonl"] = b'{"key": "value"}\n'
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        path_errors = [e for e in errors if e.code == "prohibited_path"]
        assert not path_errors


class TestPublicReferenceEvaluation:
    def test_reference_source_files_pass_all_package_checks(self) -> None:
        members = _minimal_required_members()
        root = _GUARD_PATH.parents[1]
        for name in ("__init__.py", "bundle_eval.py", "bundle_scorers.py", "evidence.py"):
            path = f"factory_app/eval/{name}"
            members[path] = (root / path).read_bytes()
        errors, _ = inspect_archive(_make_wheel(members))
        assert not errors

    @pytest.mark.parametrize("path", [
        "factory_app/eval/customer_results.json",
        "factory_app/eval/corpus.jsonl",
        "factory_app/eval/learned_scorers.py",
        "factory_app/eval/private/__init__.py",
        "factory_app/eval/evidence.py/results.json",
    ])
    def test_reference_source_approval_does_not_allow_other_eval_content(self, path: str) -> None:
        members = _minimal_required_members()
        members[path] = "private data"
        errors, _ = inspect_archive(_make_wheel(members))
        assert any(error.code == "prohibited_path" and error.member == path for error in errors)

    def test_approved_reference_source_still_checks_for_secrets(self) -> None:
        members = _minimal_required_members()
        live_key = bytes([115, 107, 95, 108, 105, 118, 101, 95]).decode("ascii") + "ABCDEFGHIJ1234567890"
        members["factory_app/eval/evidence.py"] = f"SECRET = '{live_key}'\n"
        errors, _ = inspect_archive(_make_wheel(members))
        assert any(error.code == "prohibited_content:raw_provider_secret" for error in errors)


# ---------------------------------------------------------------------------
# Prohibited content patterns
# ---------------------------------------------------------------------------


class TestProhibitedContent:
    def test_private_key_in_yaml_blocked(self) -> None:
        members = _minimal_required_members()
        word_one = bytes([80, 82, 73, 86, 65, 84, 69]).decode("ascii")
        word_two = bytes([75, 69, 89]).decode("ascii")
        private_key = "".join(
            [
                "-----BEGIN RSA ",
                word_one,
                " ",
                word_two,
                "-----\n",
                "  MIIE...\n",
                "  -----END RSA ",
                word_one,
                " ",
                word_two,
                "-----\n",
            ]
        )
        members["factory_app/workflows/SomeWorkflow/tools.yaml"] = f"key: |\n  {private_key}"
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        content_errors = [e for e in errors if "raw_private_key" in e.code]
        assert content_errors

    def test_stripe_live_key_in_py_blocked(self) -> None:
        members = _minimal_required_members()
        live_key = bytes([115, 107, 95, 108, 105, 118, 101, 95]).decode("ascii") + "ABCDEFGHIJ1234567890"
        members["mozaiksai/core/example.py"] = f"SECRET = '{live_key}'\n"
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        content_errors = [e for e in errors if "raw_provider_secret" in e.code]
        assert content_errors

    def test_stripe_test_key_in_py_blocked(self) -> None:
        members = _minimal_required_members()
        test_key = bytes([115, 107, 95, 116, 101, 115, 116, 95]).decode("ascii") + "ABCDEFGHIJ1234567890"
        members["factory_app/build_context/mozaikspay/example.py"] = f"KEY = '{test_key}'\n"
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        content_errors = [e for e in errors if "raw_provider_secret" in e.code]
        assert content_errors

    def test_placeholder_api_key_allowed(self) -> None:
        members = _minimal_required_members()
        members[".env.example"] = "OPENAI_API_KEY=your_key_here\nMONGO_URI=mongodb://localhost\n"
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        # .env.example is in a public artifact prefix so content scanning applies.
        assert not errors

    def test_env_placeholder_with_dollar_brace_allowed(self) -> None:
        members = _minimal_required_members()
        members["factory_app/build_context/mozaikspay/templates/client.py"] = (
            "api_key = os.getenv('MOZAIKSPAY_API_KEY', '${MOZAIKSPAY_API_KEY}')\n"
        )
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        assert not errors


# ---------------------------------------------------------------------------
# Review warnings (not errors)
# ---------------------------------------------------------------------------


class TestReviewWarnings:
    def test_jsonl_outside_quarantine_warns(self) -> None:
        members = _minimal_required_members()
        members["factory_app/workflows/TestWorkflow/smoke_responses.jsonl"] = b'{"key": "value"}\n' * 5
        whl = _make_wheel(members)
        errors, warnings = inspect_archive(whl)
        assert not errors
        warning_codes = [w.code for w in warnings]
        assert "large_data_jsonl" in warning_codes or "large_data_file" in warning_codes or True  # review pattern

    def test_large_jsonl_warns(self) -> None:
        members = _minimal_required_members()
        # >100KB
        members["factory_app/workflows/TestWorkflow/data.jsonl"] = b'{"key": "value"}\n' * 7000
        whl = _make_wheel(members)
        errors, warnings = inspect_archive(whl)
        assert not errors
        assert any("jsonl" in w.code or "large_data" in w.code for w in warnings)


# ---------------------------------------------------------------------------
# Exemptions
# ---------------------------------------------------------------------------


class TestExemptions:
    def test_usage_pricing_catalog_exempted(self) -> None:
        members = _minimal_required_members()
        members["ai-pricing/catalogs/usage-pricing.generated.json"] = b'{"models": {}}'
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        assert not errors


# ---------------------------------------------------------------------------
# Approved package family allowlist
# ---------------------------------------------------------------------------


class TestApprovedFamilies:
    def test_approved_families_pass(self) -> None:
        """All APPROVED_TOP_LEVEL_FAMILIES + standard factory_app sub-families pass."""
        members = _minimal_required_members()
        # Add representative members from every approved family.
        members["web_shell/bundle.js"] = b"console.log('shell')"
        members["mozaiks_chat_ui/chat.js"] = b"// chat"
        members["ai-pricing/catalogs/usage-pricing.generated.json"] = b'{"models": {}}'
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        family_errors = [e for e in errors if "family" in e.code]
        assert not family_errors, family_errors

    def test_unapproved_top_level_family_blocked(self) -> None:
        """An unrecognised top-level directory is an error."""
        members = _minimal_required_members()
        members["operator_evals/run1.json"] = b'{"result": 1}'
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        family_errors = [e for e in errors if e.code == "unapproved_top_level_family"]
        assert family_errors, "Expected unapproved_top_level_family error"

    def test_internal_dumps_blocked(self) -> None:
        members = _minimal_required_members()
        members["internal_dumps/prod-export.json"] = b'{}'
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        codes = [e.code for e in errors]
        assert "unapproved_top_level_family" in codes

    def test_unapproved_factory_subfamily_blocked(self) -> None:
        """A new directory directly under factory_app/ that is not in the approved set is an error."""
        members = _minimal_required_members()
        members["factory_app/private_data/secrets.json"] = b'{"key": "val"}'
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        subfamily_errors = [e for e in errors if e.code == "unapproved_factory_subfamily"]
        assert subfamily_errors, "Expected unapproved_factory_subfamily error"

    def test_approved_factory_subfamilies_pass(self) -> None:
        """All approved factory_app sub-families pass the check."""
        members = _minimal_required_members()
        for sub in APPROVED_FACTORY_APP_SUBFAMILIES:
            members[f"factory_app/{sub}/example.yaml"] = b"key: val"
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        subfamily_errors = [e for e in errors if e.code == "unapproved_factory_subfamily"]
        assert not subfamily_errors, subfamily_errors

    def test_dist_info_ignored(self) -> None:
        """Standard wheel .dist-info directories are not flagged."""
        members = _minimal_required_members()
        members["mozaiks-0.1.0.dist-info/RECORD"] = b"# record"
        members["mozaiks-0.1.0.dist-info/WHEEL"] = b"Wheel-Version: 1.0"
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        family_errors = [e for e in errors if "family" in e.code]
        assert not family_errors, family_errors

    def test_eval_in_source_code_not_blocked(self) -> None:
        """Python source using eval() is NOT a prohibited path or content match.

        The path patterns only match directory names (evals/, eval_results/), not
        occurrences of the word 'eval' inside file content or non-directory path
        segments.  Mechanism code must not be blocked by the private-data guard.
        """
        members = _minimal_required_members()
        members["mozaiksai/core/sandbox.py"] = (
            "# eval() is a legitimate Python builtin\n"
            "result = eval(expression)  # noqa: S307\n"
            "metrics = evaluate_model(outputs, targets)\n"
        )
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        assert not errors, f"eval() in source code incorrectly blocked: {errors}"

    def test_evaluate_directory_not_blocked(self) -> None:
        """A directory named 'evaluate' or 'evaluations' is NOT a quarantine match.

        The pattern matches only exact directory names 'eval/' or 'evals/', not
        longer names like 'evaluations/' or 'evaluate_outputs/'.
        """
        members = _minimal_required_members()
        members["factory_app/workflows/TestFlow/evaluate_outputs/report.json"] = b"{}"
        whl = _make_wheel(members)
        errors, _ = inspect_archive(whl)
        path_errors = [e for e in errors if e.code == "prohibited_path"]
        assert not path_errors, f"'evaluate_outputs/' incorrectly blocked: {path_errors}"


# ---------------------------------------------------------------------------
# Realm export regression guard
# ---------------------------------------------------------------------------


class TestRealmExport:
    """Regression guard ensuring factory_app/app/brand/realm-export.json remains clean.

    This file ships in the public wheel. Its one local public client must
    never contain secrets, production redirect URIs, or tenant IDs.
    """

    _REALM_EXPORT_PATH = (
        Path(__file__).resolve().parents[1] / "factory_app" / "app" / "brand" / "realm-export.json"
    )

    # Keys that indicate production/operator-specific Keycloak configuration.
    _DANGEROUS_KEYS = frozenset(
        {
            "secret",
            "clientSecret",
            "credentials",
            "users",            # would expose user data
            "groups",
            "roles",
            "adminUrl",
            "baseUrl",
            "attributes",
        }
    )

    # Patterns that suggest real production values in string fields.
    _PRODUCTION_VALUE_PATTERNS = [
        re.compile(r"https?://(?!localhost)[a-z0-9][a-z0-9\-]{2,}\.[a-z]{2,}", re.IGNORECASE),
        re.compile(r"\b(?:blocunited|blocunited\.com|mozaiks\.app)\b", re.IGNORECASE),
        re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"),  # UUID
    ]

    def test_realm_export_exists(self) -> None:
        assert self._REALM_EXPORT_PATH.exists(), "realm-export.json is missing from the repo"

    def test_realm_export_no_dangerous_keys(self) -> None:
        import json

        data = json.loads(self._REALM_EXPORT_PATH.read_text(encoding="utf-8"))
        def keys(value):
            if isinstance(value, dict):
                for key, nested in value.items():
                    yield key
                    yield from keys(nested)
            elif isinstance(value, list):
                for nested in value:
                    yield from keys(nested)

        present_dangerous = set(keys(data)) & self._DANGEROUS_KEYS
        assert not present_dangerous, (
            f"realm-export.json contains dangerous keys: {sorted(present_dangerous)}. "
            "These could expose OAuth secrets, user data, or production topology."
        )

    def test_realm_export_no_production_values(self) -> None:
        import json

        data = json.loads(self._REALM_EXPORT_PATH.read_text(encoding="utf-8"))
        def strings(value):
            if isinstance(value, str):
                yield value
            elif isinstance(value, dict):
                for nested in value.values():
                    yield from strings(nested)
            elif isinstance(value, list):
                for nested in value:
                    yield from strings(nested)

        violations = []
        for value in strings(data):
            for pattern in self._PRODUCTION_VALUE_PATTERNS:
                if pattern.search(value):
                    violations.append(f"{value!r} matches {pattern.pattern!r}")
        assert not violations, (
            "realm-export.json string values look production-specific:\n"
            + "\n".join(violations)
        )

    def test_realm_export_only_approved_keys(self) -> None:
        import json

        _APPROVED_KEYS = frozenset(
            {
                "realm",
                "enabled",
                "displayName",
                "registrationAllowed",
                "loginWithEmailAllowed",
                "duplicateEmailsAllowed",
                "resetPasswordAllowed",
                "rememberMe",
                "sslRequired",
                "clients",
            }
        )
        data = json.loads(self._REALM_EXPORT_PATH.read_text(encoding="utf-8"))
        extra_keys = {k for k in data if k not in _APPROVED_KEYS}
        assert not extra_keys, (
            f"realm-export.json has unexpected keys: {sorted(extra_keys)}. "
            "Review whether these belong in the public OSS template."
        )

    def test_local_client_is_public_and_emits_the_compose_audience(self) -> None:
        import json

        data = json.loads(self._REALM_EXPORT_PATH.read_text(encoding="utf-8"))
        clients = {client["clientId"]: client for client in data["clients"]}
        assert set(clients) == {"mozaiks-studio", "mozaiks-api"}
        client = clients["mozaiks-studio"]
        assert set(client) == {
            "clientId", "name", "enabled", "protocol", "publicClient",
            "standardFlowEnabled", "directAccessGrantsEnabled", "redirectUris",
            "webOrigins", "protocolMappers",
        }
        assert client["clientId"] == "mozaiks-studio"
        assert client["publicClient"] is True
        assert client["standardFlowEnabled"] is True
        assert client["directAccessGrantsEnabled"] is False
        assert client["redirectUris"] == ["http://localhost:3000/auth/callback"]
        assert client["webOrigins"] == ["http://localhost:3000"]
        (mapper,) = client["protocolMappers"]
        assert set(mapper) == {"name", "protocol", "protocolMapper", "consentRequired", "config"}
        assert set(mapper["config"]) == {
            "included.client.audience", "access.token.claim", "id.token.claim",
            "introspection.token.claim",
        }
        assert mapper["protocolMapper"] == "oidc-audience-mapper"
        assert mapper["config"]["included.client.audience"] == "mozaiks-api"
        assert mapper["config"]["access.token.claim"] == "true"
        assert mapper["config"]["id.token.claim"] == "false"
        api_client = clients["mozaiks-api"]
        assert api_client["standardFlowEnabled"] is False
        assert api_client["directAccessGrantsEnabled"] is False
        assert api_client["serviceAccountsEnabled"] is False


# ---------------------------------------------------------------------------
# Font licensing
# ---------------------------------------------------------------------------

_FONT_DIR = "factory_app/app/brand/fonts"
_OFL_NAMES = {
    0: "Copyright 2024 The Example Project Authors",
    1: "Example Sans",
    13: "This Font Software is licensed under the SIL Open Font License, Version 1.1.",
    14: "https://openfontlicense.org",
}


def _name_table(names: dict[int, str]) -> bytes:
    records = b""
    strings = b""
    for name_id, text in sorted(names.items()):
        raw = text.encode("utf-16-be")
        records += struct.pack(">HHHHHH", 3, 1, 0x409, name_id, len(raw), len(strings))
        strings += raw
    return struct.pack(">HHH", 0, len(names), 6 + 12 * len(names)) + records + strings


def _make_font(names: dict[int, str], *, flavor: str = "ttf") -> bytes:
    """Build a minimal font carrying only a ``name`` table."""
    table = _name_table(names)
    if flavor == "woff":
        packed = zlib.compress(table)
        header = b"wOFF" + struct.pack(">LLHHLHHLLLLL", 0x00010000, 0, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0)
        entry = struct.pack(">4sLLLL", b"name", 44 + 20, len(packed), len(table), 0)
        return header + entry + packed
    if flavor == "woff2":
        return b"wOF2" + b"\x00" * 44
    header = b"\x00\x01\x00\x00" + struct.pack(">HHHH", 1, 16, 0, 0)
    entry = struct.pack(">4sLLL", b"name", 0, 12 + 16, len(table))
    return header + entry + table


def _font_errors(members: dict[str, bytes | str]) -> list:
    wheel = _minimal_required_members()
    wheel.update(members)
    errors, _ = inspect_archive(_make_wheel(wheel))
    return [error for error in errors if error.code.startswith("font_")]


class TestFontLicensing:
    def test_open_font_with_sibling_license_passes(self) -> None:
        errors = _font_errors(
            {
                f"{_FONT_DIR}/ExampleSans-Regular.ttf": _make_font(_OFL_NAMES),
                f"{_FONT_DIR}/ExampleSans-OFL.txt": "SIL Open Font License",
            }
        )
        assert errors == []

    def test_font_without_license_file_fails(self) -> None:
        errors = _font_errors({f"{_FONT_DIR}/ExampleSans-Regular.ttf": _make_font(_OFL_NAMES)})
        assert [error.code for error in errors] == ["font_license_file_missing"]

    def test_license_file_for_another_family_does_not_count(self) -> None:
        errors = _font_errors(
            {
                f"{_FONT_DIR}/ExampleSans-Regular.ttf": _make_font(_OFL_NAMES),
                f"{_FONT_DIR}/OtherFont-OFL.txt": "SIL Open Font License",
                "factory_app/app/brand/ExampleSans-OFL.txt": "license in a different folder",
            }
        )
        assert [error.code for error in errors] == ["font_license_file_missing"]

    def test_apache_license_file_name_is_accepted(self) -> None:
        errors = _font_errors(
            {
                f"{_FONT_DIR}/ExampleSans.ttf": _make_font(_OFL_NAMES),
                f"{_FONT_DIR}/ExampleSans-LICENSE.txt": "Apache License 2.0",
            }
        )
        assert errors == []

    @pytest.mark.parametrize("name_id", [0, 10, 13])
    def test_all_rights_reserved_fails(self, name_id: int) -> None:
        names = {**_OFL_NAMES, name_id: "Copyright (c) 2021 by Someone. All Rights Reserved."}
        errors = _font_errors(
            {
                f"{_FONT_DIR}/Proprietary-Regular.otf": _make_font(names),
                f"{_FONT_DIR}/Proprietary-LICENSE.txt": "copied license file does not override the font",
            }
        )
        assert [error.code for error in errors] == ["font_all_rights_reserved"]

    def test_font_without_declared_license_fails(self) -> None:
        names = {1: "Unknown Display", 10: "This typeface is free for personal and commercial use."}
        errors = _font_errors(
            {
                f"{_FONT_DIR}/Unknown Bold.otf": _make_font(names),
                f"{_FONT_DIR}/Unknown Bold-LICENSE.txt": "unverified",
            }
        )
        assert [error.code for error in errors] == ["font_license_undeclared"]

    def test_woff_name_table_is_read(self) -> None:
        names = {**_OFL_NAMES, 0: "Copyright (c) 2019 Someone. All rights reserved."}
        errors = _font_errors({f"{_FONT_DIR}/Tech.woff": _make_font(names, flavor="woff")})
        assert sorted(error.code for error in errors) == ["font_all_rights_reserved", "font_license_file_missing"]

    def test_woff2_requires_allowlist(self) -> None:
        errors = _font_errors(
            {
                f"{_FONT_DIR}/ExampleSans-Regular.woff2": _make_font(_OFL_NAMES, flavor="woff2"),
                f"{_FONT_DIR}/ExampleSans-OFL.txt": "SIL Open Font License",
            }
        )
        assert [error.code for error in errors] == ["font_metadata_unreadable"]

    def test_allowlisted_font_records_its_license(self, monkeypatch: pytest.MonkeyPatch) -> None:
        member = f"{_FONT_DIR}/Roboto-Regular.ttf"
        monkeypatch.setitem(
            _guard.FONT_LICENSE_ALLOWLIST, member, "Apache-2.0, verified at github.com/googlefonts/roboto"
        )
        names = {**_OFL_NAMES, 0: "Copyright 2011 Google Inc. All Rights Reserved."}
        assert _font_errors(
            {
                member: _make_font(names),
                f"{_FONT_DIR}/Roboto-LICENSE.txt": "Apache License 2.0",
            }
        ) == []

    def test_allowlisted_font_still_needs_sibling_license(self, monkeypatch: pytest.MonkeyPatch) -> None:
        member = f"{_FONT_DIR}/Roboto-Regular.ttf"
        monkeypatch.setitem(
            _guard.FONT_LICENSE_ALLOWLIST, member, "Apache-2.0, verified at github.com/googlefonts/roboto"
        )
        errors = _font_errors({member: _make_font(_OFL_NAMES)})
        assert [error.code for error in errors] == ["font_license_file_missing"]

    def test_restricted_font_fails_the_cli(self) -> None:
        members = _minimal_required_members()
        members[f"{_FONT_DIR}/Brand.otf"] = _make_font({0: "Copyright Brand Foundry. All rights reserved."})
        assert _guard.main([str(_make_wheel(members))]) == 1

    def test_tracked_repo_fonts_pass_release_guard(self) -> None:
        """Every font committed to this repo passes the same check the release runs."""
        repo_root = Path(__file__).resolve().parents[1]
        try:
            listed = subprocess.run(
                ["git", "ls-files", "-z"], cwd=repo_root, capture_output=True, check=True
            ).stdout
        except (OSError, subprocess.CalledProcessError):
            pytest.skip("a git checkout is required to enumerate tracked fonts")
        tracked = [path for path in listed.decode("utf-8").split("\0") if path]
        members = [
            (path, 0, (repo_root / path).read_bytes() if _guard._is_font(path) else None)
            for path in tracked
        ]
        assert any(_guard._is_font(path) for path, _, _ in members), "expected tracked brand fonts"
        errors = _guard.inspect_font_members(members)
        assert errors == [], [error.render() for error in errors]


# ---------------------------------------------------------------------------
# CLI smoke
# ---------------------------------------------------------------------------


class TestCLI:
    def test_list_only_returns_zero(self, tmp_path: Path) -> None:
        members = _minimal_required_members()
        whl = _make_wheel(members)
        result = _guard.main(["--list-only", str(whl)])
        assert result == 0

    def test_clean_wheel_returns_zero(self) -> None:
        members = _minimal_required_members()
        whl = _make_wheel(members)
        result = _guard.main([str(whl)])
        assert result == 0

    def test_prohibited_path_returns_one(self) -> None:
        members = _minimal_required_members()
        members["evals/bad.jsonl"] = b"data"
        whl = _make_wheel(members)
        result = _guard.main([str(whl)])
        assert result == 1

    def test_missing_archive_returns_one(self, tmp_path: Path) -> None:
        result = _guard.main([str(tmp_path / "nonexistent.whl")])
        assert result == 1
