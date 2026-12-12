# Monitoring and Alerting

This page lists what the runtime exposes for health checks, logs and traces.

The runtime exports no Prometheus metrics. It serves no scrape endpoint and
defines no `mozaiks_*` metric.

## Health Probes

These endpoints are unauthenticated. The runtime, platform and Studio hosts all
serve them.

| Endpoint | Checks | Returns 503 when |
|---|---|---|
| `GET /api/health/live` | Nothing beyond the process answering | Never |
| `GET /api/health/readiness` (alias `/api/health/ready`) | MongoDB ping, transport initialised, app startup not degraded | Any check fails |
| `GET /api/health` | MongoDB ping; also returns workflow counts and transport state | The MongoDB client is not initialised or the ping fails |
| `GET /health` (platform and Studio hosts) | App startup not degraded | Module loading degraded at startup |

A healthy readiness response is
`{"status": "ready", "checks": {"mongodb": "ok", "transport": "ok", "app_startup": "ok"}}`.
A failing one has `"status": "degraded"`, and adds `failed_module_count` when
modules failed to load.

Use `/api/health/live` for liveness and `/api/health/readiness` for readiness,
as the Helm chart does. The Dockerfile and Compose healthchecks call
`/api/health`.

## Authenticated Status Endpoints

Each instance reports only its own process.

- `GET /health/active-runs` (any signed-in principal) returns
  `{"active_count": N, "runs": [...]}` for the background workflow tasks held
  in this process.
- `GET /api/events/metrics` (any signed-in principal) returns the in-process
  event dispatcher counters and `handler_count`.

## Logs

- Everything is written to `mozaiks.log` under `LOGS_BASE_DIR`. Without
  `LOGS_BASE_DIR` the directory is `logs/logs/` beside the installed `logs`
  package, which in a source checkout is `<repo>/logs/logs/`. The image sets
  `LOGS_BASE_DIR=/app/logs`, and `infra/compose/docker-compose.prod.yml` binds
  `/app/logs` to `<repo>/logs`.
- `LOGS_AS_JSON=true` writes that file as JSON lines with `ts`, `level`,
  `logger`, `msg` and `extra` fields. Console output, which is what
  `docker logs` and `kubectl logs` show, stays human-readable. The Helm chart
  sets `LOGS_AS_JSON=true`.
- `CLEAR_LOGS_ON_START=1` deletes the log file at startup. Leave it at `0` in
  production.

### Log Events To Alert On

| Message prefix | Level | Meaning |
|---|---|---|
| `AUTH_FAILED` | WARNING | A bearer token failed validation. `extra.event` is `AUTH_FAILED`, with `provider` and `status`. WebSocket failures log `AUTH_FAILED (websocket)`. |
| `CIRCUIT_OPEN name=app_backend` | WARNING | The circuit breaker around the external app backend client opened after repeated failures. This is the only circuit breaker; LLM calls have none. |
| `BACKEND_CIRCUIT_OPEN` | WARNING | An app backend request was refused while that circuit was open. The caller receives `backend_circuit_open`. |
| `data_migrations_NOT_APPLIED` | WARNING | App data migrations failed during platform startup. With `MOZAIKS_DATABASE_STARTUP_POLICY=required` the host then refuses to start. |
| `MODEL_PROVIDER_REFUSED` | ERROR | The AI model provider refused the deployment's account or model: no credits or quota left, a rejected API key, denied access, or a model the account cannot use. The message names the provider, the model, the workflow and agent, the fix and the provider's console. See [Model Provider Refusals](#model-provider-refusals). |
| `MODEL_PROVIDER_CALL_FAILED` | WARNING | One AI model provider call failed for a reason that may recover, such as overload (503) or a short rate limit (429). The line gives the provider, model, workflow, agent, HTTP status and error class, never the response text. It is logged for workflow agents and structured checkpoint calls, not for general (Ask) mode. AG2 repeats the call within the caller's retry budget, twice more for workflow agents; a run of these lines without a later success is a provider outage. |
| `Retrying google.genai._api_client.BaseApiClient._async_request_once` | INFO | google-genai is waiting before it sends a busy or failing Gemini request again (408 or 5xx): three attempts by default, with growing, jittered waits. Logged by the `google_genai._api_client` logger; the line includes the provider's error text, so it stays in the server log. |

The app backend circuit opens after `CIRCUIT_BREAKER_FAILURE_THRESHOLD`
consecutive failures (default 5). It probes again after
`CIRCUIT_BREAKER_RECOVERY_TIMEOUT` seconds (default 30) and closes after
`CIRCUIT_BREAKER_SUCCESS_THRESHOLD` successful probes (default 2). Circuit
state is per process.

## Model Provider Refusals

When the AI model provider refuses the account or the model, retrying cannot
help: someone has to add credits, replace a key, grant access or choose another
model. This includes a spent quota the provider says will not reset for an
hour or more, such as a Google AI Studio Free Tier key's daily request limit;
the operator notice then names the quota, its limit and when it resets. Those
values come from the provider's response, so a quota id that is not a short
identifier, or a limit that is not a whole number, is left out of the notice.
The person whose run failed sees one sentence that names neither the
provider nor its console and says the administrator has been alerted. The
operator is told the rest in three places:

- **The server log**, always: one `MODEL_PROVIDER_REFUSED` line per refused
  call, for example
  `Google AI Studio refused gemini-3.8-flash (HTTP 402, billing) for AppGenerator/ModuleAgent. Add credits or restore billing on the Google AI Studio account. https://ai.studio/projects`.
- **The admin Overview page**, as a red banner, from `provider_alerts` in
  `GET /api/admin/usage`. There is one alert per app, provider, model and kind
  of refusal, with how many calls were refused and when the last one was.
  The banner names the provider and model and links to the provider's
  console only when the server sets `MOZAIKS_PROVIDER_ALERT_DETAILS=true`.
  Leave it unset where an app's admins are your customers and should not
  learn which provider the deployment uses; they still see that the provider
  refused, and the log still has the details. An admin whose sign-in is bound
  to one app sees only that app's alerts.
- **A webhook**, when `MOZAIKS_OPERATOR_ALERT_WEBHOOK_URL` is set: a JSON
  `POST` with the log line as `text` (Slack) and `content` (Discord), plus
  `event`, `provider`, `model`, `kind` and `status`. It is sent at most once an
  hour per alert, across every process sharing the database, however often
  the alert closes and reopens. A failed post is logged without the URL, which
  is a credential.

An alert closes when a call to the same provider and model succeeds again,
in whichever worker or replica serves it, including after a restart; a
refusal after that reopens it with a new count. The process that recorded the
alert closes it at its next success. Every other process looks for alerts to
close at its first success for that app, provider and model, and then at a
success at most once a minute; a success in between does not look. A process
remembers its last look for up to 4,096 such scopes and forgets the oldest
beyond that, so a workload cycling through more scopes than that can look on
every success. While
calls keep succeeding, the banner therefore clears within about a minute of
the recovery. An alert whose record lands after a process's last look, with no
successful call after it, is not closed: it stops showing 24 hours after its
last refusal.

Each refusal and success is timed when it happens, not when its write reaches
the database: a success closes only refusals that came before it, and a
refusal that came before a close does not reopen the alert, even when the
writes arrive out of order. Between processes, "before" is judged by each
process's own clock, so it is only as exact as their clocks agree.
Alerts are stored in the `RuntimeProviderAlerts` collection of the `mozaiksai`
database.

Only the log line is written before the refusal is raised. Recording an
alert, posting the webhook and closing an alert run in the background, so
neither a refused nor a successful model call waits on them, and a failure in
them never replaces the refusal. A webhook post is abandoned after 10
seconds. A database write is left to finish or fail on the database client's
own timeouts, so the next write for the same alert never overtakes it.

The console links cover Google AI Studio, OpenAI and Anthropic. For any other
provider the alert names the `api_type` and gives no link.

## Traces (Optional)

Set `AG2_OTEL_ENABLED=true` to configure OpenTelemetry once at host startup and
attach AG2 `TelemetryMiddleware` to every agent. Spans carry
`mozaiks.workflow.name`, `mozaiks.agent.name`, `mozaiks.app.id`,
`mozaiks.chat.id` and `mozaiks.user.id`.

| Variable | Default | Effect |
|---|---|---|
| `AG2_OTEL_EXPORTER` | `console` | `console` prints spans to stdout; `otlp` sends them over gRPC |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://localhost:4317` | Collector endpoint for `otlp` |
| `OTEL_EXPORTER_OTLP_HEADERS` | empty | Comma-separated `key=value` headers for `otlp` |
| `AG2_OTEL_SERVICE_NAME` | `mozaiks-runtime` | `service.name` on every span |
| `AG2_OTEL_CAPTURE_MESSAGES` | `false` | Include message content in spans |

`otlp` needs the OTLP gRPC exporter (`pip install "mozaiks[tracing]"`).
Without it, the runtime logs a warning and falls back to `console`. Without the
OpenTelemetry SDK, `AG2_OTEL_ENABLED` has no effect. Alert rules on traces
belong in your tracing backend; the repository ships none.

## AG2 Counters (Optional)

`GET /api/admin/metrics/runtime` (admin only, platform and Studio hosts)
returns JSON totals for agent turns, LLM calls and their duration, LLM tokens
and tool calls, read from AG2's `MetricsMiddleware`. It returns
`{"available": false}` unless all of these hold:

- `AG2_METRICS_ENABLED=true`;
- `prometheus_client` and AG2's metrics middleware are installed (neither is a
  declared dependency of `mozaiks`);
- at least one agent has been built in this process.

The counters are per process and reset on restart.

## Runbooks

- [Keycloak unreachable](runbooks/keycloak-unreachable.md)
