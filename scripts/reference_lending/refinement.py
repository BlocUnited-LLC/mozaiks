"""Read-only #1198 witness. Never submit, approve, or retry a Studio change.

Capture each pinned /review artifact_version *while current* and the corresponding
authenticated /download bytes. Supply the independently observed registry bindings
and the approved loan from the existing signed-in member journey. A new preview
with a different database must fail the reload check rather than reseed the loan.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from factory_app.workflows._shared.artifact_bundle import APP_BUNDLE_MAX_TOTAL_BYTES, _unpack_bundle
from mozaiksai.control_plane.contracts import acceptance_evidence_names, safe_artifact_relpath
from mozaiksai.core.artifacts.models import BuildRecord, resolve_canonical_bundle_entry
from mozaiksai.core.runtime.app.layout_registry import (
    ArtifactKind,
    PathScope,
    validate_registered_path,
)
from mozaiksai.core.runtime.app.provenance import read_bundle_runtime
from mozaiksai.core.session.build_binding import RunBuildBinding

NEW_HEADING = "Neighbourhood tool library"
COPY_REQUEST = f'Change only the visible heading on the selected page to "{NEW_HEADING}". Leave everything else unchanged.'


@dataclass(frozen=True)
class Selection:
    binding: RunBuildBinding
    artifact_version_id: str
    record: BuildRecord
    download: bytes

    def verified_files(self, owner: str, runtime: str, image_id: str) -> dict[str, str | bytes]:
        record = self.record
        meta = record.commit_metadata.metadata
        evidence = meta.get("acceptance")
        checks = meta.get("app_bundle_acceptance")
        if (
            not owner.strip() or not re.fullmatch(r"av_[0-9a-f]{24}", self.artifact_version_id)
            or record.id != self.artifact_version_id
            or record.app_id != self.binding.target_app_id or record.commit_metadata.author_user_id != owner
            or RunBuildBinding.model_validate({k: meta.get(k) for k in RunBuildBinding.model_fields}) != self.binding
            or record.lifecycle_status != "current" or record.validation_status != "passed"
            or record.app_validation_status != "passed" or not isinstance(checks, dict) or checks.get("passed") is not True
            or not acceptance_evidence_names(record, evidence) or evidence.get("accepted_by") != owner
            or evidence.get("transition") != "studio_accept"
            or not isinstance(evidence.get("accepted_at"), str)
            or datetime.fromisoformat(evidence["accepted_at"]).utcoffset() is None
        ):
            raise ValueError("Missing matching owner-approved current app build")
        entry = resolve_canonical_bundle_entry(record)
        if len(self.download) > APP_BUNDLE_MAX_TOTAL_BYTES or hashlib.sha256(self.download).hexdigest() != entry.sha256:
            raise ValueError("Studio download does not match the selected archive")
        files, diagnostics = _unpack_bundle(self.download, roots={meta["bundle_name"]: ""}, include_binary=True)
        manifest = json.loads(files.get("app.json", "null"))
        if diagnostics or not isinstance(manifest, dict) or manifest.get("appId") != record.app_id:
            raise ValueError("Incomplete or mismatched application archive")
        pin = meta.get("runtime_revision") or {}
        installed = read_bundle_runtime(files)
        if (not isinstance(pin, dict) or pin.get("status") != "pinned" or pin.get("revision") != runtime
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) or pin.get("validator_image_id") != image_id
                or installed.source != "pinned" or installed.revision != runtime):
            raise ValueError("Missing or inconsistent Studio runtime pin")
        return files


def _initial_page(
    before: Selection, owner: str, runtime: str, image_id: str, path: str, old_heading: str,
) -> dict[str, str | bytes]:
    parent = before.record
    if (before.binding.phase != "genesis" or parent.parent_build_record_id is not None
            or parent.lineage_root_id != parent.id or parent.build_family != "app_bundle"
            or parent.build_key != "app_bundle" or safe_artifact_relpath(path) != path
            or validate_registered_path(path, None, PathScope.APP_BUNDLE_ROOT).family.kind
            not in {ArtifactKind.APP_UI_CUSTOM_ROUTE, ArtifactKind.APP_UI_PAGE_SCHEMA}):
        raise ValueError("Expected the selected page of the initial app bundle")
    files = before.verified_files(owner, runtime, image_id)
    source = files.get(path)
    if (not isinstance(source, str) or not old_heading.strip() or source.count(old_heading) != 1
            or NEW_HEADING in source):
        raise ValueError("Expected a unique original page heading")
    return files


def verify_workbench_request(
    before: Selection, *, owner: str, runtime: str, image_id: str, path: str, old_heading: str,
    studio_origin: str, studio_app_id: str, method: str, url: str, body: dict, verified_default: str | None = None,
) -> None:
    """Compare an intercepted Workbench POST with independently inspected evidence.

    Only supply verified_default from Studio policy. A matching payload does not
    authorize a send or replace the supervisor's model, budget and one-shot gates.
    """
    if (method != "POST" or not studio_origin or url != studio_origin.rstrip("/") + "/api/workflows/trigger"
            or not studio_app_id.strip() or studio_app_id == before.binding.target_app_id):
        raise ValueError("Expected the pinned Studio workflow trigger")
    original = _initial_page(before, owner, runtime, image_id, path, old_heading)
    request = {
        "artifact_kind": "app_bundle", "artifact_key": "app_bundle",
        "artifact_version_id": before.artifact_version_id,
        "source_surface": "app_workbench", "raw_user_request": COPY_REQUEST,
    }
    expected = {
        "trigger_source": "refinement", "context_variables": {}, "app_id": studio_app_id, "user_id": owner,
        "build_registry_id": before.binding.build_registry_id,
        "trigger_payload": {"refinement_request": request, "coding_request": {"files": {path: original[path]}}},
    }
    # Workbench omits the model on the default path, and nests it when picked.
    if verified_default == "openai" and body == expected:
        return
    request["refinement_model"] = "openai"
    if body != expected:
        raise ValueError("Workbench request differs from the verified single-page edit")


def verify_copy_edit(
    before: Selection, after: Selection, *, owner: str, runtime: str, image_id: str, path: str, old_heading: str,
) -> None:
    """Permit one exact visible label replacement in an explicitly selected page."""
    start, end = before.binding, after.binding
    parent, child = before.record, after.record
    if (
        end.phase != "refinement" or start.build_id == end.build_id
        or start.build_registry_id != end.build_registry_id or start.target_app_id != end.target_app_id
        or child.parent_build_record_id != parent.id or child.lineage_root_id != parent.lineage_root_id
        or child.id == parent.id or child.version_number <= parent.version_number
        or child.canonical_inputs_version != parent.canonical_inputs_version
    ):
        raise ValueError("Refinement is not the direct successor of the pinned initial build")
    if child.commit_metadata.metadata.get("applied_paths") != [path]:
        raise ValueError("Refinement exceeded the selected page scope")
    original = _initial_page(before, owner, runtime, image_id, path, old_heading)
    candidate = after.verified_files(owner, runtime, image_id)
    if candidate != original | {path: original[path].replace(old_heading, NEW_HEADING)}:
        raise ValueError("Expected only the unique page heading to change")


async def verify_member_reload(
    page, *, base: str, member_id: str, approved: dict, approved_sha256: str, screenshot: Path,
) -> None:
    """For the fixture, require the same member loan on the signed-in revised preview."""
    from scripts.reference_lending.browser import check_reload, row_sha256

    if (not member_id or approved.get("requester_user_id") != member_id
            or approved.get("status") != "approved" or row_sha256(approved) != approved_sha256):
        raise ValueError("The original approved request is required")
    await check_reload(page, base, "member", member_id, approved, screenshot)
    await page.get_by_role("heading", name=NEW_HEADING, exact=True).wait_for(state="visible", timeout=10_000)
