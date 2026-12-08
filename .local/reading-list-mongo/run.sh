#!/usr/bin/env bash
set -euo pipefail
: "${RUNNER_TEMP:?}"
fixture=$(realpath "$1")
label="mozaiks.reading-list-run=${GITHUB_RUN_ID:?}-${GITHUB_RUN_ATTEMPT:?}"
name="mz-reading-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
scratch=$(mktemp -d "$RUNNER_TEMP/reading-mongo.XXXXXXXX")
cid=''
worker=''
network=''
image=''
cleanup() {
    local rc=$? cleanup_status=0 owned resource
    trap - EXIT
    set +e
    docker info >/dev/null || cleanup_status=1
    for resource in "$name-worker" "$name"; do
        owned=$(docker ps -aq --filter "name=^/${resource}$" --filter "label=$label") || cleanup_status=1
        if [[ $owned == *$'\n'* ]]; then
            cleanup_status=1
        elif [[ -n $owned ]]; then
            docker rm -f "$owned" >/dev/null || cleanup_status=1
        fi
    done
    if [[ -n $network ]] && docker network inspect "$network" >/dev/null 2>&1; then
        if [[ $(docker network inspect --format '{{index .Labels "mozaiks.reading-list-run"}}' "$network") == "${label#*=}" ]]; then
            docker network rm "$network" >/dev/null || cleanup_status=1
        else
            cleanup_status=1
        fi
    fi
    owned=$(docker ps -aq --filter "label=$label") || cleanup_status=1
    [[ -z $owned ]] || cleanup_status=1
    owned=$(docker network ls -q --filter "label=$label") || cleanup_status=1
    [[ -z $owned ]] || cleanup_status=1
    if [[ -n $image ]]; then
        docker image rm "$name:local" >/dev/null || cleanup_status=1
    fi
    rm -rf -- "$scratch" || cleanup_status=1
    printf 'owned_mongo_worker_container_network_cleanup=%s\n' "$cleanup_status"
    [[ $cleanup_status == 0 ]] || exit 1
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
docker info >/dev/null
mkdir "$scratch/product" "$scratch/fixture"
git archive HEAD | tar -x -C "$scratch/product"
(
    cd "$scratch/product"
    git apply "$fixture/../factory-launcher-boundary/luna/luna-saved-catalog-transport.patch"
)
cp "$fixture"/{luna_chat_capture,reading_list_mongo,test_luna_reading_design_save,test_reading_list_build_handoff}.py "$scratch/fixture/"
cat > "$scratch/Dockerfile" <<'DOCKER'
FROM python:3.12-slim-bookworm
WORKDIR /opt/mozaiks
COPY product/ ./
RUN python3 -m pip install --no-cache-dir '.[dev]'
COPY fixture/ /opt/reading-fixture/
USER 10001:10001
DOCKER
timeout --signal=TERM --kill-after=15s 5m docker build --tag "$name:local" --label "$label" "$scratch"
image=$(docker image inspect --format '{{.Id}}' "$name:local")
bash scripts/ci/mongo_service.sh pull
network=$(docker network create --internal --label "$label" "$name")
[[ $(docker network inspect --format '{{.Internal}}' "$network") == true ]]
cid=$(docker create --network "$network" --label "$label" --name "$name" \
    --tmpfs /data/db --tmpfs /data/configdb mongo:7 mongod --bind_ip 127.0.0.1)
docker start "$cid" >/dev/null
[[ $(docker inspect --format '{{json .HostConfig.PortBindings}}' "$cid") =~ ^(null|\{\})$ ]]
for ((attempt=1; attempt<=25; attempt++)); do
    if timeout 4s docker exec "$cid" mongosh --quiet --eval 'quit(db.adminCommand({ping:1}).ok === 1 ? 0 : 1)' >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep 1
done
[[ ${ready:-0} == 1 ]]
worker=$(docker create --network "container:$cid" --label "$label" --name "$name-worker" \
    --cap-drop ALL --security-opt no-new-privileges --read-only --tmpfs /tmp:rw,exec,nosuid,nodev \
    --entrypoint /usr/bin/env "$image" -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/tmp \
    LOGS_BASE_DIR=/tmp/logs PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/opt/mozaiks:/opt/reading-fixture \
    MOZAIKS_WORKFLOWS_PATH=/opt/mozaiks/factory_app/workflows \
    MOZAIKS_STUDIO_OPENAI_MODEL=gpt-6-luna MOZAIKS_STUDIO_OPENAI_USE_RESPONSES_API=false \
    MOZAIKS_STUDIO_OPENAI_REASONING_EFFORT=none MOZAIKS_LLM_CONFIG_SKIP_MONGO=1 \
    MONGO_URI=mongodb://127.0.0.1:27017 MOZAIKS_RUN_READING_LIST_REAL_MONGO=1 \
    timeout --signal=TERM --kill-after=15s 150s python3 -m pytest -q -s -o addopts= -p no:cacheprovider --tb=short \
    '/opt/reading-fixture/test_reading_list_build_handoff.py::test_reading_list_reaches_reviewed_design[True]')
[[ $(docker inspect --format '{{.HostConfig.NetworkMode}}' "$worker") == "container:$cid" ]]
[[ $(docker inspect --format '{{json .HostConfig.PortBindings}}' "$worker") =~ ^(null|\{\})$ ]]
printf 'mongo_namespace_verified=true host_ports_published=false\n'
docker start --attach "$worker"
[[ $(docker inspect --format '{{.State.ExitCode}}' "$worker") == 0 ]]
