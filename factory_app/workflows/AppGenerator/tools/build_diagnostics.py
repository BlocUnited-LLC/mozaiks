"""Attribute otherwise unparsed compiler failures to a staged app source file."""

import posixpath
import re

from mozaiksai.core.runtime.app.paths import app_bundle_workspace_path


def _python_location(output: str) -> tuple[str, str] | None:
    paths = re.findall(r"^\*\*\* Error compiling '([^'\n]+\.py)'\.\.\.$", output, re.M)
    if len(paths) != 1:
        return None
    locations = re.findall(r'^  File "([^"\n]+)", line ([1-9]\d{0,6})$', output, re.M)
    if locations:
        if len(locations) == 1 and locations[0][0] == paths[0] and re.search(
            r"^(?:Syntax|Indentation|Tab)Error:", output, re.M
        ):
            return locations[0][0], locations[0][1]
        return None
    # compileall shortens some indentation errors to a single 'Sorry:' line.
    match = re.search(
        r"^Sorry: (?:Indentation|Tab)Error: [^\n]* \(([^()\n]+), line ([1-9]\d{0,6})\)$", output, re.M,
    )
    if match and match[1] == posixpath.basename(paths[0]):
        return paths[0], match[2]
    return None


def _vite_location(output: str) -> tuple[str, str] | None:
    # Vite 8 uses Rolldown's source frame. Its body can contain arbitrary
    # application text, so only consume the location next to the error header.
    if output.count("╭─[") != 1:
        return None
    match = re.search(
        r"^\[(?:builtin:vite-transform|PARSE_ERROR)\][^\n]*\n"
        r"[ \t]*╭─\[ *([^\s]+\.[cm]?[jt]sx?):([1-9]\d{0,6}):\d+ *\]$",
        output, re.M,
    )
    return (match[1], match[2]) if match else None


def build_failure_diagnostics(validation: dict, files: dict) -> list[dict[str, str]]:
    """Use only the failed canonical command's own output, never a previous step."""
    from mozaiksai.core.sandbox.preview_sessions import (
        sandbox_resource_environment,
        sandbox_workspace_root,
    )

    from .app_validation import _canonical_build_steps, _strip_ansi

    strategy = validation.get("validation_strategy")
    errors = validation.get("errors")
    output = validation.get("build_output")
    if (
        strategy not in ("docker", "e2b")
        or validation.get("sandbox_provider") != strategy
        or validation.get("sandbox_terminated") is not True
        or validation.get("validation_status") != "failed"
        or validation.get("success") is not False
        or validation.get("infrastructure_failure")
        or validation.get("parsed_errors")
        or validation.get("build_output_truncated")
        or not isinstance(output, str)
        or not isinstance(errors, list) or len(errors) != 1 or not isinstance(errors[0], str)
        or "app.json" not in files
    ):
        return []

    try:
        root = sandbox_workspace_root(strategy)
    except ValueError:
        return []
    shell = sandbox_resource_environment()["MOZAIKS_WEB_SHELL_PATH"]
    steps = _canonical_build_steps(root, shell)
    sections = re.split(r"^=== ([^\n]+) ===\n", output, flags=re.M)
    commands = sections[1::2]
    if sections[0] != "\n" or not commands or commands != [cmd for cmd, _ in steps[:len(commands)]]:
        return []
    # SandboxPort reports stderr when present, otherwise stdout. Require the
    # exact trailing stream recorded by _append_command_output in either case.
    command, _, detail = errors[0].partition(" failed: ")
    if command != commands[-1] or not detail or not ("\n" + sections[-1]).endswith("\n" + detail):
        return []
    detail = _strip_ansi(detail).replace("\r\n", "\n")
    if "Traceback (most recent call last)" in sections[-1]:
        return []
    cwd = steps[len(commands) - 1][1]
    compileall = len(commands) == 1
    location = _python_location(detail) if compileall else _vite_location(detail)
    if not location:
        return []
    filename, line = location
    absolute = posixpath.normpath(posixpath.join(cwd, filename))
    relative = posixpath.relpath(absolute, cwd)
    if filename not in (absolute, relative, "./" + relative):
        return []
    path = absolute.removeprefix(f"{root}/app/")
    if (
        path == absolute or path not in files or f"app/{path}" in files
        or not re.fullmatch(r"[A-Za-z0-9_./@-]+", path)
        or app_bundle_workspace_path(path) != f"app/{path}"
    ):
        return []
    category = "Python syntax error" if compileall else "Vite transform error"
    return [{"path": path, "error": f"{path}: {category} at line {line}"}]
