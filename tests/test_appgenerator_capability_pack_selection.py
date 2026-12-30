from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from mozaiksai.core.runtime.app.module_loader import ModuleLoader

REPO_ROOT = Path(__file__).resolve().parents[1]
BUILD_CONTEXT = REPO_ROOT / "factory_app" / "build_context"


def _read_yaml(relative_path: str):
    return yaml.safe_load((REPO_ROOT / relative_path).read_text(encoding="utf-8"))


def _pack_path(pack_id: str) -> Path:
    return BUILD_CONTEXT / pack_id


def _output_paths(entries: list) -> list[str]:
    return [entry if isinstance(entry, str) else entry.get("path", entry.get("id", "")) for entry in entries]


def test_capability_routing_registers_messaging_support_and_social_separately() -> None:
    routing = _read_yaml("factory_app/build_context/AppGenerator/capability_routing.yaml")
    packs = {pack["id"]: pack for pack in routing["layers"]["capability_pack"]["packs"]}

    assert {"messaging", "support", "social"} <= set(packs)
    assert packs["support"]["requires"] == ["messaging"]
    assert "support request metadata" in packs["support"]["covers"]
    assert "friends" in packs["social"]["covers"].lower()
    assert "social_graph" not in packs


def test_capability_directory_separates_conversation_support_and_social_capabilities() -> None:
    directory = _read_yaml("factory_app/build_context/AppGenerator/capability_directory.yaml")
    by_id = {capability["id"]: capability for capability in directory["capabilities"]}

    assert {"messaging_pack", "support_pack", "social_pack"} <= set(by_id)
    assert "messaging.contacts.list" not in by_id["messaging_pack"].get("capabilities_provided", [])
    assert "support.requests.create" in by_id["support_pack"].get("capabilities_provided", [])
    assert "social.friends.connect" in by_id["social_pack"].get("capabilities_provided", [])
    support_notes = " ".join(by_id["support_pack"].get("generator_notes", []))
    assert "requires messaging_pack" in support_notes


def test_capability_directory_recommends_mozaikspay_without_selecting_it() -> None:
    directory = _read_yaml("factory_app/build_context/AppGenerator/capability_directory.yaml")
    by_id = {capability["id"]: capability for capability in directory["capabilities"]}

    mozaikspay = by_id["mozaikspay"]
    notes = " ".join(mozaikspay.get("generator_notes", []))

    assert mozaikspay["recommendation_rank"] == 1
    assert mozaikspay["capability_kind"] == "operator_pack"
    assert {"billing", "subscriptions", "usage", "saas"} <= set(mozaikspay["domains"])
    assert "explicit owner-reviewed writer" in notes
    assert "without choosing a default" in notes
    assert "Default to the mozaikspay capability pack" not in notes
    assert "Consume the selected pack's verified" in notes
    assert "do not schedule model tasks for these template-owned outputs" in notes
    assert "billing_portal facade" in notes
    assert "mozaikspay_client.py" in notes
    assert "Do not generate checkout, webhook handlers" in notes


def test_managed_adapter_rules_keep_default_packs_app_agnostic() -> None:
    directory = _read_yaml("factory_app/build_context/AppGenerator/capability_directory.yaml")
    app_agnostic_rules = " ".join(directory.get("app_agnostic_rules", []))

    assert "replaceable" in app_agnostic_rules
    assert "runtime requirements" in app_agnostic_rules
    assert "provider-neutral" in app_agnostic_rules
    assert "external_adapter replacement path" in app_agnostic_rules


def test_mozaikspay_declares_its_adapter_boundary_without_a_payment_replacement() -> None:
    directory = _read_yaml("factory_app/build_context/AppGenerator/capability_directory.yaml")
    by_id = {capability["id"]: capability for capability in directory["capabilities"]}

    mozaikspay = by_id["mozaikspay"]
    adapter_contract = mozaikspay["adapter_contract"]
    alternatives = mozaikspay.get("alternatives", [])

    assert adapter_contract["role"] == "default_managed_adapter"
    # MozaiksPay is the only payment provider: nothing replaces it with another processor.
    assert adapter_contract["replacement_kind"] == "none"
    assert adapter_contract["runtime_effect_boundary"] == "BillingFulfillmentCommand"
    assert adapter_contract["runtime_read_boundary"] == "EntitlementPort"
    assert "billing_portal" in adapter_contract["app_facing_facades"]
    assert "app/config/subscriptions.yaml" in adapter_contract["canonical_runtime_state"]
    assert alternatives == []


def test_capability_routing_defaults_subscriptions_to_mozaikspay_pack() -> None:
    routing = _read_yaml("factory_app/build_context/AppGenerator/capability_routing.yaml")
    entries = routing["layers"]["monetization"]["entries"]
    subscriptions = next(entry for entry in entries if entry["revenue_model"] == "subscriptions")
    rule = routing["layers"]["monetization"]["rule"]

    assert subscriptions["capability_pack"] == "mozaikspay"
    assert subscriptions["subscription_contract"] == "required"
    assert "managed mozaikspay pack" in subscriptions["operator_pack_note"]
    assert "hosted MozaiksPay API" in subscriptions["operator_pack_note"]
    assert "monetization_provider=mozaiks_pay" in subscriptions["operator_pack_note"]
    assert "entitlement_dispatch" in rule


def test_capability_routing_includes_operator_readiness_pack() -> None:
    routing = _read_yaml("factory_app/build_context/AppGenerator/capability_routing.yaml")
    packs = {pack["id"]: pack for pack in routing["layers"]["capability_pack"]["packs"]}

    assert "operator_readiness" in packs
    readiness = packs["operator_readiness"]
    assert readiness["capability_kind"] == "operator_pack"
    assert "readiness" in readiness["covers"].lower()
    assert "no-spend" in readiness["use_when"].lower()
    assert "brochure site" in readiness["avoid_when"].lower()


@pytest.mark.parametrize("pack_id", ["messaging", "support", "social", "entitlement_dispatch"])
def test_pack_contexts_are_registered_for_appgenerator(pack_id: str) -> None:
    context = _read_yaml(f"factory_app/build_context/{pack_id}/context.yaml")

    assert "AppGenerator" in context["applies_to_workflows"]
    assert context["pack"]["id"] == pack_id
    assert context["pack"]["status"] == "active"
    assert {asset["kind"] for asset in context["assets"]} == {"contract", "templates"}


def test_entitlement_dispatch_context_projects_capability_packs_and_operator_contracts() -> None:
    context = _read_yaml("factory_app/build_context/entitlement_dispatch/context.yaml")
    projections = context.get("projections", {}).get("context_variables", {})

    assert "capability_packs" in projections, (
        "entitlement_dispatch must project capability_packs so AppPlanAgent can see the pack descriptor"
    )
    assert projections["capability_packs"].get("from") == "capability_packs"
    assert "operator_contracts" in projections, (
        "entitlement_dispatch must project operator_contracts so the contract constraints reach the agent prompt"
    )
    assert projections["operator_contracts"].get("from") == "operator_contracts"


def test_entitlement_dispatch_pack_is_generated_module_not_managed() -> None:
    context = _read_yaml("factory_app/build_context/entitlement_dispatch/context.yaml")
    assert context["pack"]["capability_source"] == "generated_module", (
        "entitlement_dispatch is a generated module archetype — AppGenerator generates the files, "
        "it is not a managed_capability that should be declared as external_integration"
    )


def test_entitlement_dispatch_contract_uses_capability_based_skip_mechanism() -> None:
    contract = _read_yaml("factory_app/build_context/entitlement_dispatch/contract.yaml")
    writer_contract = contract["managed_assignment_writer_contract"]
    cross_pack_items = contract["cross_pack_integrations"]
    cross_pack_notes = " ".join(item.get("description", "") for item in cross_pack_items)

    # The OSS contract must NOT name a specific pack — it declares a capability flag.
    assert "current_default_managed_adapter" not in writer_contract, (
        "managed_assignment_writer_contract must not name a specific pack; "
        "use selection_mechanism with provides_capabilities instead"
    )
    assert "selection_mechanism" in writer_contract, (
        "managed_assignment_writer_contract must describe the pack-driven selection mechanism"
    )
    assert "provides_capabilities" in writer_contract["selection_mechanism"]
    assert "subscription_write_path" in writer_contract["selection_mechanism"]
    assert "provider-neutral fulfillment effects" in writer_contract["replacement_rule"]

    # cross_pack_integrations must reference the capability flag, not a specific pack name.
    capability_flags = [item.get("provides_capability") for item in cross_pack_items]
    assert "subscription_write_path" in capability_flags, (
        "cross_pack_integrations must reference provides_capability: subscription_write_path"
    )
    assert "NOT be included alongside" in cross_pack_notes


def test_mozaikspay_contract_declares_subscription_write_path_capability() -> None:
    contract = _read_yaml("factory_app/build_context/mozaikspay/contract.yaml")

    assert "subscription_write_path" in contract.get("provides_capabilities", []), (
        "The recommended MozaiksPay managed pack must declare the generic "
        "subscription_write_path capability instead of relying on pack-name "
        "special casing."
    )


def test_app_agnostic_monetization_docs_describe_subscription_write_path_flag() -> None:
    doc_paths = [
        "docs/architecture/mozaiksai/monetization-contract.md",
        "docs/architecture/builder/appgenerator-output-assembly-contract.md",
        "docs/architecture/app/app-bundle-declaratives.md",
        "docs/architecture/modules-systems/managed-capability-packs.md",
    ]

    for doc_path in doc_paths:
        text = (REPO_ROOT / doc_path).read_text(encoding="utf-8")
        assert "provides_capabilities" in text, f"{doc_path} must document the pack capability flag."
        assert "subscription_write_path" in text, f"{doc_path} must document the subscription writer flag."


def test_messaging_pack_is_thread_substrate_without_contacts_or_runtime_worker() -> None:
    context = _read_yaml("factory_app/build_context/messaging/context.yaml")
    contract = _read_yaml("factory_app/build_context/messaging/contract.yaml")
    module = _read_yaml("factory_app/build_context/messaging/templates/modules/messages/module.yaml")
    action_ids = {action["id"] for action in module["actions"]}
    cap_ids = {capability["capability_id"] for capability in module["capabilities"]}
    paths = _output_paths(contract["required_outputs"])

    assert {capability["capability_id"] for capability in context["capabilities"]} == cap_ids
    assert {"create_thread", "list_threads", "get_thread", "send_message", "mark_thread_read"} <= action_ids
    assert "messaging.threads.list" in cap_ids
    assert "messaging.messages.send" in cap_ids
    assert any("modules/messages/module.yaml" in path for path in paths)
    assert any("modules/messages/contracts/profile.yaml" in path for path in paths)
    assert any("ui/components/MessagingProfileTab.jsx" in path for path in paths)
    assert any("ui/index.js" in path for path in paths)
    assert not (_pack_path("messaging") / "templates" / "modules" / "contacts").exists()
    assert not (_pack_path("messaging") / "templates" / "modules" / "messages" / "runtime_extensions.yaml").exists()
    assert not (_pack_path("messaging") / "templates" / "modules" / "messages" / "backend" / "event_subscriber.py").exists()
    boundaries = {boundary["id"] for boundary in contract["runtime_boundaries"]}
    assert "profile_tab_composition" in boundaries


def test_messaging_template_module_loads_with_domain_events() -> None:
    loaded = ModuleLoader(str(_pack_path("messaging") / "templates")).load("messages")

    assert loaded.name == "messages"
    assert "domain.messages.message_sent" in loaded.manifests.events.event_types
    assert loaded.manifests.notifications.notifications[0].audience.user_id_field == "recipient_ids"


def test_messaging_page_uses_module_actions_not_websocket_or_legacy_events() -> None:
    source = (
        _pack_path("messaging")
        / "templates"
        / "ui"
        / "components"
        / "MessagingProfileTab.jsx"
    ).read_text(encoding="utf-8")

    assert "moduleAction('messages', 'list_threads'" in source
    assert 'moduleAction("messages", "send_message"' in source
    assert "new WebSocket" not in source
    assert "app.messages" not in source
    assert "contacts" not in source.lower()


def test_messaging_inbox_entrypoint_is_profile_tab_not_global_shell_nav() -> None:
    profile = _read_yaml("factory_app/build_context/messaging/templates/modules/messages/contracts/profile.yaml")
    assert not (_pack_path("messaging") / "templates/ui/route_manifest.json").exists()
    tab = profile["pages"][0]

    assert tab["id"] == "messages"
    assert tab["action"] == "list_threads"
    assert tab["component"] == "MessagingProfileTab"
    assert tab["route"] == "messages"
    assert tab["visibility"] == "owner_only"
    component = (_pack_path("messaging") / "templates" / "ui" / "components" / "MessagingProfileTab.jsx").read_text(encoding="utf-8")
    assert "get_thread" in component
    assert "send_message" in component
    assert "href={`/messages" not in component


def test_support_pack_requires_messaging_and_stores_only_ticket_metadata() -> None:
    contract = _read_yaml("factory_app/build_context/support/contract.yaml")
    module = _read_yaml("factory_app/build_context/support/templates/modules/support/module.yaml")
    action_ids = {action["id"] for action in module["actions"]}
    paths = _output_paths(contract["required_outputs"])

    # Machine-readable dependency is now under requires.packs (canonical format)
    requires = contract.get("requires") or {}
    pack_ids = [
        (entry.get("pack_id") if isinstance(entry, dict) else entry)
        for entry in (requires.get("packs") or [])
    ]
    assert "messaging" in pack_ids
    assert {"create_support_request", "list_support_requests", "get_support_conversation", "reply_support_request", "update_support_status"} <= action_ids
    assert "message_thread_id" not in module["actions"][0]["input_schema"]["properties"]
    assert any("modules/support/module.yaml" in path for path in paths)
    assert any("modules/support/contracts/notifications.yaml" in path for path in paths)
    assert not any("support_messages" in path for path in paths)


def test_support_template_module_loads_with_current_contracts(tmp_path) -> None:
    from shutil import copytree

    for pack, module_id in (("support", "support"), ("messaging", "messages")):
        source = _pack_path(pack) / "templates" / "modules" / module_id
        copytree(source, tmp_path / "modules" / module_id)
    loaded = ModuleLoader(str(tmp_path)).load("support")

    assert loaded.name == "support"
    assert "domain.support.request_created" in loaded.manifests.events.event_types
    assert "domain.support.status_changed" in loaded.manifests.events.event_types
    assert loaded.manifests.reactions.reactions == []
    assert loaded.manifests.notifications is not None
    notification_events = {rule.event_type for rule in loaded.manifests.notifications.notifications}
    assert {"domain.support.request_created", "domain.support.status_changed"} <= notification_events


def test_support_profile_uses_ticket_authorized_conversations() -> None:
    source = (
        _pack_path("support")
        / "templates"
        / "ui"
        / "components"
        / "SupportProfileTab.jsx"
    ).read_text(encoding="utf-8")

    assert "moduleAction('support', 'list_support_requests'" in source
    assert "moduleAction('support', 'get_support_conversation'" in source
    assert "moduleAction('support', 'reply_support_request'" in source
    assert "moduleAction('messages'" not in source
    assert "DEMO" not in source


def test_social_pack_owns_friends_invites_posts_and_feed() -> None:
    context = _read_yaml("factory_app/build_context/social/context.yaml")
    contract = _read_yaml("factory_app/build_context/social/contract.yaml")
    capabilities = {capability["capability_id"] for capability in context["capabilities"]}
    paths = _output_paths(contract["required_outputs"])

    assert "social.friends.connect" in capabilities
    assert "social.posts.comment" in capabilities
    assert any("modules/friends/module.yaml" in path for path in paths)
    assert any("modules/user_posts/module.yaml" in path for path in paths)
    assert any("modules/activity_feed/module.yaml" in path for path in paths)
    assert any("ui/components/SocialProfileTabs.jsx" in path for path in paths)
    assert not any("ui/pages/feed.yaml" in path for path in paths)
    assert not any("ui/pages/friends.yaml" in path for path in paths)
    assert not any("ui/pages/posts.yaml" in path for path in paths)
    assert not (_pack_path("social") / "templates" / "ui" / "pages" / "feed.yaml").exists()
    assert not (_pack_path("social") / "templates" / "ui" / "pages" / "friends.yaml").exists()
    assert not (_pack_path("social") / "templates" / "ui" / "pages" / "posts.yaml").exists()
    friends_profile = _read_yaml("factory_app/build_context/social/templates/modules/friends/contracts/profile.yaml")
    assert friends_profile["tabs"][0]["action"] == "list_friends_of"
    assert "profile_tab_composition" in {boundary["id"] for boundary in contract["runtime_boundaries"]}
    assert "ctx.persistence.collection(module_id, collection_name)" in " ".join(
        boundary["rule"] for boundary in contract["runtime_boundaries"]
    )


def test_social_profile_tabs_do_not_ship_demo_profile_data() -> None:
    source = (_pack_path("social") / "templates" / "ui" / "components" / "SocialProfileTabs.jsx").read_text(
        encoding="utf-8"
    )

    assert "DEMO_" not in source
    assert "demo data" not in source.lower()
