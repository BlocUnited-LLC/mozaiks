"""Host-only allocator for a disposable browser fixture. Never loaded by Studio by default."""
import ipaddress
import json
import re

from mozaiksai.core.adapters.docker_sandbox import DockerSandboxAdapter

ID = re.compile(r"[0-9a-f]{64}")
JOB = re.compile(r"reading-net-[0-9a-f]{32}")
LABEL = "org.mozaiks.test-boundary"
GATEWAY = "com.docker.network.bridge.gateway_mode_ipv4"


class IsolatedPreviewAdapter(DockerSandboxAdapter):
    def __init__(self, *, network_id: str, job: str, image: str, peer_ids: dict[str, str]):
        super().__init__()
        if not ID.fullmatch(network_id) or not JOB.fullmatch(job) or not image.startswith("sha256:") or not ID.fullmatch(image[7:]):
            raise ValueError("fixture allocation requires immutable network, image, and owned job")
        if set(peer_ids) != {"identity", "db"} or len(set(peer_ids.values())) != 2 or any(
            not ID.fullmatch(peer) for peer in peer_ids.values()
        ):
            raise ValueError("fixture requires exact identity and Mongo peer IDs")
        self.peer_ids = dict(peer_ids)
        self.network_id = network_id
        self.job = job
        self.image = image
        self.owned_sessions: set[str] = set()

    async def create_session(self, *, template=None, timeout_seconds=None, metadata=None, envs=None):
        allowed = {"purpose", "manager_sandbox_id", "artifact_id", "app_id", "user_id",
                   "target_app_id", "build_registry_id"}
        if (not metadata or metadata.get("purpose") != "artifact_preview"
                or set(metadata) - allowed or template not in (None, self.image)):
            raise ValueError("fixture preview accepts only trusted ordinary allocation metadata")
        if any(key.endswith("_API_KEY") and value != "reading-approval-synthetic"
               for key, value in (envs or {}).items()):
            raise ValueError("fixture preview refuses real provider credentials")
        model_url = (envs or {}).get("LLM_PRIMARY_BASE_URL")
        if model_url != "http://127.0.0.1:18763/v1":
            raise ValueError("fixture model must use the preview loopback")
        result = await super().create_session(template=self.image, timeout_seconds=timeout_seconds,
                                              metadata=metadata, envs=envs)
        if not ID.fullmatch(result.session_id):
            raise RuntimeError("fixture preview returned an invalid container ID")
        self.owned_sessions.add(result.session_id)
        return result

    async def _run(self, args, timeout=60.0, **kwargs):
        if args[:2] == ["docker", "run"]:
            rc, stdout, _ = await super()._run(["docker", "network", "inspect", self.network_id], timeout=10)
            if rc != 0:
                raise RuntimeError("fixture network missing")
            row, = json.loads(stdout)
            if not (row["Id"] == self.network_id and row["Name"] == self.job
                    and (row.get("Labels") or {}).get(LABEL) == self.job
                    and row["Driver"] == "bridge" and row["Internal"] is True
                    and row["EnableIPv6"] is False
                    and (row.get("Options") or {}).get(GATEWAY) == "isolated"):
                raise RuntimeError("fixture network is not job-owned and isolated")
            if "--network" in args or "--publish" in args:
                raise RuntimeError("fixture preview allocation layout changed")
            hosts = []
            for role, peer in self.peer_ids.items():
                endpoint = (row.get("Containers") or {}).get(peer)
                if not endpoint or endpoint["Name"] != f"{self.job}-{role}":
                    raise RuntimeError("fixture network peer ownership mismatch")
                address = ipaddress.IPv4Interface(endpoint["IPv4Address"]).ip
                hosts.extend(["--add-host", f"{role}:{address}"])
            private_args = []
            i = 2
            while i < len(args):
                if args[i] == "-p":
                    if not re.fullmatch(r"127\.0\.0\.1:0:(3000|8000)", args[i + 1]):
                        raise RuntimeError("unexpected preview port binding")
                    i += 2
                    continue
                private_args.append(args[i])
                i += 1
            args = ["docker", "run", "--pull=never", "--network", self.network_id,
                    "--network-alias", "reading-preview", "--dns", "127.0.0.1",
                    "--label", f"{LABEL}={self.job}", *hosts, *private_args]
        return await super()._run(args, timeout=timeout, **kwargs)

    async def get_preview_url(self, *, session_id: str, port: int):
        if session_id not in self.owned_sessions or port != 3000:
            return None
        return "http://reading-preview:3000"

    async def terminate_session(self, *, session_id: str):
        if session_id not in self.owned_sessions:
            return False
        done = await super().terminate_session(session_id=session_id)
        if done:
            self.owned_sessions.remove(session_id)
        return done
