#!/usr/bin/env bash
set -euo pipefail
: "${RUNNER_TEMP:?}"
fixture=$(realpath "$1")
label="mozaiks.reading-list-run=${GITHUB_RUN_ID:?}-${GITHUB_RUN_ATTEMPT:?}"
cname="mz-reading-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
cid=''
network=''
port=''
cleanup() {
    local rc=$? cleanup_status=0 owned
    trap - EXIT
    set +e
    docker info >/dev/null || cleanup_status=1
    if [[ -z $cid ]]; then
        owned=$(docker ps -aq --filter "name=^/${cname}$" --filter "label=$label")
        [[ $owned != *$'\n'* ]] || cleanup_status=1
        [[ $cleanup_status != 0 ]] || cid=$owned
    fi
    if [[ -n $cid ]] && docker container inspect "$cid" >/dev/null 2>&1; then
        if [[ $(docker inspect --format '{{index .Config.Labels "mozaiks.reading-list-run"}}' "$cid") == "${label#*=}" ]]; then
            docker rm -f "$cid" >/dev/null || cleanup_status=1
        else
            cleanup_status=1
        fi
    fi
    if [[ -n $network ]] && docker network inspect "$network" >/dev/null 2>&1; then
        if [[ $(docker network inspect --format '{{index .Labels "mozaiks.reading-list-run"}}' "$network") == "${label#*=}" ]]; then
            docker network rm "$network" >/dev/null || cleanup_status=1
        else
            cleanup_status=1
        fi
    fi
    [[ -z $(docker ps -aq --filter "label=$label") ]] || cleanup_status=1
    [[ -z $(docker network ls -q --filter "label=$label") ]] || cleanup_status=1
    if [[ -n $port ]]; then
        python3 - "$port" <<'PY' || cleanup_status=1
import socket,sys
with socket.socket() as listener:
    listener.settimeout(1)
    assert listener.connect_ex(("127.0.0.1", int(sys.argv[1]))) != 0
PY
    fi
    printf 'owned_mongo_container_network_listener_cleanup=%s\n' "$cleanup_status"
    [[ $cleanup_status == 0 ]] || exit 1
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
docker info >/dev/null
bash scripts/ci/mongo_service.sh pull
network=$(docker network create --internal --label "$label" "$cname")
cid=$(docker create --network "$network" --label "$label" --name "$cname" \
    --publish 127.0.0.1::27017 --tmpfs /data/db --tmpfs /data/configdb mongo:7 \
    mongod --bind_ip_all)
docker start "$cid" >/dev/null
binding=$(docker port "$cid" 27017/tcp)
[[ $binding =~ ^127\.0\.0\.1:([0-9]+)$ ]]
port=${BASH_REMATCH[1]}
for ((attempt=1; attempt<=25; attempt++)); do
    if timeout 4s docker exec "$cid" mongosh --quiet --eval 'quit(db.adminCommand({ping:1}).ok === 1 ? 0 : 1)' >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep 1
done
[[ ${ready:-0} == 1 ]]
[[ $(docker inspect --format '{{len .NetworkSettings.Networks}}' "$cid") == 1 ]]
timeout --signal=TERM --kill-after=15s 150s env -i PATH="$PATH" HOME="$RUNNER_TEMP" \
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD:$fixture" MOZAIKS_WORKFLOWS_PATH="$PWD/factory_app/workflows" \
    MOZAIKS_STUDIO_OPENAI_MODEL=gpt-6-luna MOZAIKS_STUDIO_OPENAI_USE_RESPONSES_API=false \
    MOZAIKS_STUDIO_OPENAI_REASONING_EFFORT=none MOZAIKS_LLM_CONFIG_SKIP_MONGO=1 \
    MONGO_URI="mongodb://127.0.0.1:$port" MOZAIKS_RUN_READING_LIST_REAL_MONGO=1 \
    python3 -m pytest -q -s -o addopts= -p no:cacheprovider --tb=short \
    "$fixture/test_reading_list_build_handoff.py" -k True
