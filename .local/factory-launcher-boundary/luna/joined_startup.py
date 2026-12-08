"""Startup wiring for the isolated, no-provider Studio rehearsal only."""
import asyncio
import os
import sys
from pathlib import Path

from joined_runtime_profiles import PROFILE, assert_runtime_profiles, build_document

WRAPPER = "/opt/factory-joined/joined_startup.py"
SYNTHETIC_KEY = "factory-inert-fixture"
PROFILE_ENV = {
    "MOZAIKS_STUDIO_OPENAI_MODEL": PROFILE.model,
    "MOZAIKS_STUDIO_OPENAI_USE_RESPONSES_API": "false",
    "MOZAIKS_STUDIO_OPENAI_REASONING_EFFORT": "none",
    "MOZAIKS_STUDIO_OPENAI_BOUNDED_CATALOG_URL": PROFILE.base_url,
    "LLM_PRIMARY_MODEL": PROFILE.model,
    "LLM_MAX_TOKENS": str(PROFILE.output_tokens),
    "MOZAIKS_LLM_CONFIG_SKIP_MONGO": "false",
    "LLM_PRIMARY_API_KEY": SYNTHETIC_KEY,
    "MONGO_URI": "mongodb://fixture-mongo:27017/mozaiksai",
    "PLATFORM_PATH": "/opt/mozaiks/factory_app/app",
    "PYTHONPATH": "/opt/mozaiks",
}


def startup_command(command):
    return [*command[:5], WRAPPER, *command[5:]]


def verify_container_profile(config, command):
    if config.get("Entrypoint") != ["timeout"] or config.get("Cmd") != command:
        raise ValueError("joined_profile_command")
    from mozaiksai.core.adapters.llm_fallback import MODEL_API_KEY_ENV_NAMES

    provider_keys = {name for names in MODEL_API_KEY_ENV_NAMES.values() for name in names}
    forbidden = (provider_keys - {"LLM_PRIMARY_API_KEY"}) | {
        "OPENAI_ADMIN_KEY", "OPENAI_WORKLOAD_IDENTITY", "JOURNEY_UPSTREAM_OPENAI_API_KEY",
    }
    if any(variable.partition("=")[0] in forbidden for variable in config.get("Env", ())):
        raise ValueError("joined_profile_extra_provider_credential")
    for key, value in PROFILE_ENV.items():
        actual = [entry for entry in config.get("Env", ()) if entry.startswith(key + "=")]
        if actual != [f"{key}={value}"]:
            raise ValueError("joined_profile_environment")


async def verify_before_studio(app_root):
    from mozaiksai.control_plane.config import load_control_plane_config
    from mozaiksai.core.core_config import get_mongo_client
    from mozaiksai.core.data.persistence.namespaces import BuilderCollections, SYSTEM_DATABASE

    if any(os.environ.get(key) != value for key, value in PROFILE_ENV.items()):
        raise ValueError("joined_profile_environment")
    config = load_control_plane_config(app_root)
    db = get_mongo_client()[SYSTEM_DATABASE]
    collection = db[BuilderCollections.LLM_CONFIG]
    if await collection.find_one() is not None:
        raise ValueError("joined_profile_mongo_not_empty")
    await collection.insert_one(build_document(SYNTHETIC_KEY))
    await assert_runtime_profiles(config)


if __name__ == "__main__":
    try:
        asyncio.run(asyncio.wait_for(verify_before_studio(Path(PROFILE_ENV["PLATFORM_PATH"])), 15))
    except Exception:
        print('{"phase":"joined_runtime_profiles","passed":false}', flush=True)
        raise SystemExit(1) from None
    print('{"phase":"joined_runtime_profiles","passed":true}', flush=True)
    os.execv(sys.executable, [sys.executable, "-B", *sys.argv[1:]])

