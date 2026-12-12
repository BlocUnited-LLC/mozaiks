# Deploying a New Version

This page covers what a restart does to running work and how to roll out a new
version with what the repository ships.

## What A Restart Interrupts

Chat sessions and their messages are stored in MongoDB
(`mozaiksai.ChatSessions`) and survive a restart. In-flight runs are held in
process memory. On shutdown the host closes its live AG2 runs and does not wait
for running workflows to finish, so a deploy interrupts any run active on the
instance being replaced. There is no drain endpoint.

To keep interruptions small:

1. Run at least two instances behind a load balancer.
2. Take one instance out of the load balancer.
3. With a signed-in token, poll `GET /health/active-runs` on that instance
   until `active_count` is 0. The count covers only the background workflow
   tasks held in that process.
4. Stop and replace the instance, check readiness, and put it back.

The chat UI reconnects its WebSocket after an unexpected close. With database
persistence enabled, a MongoDB lease
(`mozaiksai/core/runtime/persistence/distributed_lock.py`) lets only one
instance start, resume or restart a given chat at a time.

The new instance needs the same configuration as the one it replaces,
including authentication. With no authentication configuration at all, the
host refuses to start.

## Images

No image is published. Build one from `infra/docker/Dockerfile` and push it to
your own registry:

```bash
docker build -f infra/docker/Dockerfile -t <registry>/mozaiks:<version> .
docker push <registry>/mozaiks:<version>
```

The Helm default `ghcr.io/blocunited-llc/mozaiks` is not published, so set
`image.repository` and `image.tag`.

## Docker Compose

Compose runs a single application container: `mozaiksai-runtime` in
`infra/compose/docker-compose.prod.yml`, and `mozaiksai-app` in
`infra/compose/docker-compose.yml`. A Compose deploy therefore has downtime:

```bash
docker compose --env-file .env -f infra/compose/docker-compose.prod.yml build runtime
docker compose --env-file .env -f infra/compose/docker-compose.prod.yml up -d --no-deps runtime
until curl -sf http://localhost:8000/api/health/readiness; do sleep 2; done
```

## Kubernetes (Helm Chart)

`infra/helm/mozaiks` sets:

- `strategy: RollingUpdate` with `maxSurge: 1` and `maxUnavailable: 0`;
- `terminationGracePeriodSeconds: 60`. This only bounds how long Kubernetes
  waits after SIGTERM; the host does not use it to drain runs;
- liveness `GET /api/health/live` (initial delay 20 s, period 15 s) and
  readiness `GET /api/health/readiness` (initial delay 10 s, period 10 s),
  each with failure threshold 3;
- `replicaCount: 2`, and a PodDisruptionBudget with `minAvailable: 1`.

Do not point liveness at `/api/health`. It pings MongoDB and returns 503 while
MongoDB is unreachable, so it would restart pods during a database outage.

Roll out:

```bash
helm upgrade <release> ./infra/helm/mozaiks -f my-values.yaml \
  --set image.repository=<registry>/mozaiks --set image.tag=<version>
kubectl rollout status deployment/<release>-mozaiks --timeout=5m
```

Resources are named `<release>-mozaiks`, or just `<release>` when the release
name already contains `mozaiks`. `fullnameOverride` replaces that name. The
container is named `mozaiks`.

## App Data Migrations

During startup, the platform host (and the Studio host, which builds on it)
applies the `data/migrations/*.json` files in the app root, in filename order.

- Each migration is recorded by id and content hash in
  `mozaiksai.AppDataMigrations`. A migration already applied with the same
  hash is skipped.
- Only `ensure_collection` and `ensure_index` operations are supported, so
  migrations are additive.
- Success logs `data_migrations_APPLIED` and failure logs
  `data_migrations_NOT_APPLIED`. With `MOZAIKS_DATABASE_STARTUP_POLICY`
  at `best_effort` (the default) startup continues; with `required` the host
  refuses to start.
- An applied migration whose file has since changed fails with
  "different hash". A failed migration is retried only after its
  `AppDataMigrations` record is cleared.

To check a deploy, search the log for the tags:

```bash
grep data_migrations_ "$LOGS_BASE_DIR/mozaiks.log"
```

See [Monitoring and Alerting](alerting.md) for the log location.
