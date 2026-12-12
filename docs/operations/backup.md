# Backup and Recovery

This page lists what holds state in a Mozaiks deployment and how to back it up
with the tools in the shipped Compose stack. The repository ships no backup
script or schedule.

## What Holds State

| Store | Contents |
|---|---|
| MongoDB database `mozaiksai` | Runtime and builder state, including `ChatSessions` (sessions and their messages) and `AppDataMigrations`. The framework collection names are listed in `mozaiksai/core/data/persistence/namespaces.py`. |
| MongoDB database `mozaiks_apps` (`MOZAIKS_APP_DATABASE_NAME`) | App module data written through `ctx.persistence`, and `feature_flags` |
| MongoDB database `mozaiks_audit` (`MOZAIKS_AUDIT_DATABASE_NAME`) | `audit_log` |
| MongoDB database `mozaiksai_artifacts` | Artifact bundles in the GridFS bucket `artifact_bundles`, only when `MOZAIKS_ARTIFACT_CONTENT_BACKEND=gridfs` |
| MongoDB database `mozaiksai_media` | Generated media, only when `MOZAIKS_MEDIA_CONTENT_BACKEND=gridfs` |
| Filesystem | Artifact bundles under `generated_artifacts/` when `MOZAIKS_ARTIFACT_CONTENT_BACKEND` is `local` (the default). Generated media under `MOZAIKS_MEDIA_STORAGE_DIR` (default `generated_media/`) when `MOZAIKS_MEDIA_CONTENT_BACKEND` is `local` (the default). Both default paths are relative to the process working directory, which is `/app` in the image. |
| Postgres, Compose volume `MozaiksAI_keycloak_db` | Keycloak users, clients, credentials and realm settings |

`MOZAIKS_MEDIA_CONTENT_BACKEND=azure_blob` stores media in Azure Blob Storage
instead.

In `infra/compose/docker-compose.prod.yml` the runtime container mounts only
the log directory and the workflow packs. With the `local` backends, artifact
and media content lives in the container filesystem and is lost when the
container is recreated. Use `gridfs` there, or add a volume.

## MongoDB

The Compose MongoDB is a standalone `mongo:7` server named `mozaiksai-mongo`,
with its data in the Compose volume `MozaiksAI_mongo_data`. It runs without
authentication and without a replica set, so `mongodump --oplog` and
point-in-time restore are not available. Stop the runtime first if you need a
consistent dump. The image includes `mongodump`, `mongorestore` and `mongosh`.

Back up every database to a compressed archive on the host:

```bash
docker exec mozaiksai-mongo mongodump --archive --gzip > mongo-$(date +%Y%m%d-%H%M%S).archive.gz
```

Restore with the runtime stopped. `--drop` replaces each restored collection:

```bash
docker exec -i mozaiksai-mongo mongorestore --archive --gzip --drop < mongo-<timestamp>.archive.gz
```

Check the result:

```bash
docker exec mozaiksai-mongo mongosh --quiet --eval '
  print("ChatSessions:", db.getSiblingDB("mozaiksai").ChatSessions.countDocuments());
  print("audit_log:", db.getSiblingDB("mozaiks_audit").audit_log.countDocuments());
'
```

For a MongoDB outside Compose, run the same tools with `--uri "$MONGO_URI"`.

## Keycloak

Keycloak keeps its state in Postgres: the `keycloak-db` service, container
`mozaiksai-keycloak-db`, database and user `keycloak`, and the Compose volume
`MozaiksAI_keycloak_db`. Docker prefixes the volume with the Compose project
name; `docker volume ls` shows the full name.

Back up:

```bash
docker exec mozaiksai-keycloak-db pg_dump -U keycloak -d keycloak -Fc > keycloak-$(date +%Y%m%d-%H%M%S).dump
```

Restore with Keycloak stopped:

```bash
docker compose --env-file .env -f infra/compose/docker-compose.yml stop keycloak
docker exec -i mozaiksai-keycloak-db pg_restore -U keycloak -d keycloak --clean --if-exists < keycloak-<timestamp>.dump
docker compose --env-file .env -f infra/compose/docker-compose.yml start keycloak
```

`infra/keycloak/export.sh` writes the realm settings to
`factory_app/app/brand/realm-export.json`, the seed that Compose imports with
`--import-realm`. That file holds the realm settings and the `mozaiks-studio`
and `mozaiks-api` client definitions without secrets, but no users or
credentials. It is not a backup. See [Keycloak unreachable](runbooks/keycloak-unreachable.md).

## Files

When the `local` backends are in use, include `generated_artifacts/` and the
media directory in the host's file backups.
