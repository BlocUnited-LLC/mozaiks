"""Test-only handoff for a verified Reading List parent and a saved layout draft."""

import json
import os
from pathlib import Path

from factory_app.workflows._shared.artifact_bundle import read_artifact_bundle
from mozaiksai.control_plane.contracts import CodingWorkerPlan, CodingWorkerRequest
from mozaiksai.control_plane.implementations.coding_worker import ScopedRefinementCodingWorker
from mozaiksai.core.artifacts.models import resolve_canonical_bundle_entry
from mozaiksai.core.validation.compilation_inputs import record_build_binding

PAGE = "ui/pages/books.yaml"


def require(condition):
    if not condition:
        raise ValueError("Reading List fixture identity or evidence did not match")


def revised_book_page(text):
    markers = ("- id: books-heading\n", "- id: books-list\n", "- id: add-book\n")
    require(all(text.count(marker) == 1 for marker in markers))
    start, middle, end = (text.index(marker) for marker in markers)
    require(start < middle < end)
    return text[:start] + text[middle:end] + text[start:middle] + text[end:]


def archive_digest(record):
    return resolve_canonical_bundle_entry(record).sha256


def verify_pair(parent, child, *, target, owner, registry):
    for record in (parent, child):
        binding = record_build_binding(record)
        require(record.app_id == target and record.build_family == record.build_key == "app_bundle"
                and record.commit_metadata.author_user_id == owner
                and binding.target_app_id == target and binding.build_registry_id == registry)
    require(parent.id != child.id and child.parent_build_record_id == parent.id
            and child.lineage_root_id == parent.lineage_root_id
            and child.canonical_inputs_version == parent.canonical_inputs_version
            and archive_digest(parent) != archive_digest(child))


async def save_pair(*, store, parent_id, owner, host, child_binding, output_root):
    """Save through the existing deterministic writer. No refinement or model dispatch."""
    target = child_binding.target_app_id
    registry = child_binding.build_registry_id
    parent = await store.get_build_record(app_id=target, build_record_id=parent_id)
    require(parent is not None and parent.id == parent_id and parent.app_id == target
            and parent.build_family == parent.build_key == "app_bundle"
            and parent.commit_metadata.author_user_id == owner
            and record_build_binding(parent).build_registry_id == registry
            and child_binding.phase == "refinement"
            and parent.validation_status == parent.app_validation_status == "passed"
            and parent.commit_metadata.metadata.get("app_bundle_acceptance", {}).get("passed") is True)
    original, diagnostics = await read_artifact_bundle(parent, include_binary=True)
    require(not diagnostics and isinstance(original.get(PAGE), str))
    updated = revised_book_page(original[PAGE])
    files = {path: value for path, value in original.items() if isinstance(value, str)}
    preserved = {path: value for path, value in original.items() if isinstance(value, bytes)}
    files[PAGE] = updated
    metadata = parent.commit_metadata.metadata
    root = Path(output_root).resolve(strict=True)
    worker = ScopedRefinementCodingWorker(artifact_store=store, output_root=root)
    summary = "Move the Reading List heading below the list"
    saved = await worker._persist_refinement_artifact(
        request=CodingWorkerRequest(app_id=host, target_app_id=target, user_id=owner,
                                    run_build_binding=child_binding, build_family="app_bundle",
                                    build_record_id=parent_id, change_class="patch"),
        resolved_artifact_kind="app_bundle", applied_files={PAGE: updated}, merged_files=files,
        preserved_assets=preserved,
        plan=CodingWorkerPlan(summary=summary, owned_paths=[PAGE], updated_files=[],
                              validation_strategy="docker", validation_commands=[],
                              start_preview=False, needs_human_review=True, rationale=summary),
        validation_result={
            "validation_status": "pending",
            "app_validation_result": {"validation_status": "pending", "validation_strategy": "docker"},
            "app_bundle_acceptance_result": {"status": "pending", "passed": False},
        },
        capability_packs=metadata.get("capability_packs", []),
    )
    child_id = saved["build_record_id"]
    child = await store.get_build_record(app_id=target, build_record_id=child_id)
    require(child is not None and child.id == child_id)
    verify_pair(parent, child, target=target, owner=owner, registry=registry)
    after, diagnostics = await read_artifact_bundle(child, include_binary=True)
    require(not diagnostics and after == {**original, PAGE: updated})
    require(await read_artifact_bundle(parent, include_binary=True) == (original, []))
    require(child.lifecycle_status == "draft" and child.validation_status == "pending")
    return {
        "target": target, "host": host, "owner": owner, "registry": registry,
        "parent": {"id": parent.id, "sha256": archive_digest(parent)},
        "child": {"id": child.id, "sha256": archive_digest(child)},
    }


def write_pair(path, pair):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags, 0o600), "w") as stream:
        json.dump(pair, stream)
