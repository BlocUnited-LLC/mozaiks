"""Prepare the local Studio backend's validator from the exact running checkout."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from mozaiks_cli.commands.export import ExportError, _git, _runtime_checkout
from mozaiksai import source_revision
from mozaiksai.core.workflow.generator_support.app_validation_strategy import (
    APP_RUNTIME_IMAGE_ENV,
    configured_app_runtime_image_id,
)


def _build_image(commit: str) -> str:
    from mozaiksai.core.adapters.local_docker_cli import _docker_cli_env, _docker_prefix

    with tempfile.TemporaryDirectory(prefix="mozaiks-validator-") as tmp:
        archive = Path(tmp) / "source.tar"
        image_id = Path(tmp) / "image.id"
        # Pass bytes directly on all platforms. Never send a workspace or .env to Docker.
        _git(_runtime_checkout(), "archive", "--format=tar", f"--output={archive}", commit)
        with archive.open("rb") as source:
            subprocess.run(
                [
                    *_docker_prefix(tmp), "build", "--file", "infra/docker/Dockerfile.preview",
                    "--iidfile", str(image_id), "--tag", "mozaiks-sandbox:local",
                    "--build-arg", f"MOZAIKS_SOURCE_REVISION={commit}", "-",
                ],
                stdin=source, check=True, timeout=1800, env=_docker_cli_env(),
            )
        return image_id.read_text(encoding="ascii").strip()


def prepare_validator(env: dict[str, str]) -> str:
    """Respect explicit pins even when invalid. Only build when no pin was supplied."""
    try:
        revision = source_revision.current_runtime_revision()
        image = env.get(APP_RUNTIME_IMAGE_ENV, "").strip()
        if not image:
            if revision.evidence != "git_checkout":
                raise RuntimeError("--build-validator requires a clean Mozaiks source checkout or a pinned image ID.")
            image = _build_image(revision.commit)
        pin = configured_app_runtime_image_id({APP_RUNTIME_IMAGE_ENV: image})
        if not pin:
            raise RuntimeError(f"Expected an immutable sha256 image ID. Check {APP_RUNTIME_IMAGE_ENV}.")
        source_revision.require_validator_runtime(source_revision.current_runtime_revision().commit, pin)
        return pin
    except source_revision.RuntimeRevisionRefused as exc:
        raise RuntimeError(f"Cannot prepare the app test image. {exc.message}") from exc
    except (ExportError, OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise RuntimeError(
            "Cannot build the app test image. Check Git, local Docker and the clean Mozaiks checkout. "
            "Omit --build-validator to reopen Studio for recovery."
        ) from exc
