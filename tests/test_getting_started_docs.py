from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(relative_path: str) -> str:
    return (ROOT / relative_path).read_text(encoding="utf-8")


def test_getting_started_uses_user_facing_headings() -> None:
    doc = _read("docs/getting-started.md")

    assert "## Prerequisites" in doc
    assert "## 1. Install" in doc
    assert "## 2. Start MongoDB" in doc
    assert "## 3. Set environment variables" in doc
    assert "## 4. Create your workspace and open Studio" in doc
    assert "## 5. Build your first app" in doc

    assert "## Reopen Studio" not in doc
    assert "## Two-Step Mental Model" not in doc


def test_getting_started_explains_how_to_start_again() -> None:
    doc = _read("docs/getting-started.md")
    normalized = " ".join(doc.split())

    old_install = "python -m pip install 'mozaiks==0.2.0'"
    assert doc.index("git clone https://github.com/BlocUnited-LLC/mozaiks.git") < doc.index(old_install)
    assert "in a separate environment only if you" in doc
    assert "python -m pip install mozaiks" not in doc
    model_setup = _read("docs/model-configuration.md").split("## Local OSS setup", 1)[1].split("\n## ", 1)[0]
    assert "(getting-started.md#1-install)" in model_setup
    assert "pip install mozaiks" not in model_setup
    assert "python -m mozaiks quickstart --dir .\\my-workspace" in doc
    assert "python -m mozaiks studio --dir .\\my-workspace --open" in doc
    assert "You can open Studio without a key but builds will not run." in doc
    assert "`mozaiks` is not recognized" in doc
    assert "Local Setup" in normalized
    assert "local-setup.md" in normalized
    assert "repo checkout" in normalized
    assert "http://localhost:3000" in doc
    assert "python -m venv .venv" not in doc
    assert "not published on PyPI" not in doc
    assert "pipx" not in doc
    assert ".\\scripts\\run-studio.ps1" not in doc
    assert "Then open a new PowerShell before running `mozaiks`" not in doc


def test_getting_started_builds_the_app_test_image_before_quickstart() -> None:
    # quickstart never builds the image app builds are checked in; without it
    # every build ends unverified, so the page must build and name it first.
    doc = _read("docs/getting-started.md")

    assert "### Build the app test image" in doc
    assert "infra/docker/Dockerfile.preview" in doc
    assert "--build-arg MOZAIKS_SOURCE_REVISION=" in doc
    assert "python -m mozaiksai.source_revision --clean-head --root ." in doc
    assert "MOZAIKS_APP_RUNTIME_IMAGE_ID" in doc
    assert doc.index("### Build the app test image") < doc.index("python -m mozaiks quickstart")
    # npm ci keeps the tracked lockfile unchanged, which app downloads require.
    assert "npm --prefix web_shell ci" in doc
    assert doc.index("npm --prefix web_shell ci") < doc.index("python -m mozaiks quickstart")
    # Studio labels the step after acceptance "Activate"; /promote is only the API path.
    assert "promote it" not in doc


def test_local_model_advice_does_not_need_signed_in_admin_settings() -> None:
    # With AUTH_ENABLED=false the AI model settings answer 403, so local setup
    # advice must restrict models through provider keys instead.
    for path in ("docs/local-setup.md", "docs/model-configuration.md"):
        assert "allow only Gemini in" not in " ".join(_read(path).split()), path


def test_getting_started_clarifies_workspace_terms() -> None:
    doc = _read("docs/getting-started.md")
    normalized = " ".join(doc.split())

    assert "This scaffolds the workspace" in doc
    assert "python -m venv .venv" not in normalized
    assert "MongoDB connection error" in doc

