from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import mozaiksai.core.app_context.indexer as indexer_module
from mozaiksai.core.app_context import (
    APP_CONTEXT_GRAPH_ARTIFACT_KIND,
    APP_CONTEXT_INDEX_SCHEMA_VERSION,
    APP_INTELLIGENCE_ARTIFACT_KIND,
    SOURCE_CONTEXT_ARTIFACT_KIND,
    context_graph,
    index_file_map,
    persist_app_context_index,
    persist_app_context_payload_artifact,
)
from mozaiksai.core.artifacts.content_store import LocalArtifactContentStore
from mozaiksai.core.artifacts.models import (
    ArtifactLifecycleStatus,
    ArtifactValidationStatus,
    BuildRecord,
)


class _MemoryArtifactStore:
    def __init__(self) -> None:
        self.created: list[BuildRecord] = []

    async def create_build_record(self, **kwargs: Any) -> BuildRecord:
        artifact_id = f"av_{len(self.created) + 1}"
        artifact = BuildRecord(
            _id=artifact_id,
            app_id=kwargs["app_id"],
            build_family=kwargs["build_family"],
            build_key=kwargs["build_key"],
            version_number=len(self.created) + 1,
            lineage_root_id=artifact_id,
            source_workflow=kwargs.get("source_workflow"),
            source_chat_id=kwargs.get("source_chat_id"),
            lifecycle_status=kwargs.get("lifecycle_status", ArtifactLifecycleStatus.DRAFT),
            validation_status=kwargs.get("validation_status", ArtifactValidationStatus.PENDING),
            files_manifest=list(kwargs.get("files_manifest") or []),
            commit_metadata=kwargs.get("commit_metadata") or {},
        )
        self.created.append(artifact)
        return artifact


class _MemoryContentStore:
    backend_name = "memory"

    def __init__(self) -> None:
        self.payloads: dict[str, bytes] = {}

    async def put_bundle(self, data: bytes, *, app_id: str, artifact_version_id: str) -> str:
        ref = f"memory://{app_id}/{artifact_version_id}"
        self.payloads[ref] = data
        return ref


def test_index_file_map_builds_canonical_source_corpus_graph_and_health() -> None:
    indexed = index_file_map(
        app_id="app_1",
        artifact_version_id="av_app_1",
        artifact_kind="app_bundle",
        artifact_key="app_bundle",
        source="artifact_workspace",
        file_map={
            "app/ui/pages/Dashboard.jsx": (
                "import { loadDashboard } from '../services/api';\n"
                "export default function Dashboard() { return loadDashboard(); }\n"
            ),
            "app/ui/services/api.js": "export function loadDashboard() { return fetch('/api/dashboard'); }\n",
            "app/config/settings.js": 'export const API_TOKEN = "secret-token";\n',
        },
    )

    assert indexed.source_corpus.schema_version == "mozaiks.source_context.bundle.v1"
    assert indexed.scan_health["app_context_index_schema_version"] == APP_CONTEXT_INDEX_SCHEMA_VERSION
    assert indexed.health_report["status"] in {"healthy", "warning"}
    assert indexed.app_context_graph.app_id == "app_1"
    assert indexed.app_intelligence_snapshot.app_id == "app_1"
    assert indexed.app_intelligence_snapshot.source_context_bundle_id == indexed.source_corpus.bundle_id
    assert indexed.app_intelligence_snapshot.coverage["file_count"] == len(indexed.source_corpus.files)
    assert indexed.app_intelligence_snapshot.agent_context_policy["policy"] == "retrieve_not_dump"
    assert indexed.source_corpus.file_contents["app/config/settings.js"].count("[REDACTED]") == 1
    assert any(file.role == "page" for file in indexed.source_corpus.files)
    assert any(node.metadata.get("path") == "app/ui/pages/Dashboard.jsx" for node in indexed.app_context_graph.nodes)


def test_index_shares_only_redacted_parses_within_one_scan() -> None:
    path = "src/config.py"
    original = "API_TOKEN = 'private-value'\ndef read(): pass\n"
    edited = original.replace("read()", "list_all()")
    files = {path: original, "src/other.py": original}
    with patch.object(context_graph, "extract_source_syntax", wraps=context_graph.extract_source_syntax) as parse:
        for revision in (files, {path: edited}, {"src/moved.py": edited}, files):
            parse.reset_mock()
            indexed = index_file_map(app_id="app", artifact_version_id="v1", file_map=revision)
            assert parse.call_count == len(revision)
            assert all("private-value" not in call.args[1] for call in parse.call_args_list)
            assert set(indexed.safe_file_map) == set(revision)
            expected = context_graph.build_context_graph_from_file_map(
                app_id="app", artifact_version_id="v1", artifact_kind="app_bundle",
                file_map=indexed.safe_file_map, source_ref=indexed.source_ref, indexed_at=indexed.indexed_at,
            )
            assert indexed.app_context_graph == expected


def test_corpus_symbol_mutation_does_not_change_the_indexed_graph() -> None:
    indexed = index_file_map(
        app_id="app", artifact_version_id="v1",
        file_map={"src/app.py": "@require_login\ndef display(): return 0\n"},
    )
    decorators = indexed.source_corpus.symbols[0].metadata["decorators"]
    assert decorators == ["require_login"]
    decorators.clear()
    assert any(node.metadata.get("decorators") == ["require_login"] for node in indexed.app_context_graph.nodes)


def test_corpus_fallback_does_not_mask_graph_parser_failure() -> None:
    with patch.object(context_graph, "extract_source_syntax", side_effect=ValueError("parse error")):
        with pytest.raises(ValueError, match="parse error"):
            index_file_map(app_id="app", artifact_version_id="v1", file_map={"src/app.py": "pass"})


def test_index_file_map_reports_incomplete_source_parsing() -> None:
    indexed = index_file_map(
        app_id="app_1",
        artifact_version_id="av_app_1",
        file_map={"src/Broken.tsx": "export function Broken() { return <main>"},
    )

    assert indexed.scan_health["parse_coverage"] == {"partial": 1}
    assert indexed.health_report["coverage"]["parse_coverage"] == {"partial": 1}
    assert "context_graph_source_parse_incomplete" in indexed.health_report["warnings"]


@pytest.mark.asyncio
async def test_persist_app_context_index_creates_source_and_graph_artifacts() -> None:
    indexed = index_file_map(
        app_id="app_1",
        artifact_version_id="av_app_1",
        file_map={"src/App.jsx": "export default function App() { return <main />; }\n"},
    )
    store = _MemoryArtifactStore()

    persisted = await persist_app_context_index(
        index=indexed,
        artifact_store=store,
        source_workflow="test_workflow",
    )

    assert persisted.source_context_artifact.build_family == SOURCE_CONTEXT_ARTIFACT_KIND
    assert persisted.graph_artifact.build_family == APP_CONTEXT_GRAPH_ARTIFACT_KIND
    assert persisted.intelligence_artifact.build_family == APP_INTELLIGENCE_ARTIFACT_KIND
    assert [artifact.build_family for artifact in store.created] == [
        "source_context_bundle",
        "app_context_graph",
        "app_intelligence_snapshot",
    ]
    metadata = store.created[0].commit_metadata.metadata
    assert metadata["summary_payload"]["bundle_id"] == indexed.source_corpus.bundle_id
    assert metadata["index_schema_version"] == APP_CONTEXT_INDEX_SCHEMA_VERSION


@pytest.mark.asyncio
async def test_large_source_context_payload_is_externalized(monkeypatch: pytest.MonkeyPatch) -> None:
    indexed = index_file_map(
        app_id="app_large",
        artifact_version_id="av_large",
        file_map={
            f"src/module_{index}.py": f"value = {('x' * 50_000)!r}\n"
            for index in range(100)
        },
    )
    store = _MemoryArtifactStore()
    content = _MemoryContentStore()
    monkeypatch.setattr(indexer_module, "get_artifact_content_store", lambda: content)

    persisted = await persist_app_context_index(index=indexed, artifact_store=store)

    metadata = persisted.source_context_artifact.commit_metadata.metadata
    summary = metadata["summary_payload"]
    assert summary["content_ref"].startswith("memory://app_large/")
    assert summary["content_size_bytes"] > 4_000_000
    assert metadata["externalized"] is True
    assert len(content.payloads) == 1


@pytest.mark.asyncio
async def test_large_app_context_refresh_preserves_historical_content(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store = _MemoryArtifactStore()
    content = LocalArtifactContentStore(tmp_path)
    monkeypatch.setattr(indexer_module, "get_artifact_content_store", lambda: content)
    family = "source_context_bundle"
    key = "source_context_bundle"
    legacy_ref = await content.put_bundle(
        b"existing historical content",
        app_id="app_large",
        artifact_version_id=f"{family}-{key}",
    )

    async def save(payload: dict[str, str]) -> BuildRecord:
        return await persist_app_context_payload_artifact(
            store=store,
            app_id="app_large",
            build_family=family,
            build_key=key,
            payload=payload,
            path="app_context/source_context/source_context_bundle.json",
            source_workflow="ExistingAppDiscovery",
            source_chat_id=None,
        )

    first_payload = {"source": "a" * 4_000_000}
    second_payload = {"source": "b" * 4_000_000}
    first = await save(first_payload)
    second = await save(second_payload)
    repeated = await save(second_payload)

    first_summary = first.commit_metadata.metadata["summary_payload"]
    second_summary = second.commit_metadata.metadata["summary_payload"]
    repeated_summary = repeated.commit_metadata.metadata["summary_payload"]
    assert first_summary["content_ref"] != second_summary["content_ref"]
    assert repeated_summary["content_ref"] == second_summary["content_ref"]
    for artifact, payload in ((first, first_payload), (second, second_payload)):
        summary = artifact.commit_metadata.metadata["summary_payload"]
        raw = await content.get_bundle(summary["content_ref"])
        assert json.loads(raw) == payload
        assert hashlib.sha256(raw).hexdigest() == summary["content_sha256"]
        assert summary["content_sha256"] == artifact.files_manifest[0].sha256
    assert await content.get_bundle(legacy_ref) == b"existing historical content"
