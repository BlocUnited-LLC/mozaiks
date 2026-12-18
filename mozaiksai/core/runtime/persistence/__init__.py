"""Future generated-module persistence API.

This package defines the generated-module persistence API. Generated code
should use ctx.persistence rather than importing get_mongo_client() directly.
"""

from __future__ import annotations

from .adapter import (
    ModulePersistenceContext,
    PersistenceCollection,
    PersistencePrincipal,
    PersistenceScopeError,
    ReadGrantCollection,
)
from .app_data import (
    DATA_COLLECTIONS,
    AppData,
    AppDataAliasError,
    aliases_from_data_contract,
    app_data_from_context,
    collection_name_for_alias,
    default_data_contract_path,
    known_data_aliases,
    load_app_data_contract,
)
from .collection_writes import next_record_timestamp
from .errors import is_unique_constraint_violation
from .indexes import (
    DatabaseIndexApplyError,
    DataContractIndexPlanItem,
    DataContractIndexRunResult,
    apply_database_indexes,
    run_data_index_application,
)
from .intent_loader import (
    DataContractLoadError,
    index_data_contract_by_entity,
    load_data_contract,
)
from .migrations import (
    APP_DATA_MIGRATIONS_COLLECTION,
    DatabaseMigrationError,
    DatabaseMigrationOperationError,
    apply_data_migrations,
    get_migration_health_report,
    load_data_migrations,
    migration_hash,
)
from .mongo import MongoPersistenceCollection, MongoPersistenceContext
from .naming import (
    collection_name_for,
    safe_identifier,
    scope_filter_for,
    scope_metadata,
    short_stable_hash,
)
from .platform_modules import CollectionAccess, PlatformModuleDeclarations
from .startup_policy import (
    DATABASE_STARTUP_POLICY_ENV,
    DatabaseStartupPolicyError,
    database_persistence_is_enabled,
    get_database_startup_policy,
)
from .transaction import run_app_data_transaction

__all__ = [
    "ModulePersistenceContext",
    "MongoPersistenceCollection",
    "MongoPersistenceContext",
    "PersistenceCollection",
    "PersistencePrincipal",
    "PersistenceScopeError",
    "ReadGrantCollection",
    "PlatformModuleDeclarations",
    "AppData",
    "AppDataAliasError",
    "CollectionAccess",
    "DataContractLoadError",
    "DataContractIndexPlanItem",
    "DataContractIndexRunResult",
    "DATA_COLLECTIONS",
    "DatabaseIndexApplyError",
    "DATABASE_STARTUP_POLICY_ENV",
    "APP_DATA_MIGRATIONS_COLLECTION",
    "DatabaseMigrationError",
    "DatabaseMigrationOperationError",
    "DatabaseStartupPolicyError",
    "database_persistence_is_enabled",
    "aliases_from_data_contract",
    "app_data_from_context",
    "apply_database_indexes",
    "apply_data_migrations",
    "collection_name_for_alias",
    "collection_name_for",
    "default_data_contract_path",
    "get_migration_health_report",
    "index_data_contract_by_entity",
    "known_data_aliases",
    "is_unique_constraint_violation",
    "load_app_data_contract",
    "load_data_contract",
    "load_data_migrations",
    "migration_hash",
    "next_record_timestamp",
    "run_data_index_application",
    "run_app_data_transaction",
    "get_database_startup_policy",
    "safe_identifier",
    "scope_filter_for",
    "scope_metadata",
    "short_stable_hash",
]
