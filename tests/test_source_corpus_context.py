from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from factory_app.workflows.AppGenerator.tools.module_api_template import get_module_api_template
from mozaiksai.core.app_context import (
    _source_syntax,
    build_source_corpus_bundle,
    build_source_corpus_catalog,
    context_graph,
    default_context_graph_scan_policy,
    get_related_source_files,
    index_file_map,
    read_source_file_from_bundle,
    search_source_corpus,
)
from mozaiksai.core.app_context.scan_policy import collect_source_scan_file_map
from mozaiksai.core.app_context.source_corpus import redact_source_text


def test_source_corpus_preserves_retrievable_redacted_code_context(tmp_path: Path) -> None:
    (tmp_path / "src" / "routes").mkdir(parents=True)
    (tmp_path / "src" / "api").mkdir(parents=True)
    (tmp_path / "server").mkdir()
    (tmp_path / "src" / "routes" / "listings.tsx").write_text(
        "import { fetchListings } from '../api/listings';\n"
        "export function ListingPage() {\n"
        "  return <section>{fetchListings()}</section>;\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "api" / "listings.ts").write_text(
        "export async function fetchListings() {\n"
        "  return fetch('/api/listings');\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "config.ts").write_text(
        'export const OPENAI_API_KEY = "example-redacted-value";\n',
        encoding="utf-8",
    )
    (tmp_path / "server" / "main.py").write_text(
        "from fastapi import FastAPI\n\n"
        "app = FastAPI()\n\n"
        "@app.get('/api/listings')\n"
        "def list_listings():\n"
        "    return []\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("IGNORED_ENV_VALUE=must-not-index\n", encoding="utf-8")

    scan = collect_source_scan_file_map(
        [("", tmp_path)],
        policy=default_context_graph_scan_policy({"max_files": 50}),
    )
    bundle = build_source_corpus_bundle(app_id="app_1", scan_result=scan)

    assert bundle.schema_version == "mozaiks.source_context.bundle.v1"
    assert "src/routes/listings.tsx" in bundle.file_contents
    assert ".env" not in bundle.file_contents
    assert "example-redacted-value" not in bundle.file_contents["src/config.ts"]
    assert "[REDACTED]" in bundle.file_contents["src/config.ts"]

    files_by_path = {item.path: item for item in bundle.files}
    assert files_by_path["src/routes/listings.tsx"].role == "route"
    assert files_by_path["src/api/listings.ts"].role == "api_client"
    assert files_by_path["server/main.py"].role == "entrypoint"
    assert any(symbol.name == "ListingPage" for symbol in bundle.symbols)

    read_result = read_source_file_from_bundle(bundle, "src/routes/listings.tsx")
    assert read_result["present"] is True
    assert "fetchListings" in read_result["content"]
    assert read_result["symbols"]

    search_results = search_source_corpus(bundle, "listings API", max_results=5)
    assert search_results
    assert any(result["path"] == "src/api/listings.ts" for result in search_results)

    related = get_related_source_files(bundle, "src/routes/listings.tsx")
    assert any(item["path"] == "src/api/listings.ts" and item["relationship"] == "imports" for item in related)

    catalog = build_source_corpus_catalog(bundle, max_files=10, max_chunks=4)
    assert catalog["file_count"] == len(bundle.files)
    assert catalog["chunk_count"] == len(bundle.chunks)
    assert catalog["role_counts"]["route"] == 1
    assert catalog["important_files"][0]["path"] in {
        "server/main.py",
        "src/routes/listings.tsx",
        "src/api/listings.ts",
    }


def test_generated_module_api_retains_valid_syntax_and_source_lines() -> None:
    path = "app/ui/lib/moduleApi.js"
    source = get_module_api_template()
    index = index_file_map(app_id="demo", artifact_version_id="v1", file_map={path: source})
    safe = index.safe_file_map[path]
    assert index.health_report["status"] == "healthy"
    assert index.health_report["coverage"]["parse_coverage"] == {"parsed": 1}
    assert safe.count("\n") == source.count("\n")
    assert "const token = getAccessToken()" in safe
    assert "typeof window !== 'undefined'" in safe
    assert "return token ? { Authorization:" in safe
    assert safe.count("=== 'INSUFFICIENT_TOKENS'") == source.count("=== 'INSUFFICIENT_TOKENS'") > 0


@pytest.mark.parametrize(("suffix", "source"), [
    ("js", r"""
const title = "café";
const item = { name: "API_TOKEN", value:
   "canary" };
store.set("credential",
   "canary");
const fallback = token ? token :
    "canary";
const generic = "canary"; // api_token
const complete = "/private?token" + "=canary";
const multiline = "password" +
    ":canary";
const uri = "https://user" + ":canary@host/"; // password
const password = "canary@host:443"; // credential: canary
const options = { "password": "canary with \"quotes\" #1", api_key: 'canary#two', count: 2 };
const token = getAccessToken();
const key = token === 'canary' || "canary" !== token;
const link = 'https://example.invalid/path?token=canary';
let config = { url: 'https://user:canary@example.invalid' }; // password=canary
const auth = token => token ? { Authorization: `Bearer canary ${token}` } : {};
/* token:
canary */
"""),
    ("ts", """
export const token: string =
    `canary
second canary`;
const check = (token: string) => token !== null ? verify(token) : false;
"""),
    ("jsx", 'const App = token => <View credential="canary" value={token}>password: canary</View>;'),
    ("tsx", "const App = (token: string) => <View apiKey={'canary'} value={token} />;"),
])
def test_js_secrets_masked_before_graph_extraction(suffix: str, source: str) -> None:
    path = f"app/ui/lib/sample.{suffix}"
    with patch.object(context_graph, "extract_source_syntax", wraps=context_graph.extract_source_syntax) as parse:
        index = index_file_map(app_id="demo", artifact_version_id="v1", file_map={path: source})
    safe = index.safe_file_map[path]
    assert "[REDACTED]" in safe
    assert "canary" not in index.source_corpus.model_dump_json()
    assert "canary" not in index.app_context_graph.model_dump_json()
    assert parse.call_count == 1 and parse.call_args.args[1] == safe
    assert index.health_report["status"] == "healthy"
    assert safe.count("\n") == source.count("\n")
    assert "=>" in safe and "token" in safe
    assert redact_source_text(path=path, content=safe) == safe


@pytest.mark.parametrize("grammar_available", [True, False])
def test_sensitive_js_with_unreliable_syntax_is_withheld(monkeypatch: pytest.MonkeyPatch, grammar_available: bool) -> None:
    path = "app/ui/lib/sample.js"
    source = 'const token = "canary'
    if not grammar_available:
        monkeypatch.setattr(_source_syntax, "_tree_sitter_parser", lambda language: None)
        source += '";'
    index = index_file_map(app_id="demo", artifact_version_id="v1", file_map={path: source})
    assert "canary" not in index.source_corpus.model_dump_json()
    assert "[REDACTED]" in index.safe_file_map[path]
    assert "context_graph_source_parse_incomplete" in index.health_report["warnings"]
    if not grammar_available:
        assert "context_graph_javascript_parser_fallback" in index.health_report["warnings"]
