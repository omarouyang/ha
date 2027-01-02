"""Home Assistant configuration export & sync utility (reads HA_URL and HA_TOKEN from .env or env vars).

Usage:
    python tools/ha_sync.py export   # Export live HA automations, scripts, helpers, categories & dashboards to YAML
    python tools/ha_sync.py apply    # Push local YAML automations, scripts & dashboards back to HA
"""

import base64
import json
import os
import pathlib
import socket
import struct
import sys
import urllib.error
import urllib.parse
import urllib.request
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_env():
    env_file = REPO_ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

    ha_url = os.environ.get("HA_URL", "").rstrip("/")
    ha_token = os.environ.get("HA_TOKEN", "").strip()
    if not ha_url or not ha_token:
        raise SystemExit("Missing HA_URL or HA_TOKEN. Copy .env.example to .env and set your credentials.")
    return ha_url, ha_token


def dump_yaml(data) -> str:
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=120)


class HaClient:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url
        self.token = token
        parsed = urllib.parse.urlparse(base_url)
        self.host = parsed.hostname
        self.port = parsed.port or (443 if parsed.scheme == "https" else 80)

    def api(self, method: str, path: str, payload=None):
        data = None
        headers = {"Authorization": f"Bearer {self.token}"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {e.code} {method} {path}: {body}") from e

    def ws_session(self):
        return HaWS(self.host, self.port, self.token)


class HaWS:
    def __init__(self, host: str, port: int, token: str):
        self.s = socket.create_connection((host, port), timeout=10)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            "GET /api/websocket HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.s.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            resp += self.s.recv(4096)
        self._id = 0
        self._recv()  # auth_required
        self._send({"type": "auth", "access_token": token})
        auth = self._recv()
        if auth.get("type") != "auth_ok":
            raise RuntimeError(f"WS auth failed: {auth}")

    def _recv_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.s.recv(n - len(buf))
            if not chunk:
                raise RuntimeError("WS connection closed")
            buf += chunk
        return buf

    def _recv(self):
        hdr = self._recv_exact(2)
        length = hdr[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_exact(8))[0]
        return json.loads(self._recv_exact(length).decode("utf-8"))

    def _send(self, obj):
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        header.extend(mask)
        self.s.sendall(bytes(header) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def call(self, msg_type: str, **kwargs):
        self._id += 1
        self._send({"id": self._id, "type": msg_type, **kwargs})
        while True:
            msg = self._recv()
            if msg.get("id") == self._id:
                if not msg.get("success", False):
                    raise RuntimeError(f"WS {msg_type} failed: {msg}")
                return msg.get("result")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.s.close()


def export_all(client: HaClient):
    _, states = client.api("GET", "/api/states")

    # 1. Automations
    auto_dir = REPO_ROOT / "automations"
    auto_dir.mkdir(parents=True, exist_ok=True)
    exported_autos = 0
    for s in sorted(states, key=lambda x: x["entity_id"]):
        if not s["entity_id"].startswith("automation."):
            continue
        aid = str(s.get("attributes", {}).get("id", "")).strip()
        if not aid:
            continue
        try:
            _, cfg = client.api("GET", f"/api/config/automation/config/{aid}")
            fname = f"{aid}.yaml" if (aid.startswith(("migrated_", "bedroom_alarm_", "kids_reminder_")) or (auto_dir / f"{aid}.yaml").exists()) else f"existing_{s['entity_id'].split('.', 1)[1]}.yaml"
            (auto_dir / fname).write_text(dump_yaml(cfg), encoding="utf-8")
            exported_autos += 1
        except Exception as e:
            print(f"  [skip automation] {s['entity_id']} ({aid}): {e}")
    print(f"Exported {exported_autos} automations -> automations/")

    # 2. Scripts (resolve real unique_id via entity registry for renamed scripts)
    script_dir = REPO_ROOT / "scripts"
    script_dir.mkdir(parents=True, exist_ok=True)
    with client.ws_session() as ws:
        reg = ws.call("config/entity_registry/list")
        script_uid_map = {
            r["entity_id"]: str(r["unique_id"]).strip()
            for r in reg
            if r.get("entity_id", "").startswith("script.") and r.get("unique_id")
        }

    exported_scripts = 0
    scripts_meta = {}
    for s in sorted(states, key=lambda x: x["entity_id"]):
        if not s["entity_id"].startswith("script."):
            continue
        eid = s["entity_id"]
        sid = eid.split(".", 1)[1]
        reg_uid = script_uid_map.get(eid, "")
        candidates = []
        if reg_uid:
            candidates.append(reg_uid)
        if sid not in candidates:
            candidates.append(sid)

        fetched = False
        used_id = None
        for cid in candidates:
            try:
                _, cfg = client.api("GET", f"/api/config/script/config/{cid}")
                (script_dir / f"{sid}.yaml").write_text(dump_yaml(cfg), encoding="utf-8")
                exported_scripts += 1
                used_id = cid
                fetched = True
                break
            except Exception:
                continue
        if fetched and used_id and used_id != sid:
            scripts_meta[sid] = used_id
        elif not fetched:
            print(f"  [skip script] {eid} (tried={candidates})")

    if scripts_meta:
        (script_dir / "_scripts_meta.yaml").write_text(dump_yaml(dict(sorted(scripts_meta.items()))), encoding="utf-8")
    print(f"Exported {exported_scripts} scripts -> scripts/" + (f" ({len(scripts_meta)} renamed mapped in _scripts_meta.yaml)" if scripts_meta else ""))

    # 3. Helpers, Categories & Dashboards via WebSocket
    helpers_dir = REPO_ROOT / "helpers"
    helpers_dir.mkdir(parents=True, exist_ok=True)
    dash_dir = REPO_ROOT / "dashboards"
    dash_dir.mkdir(parents=True, exist_ok=True)

    with client.ws_session() as ws:
        for htype in ("input_number", "input_boolean", "input_select", "input_datetime", "input_text", "counter"):
            items = ws.call(f"{htype}/list")
            (helpers_dir / f"{htype}.yaml").write_text(dump_yaml(items), encoding="utf-8")
            print(f"Exported {len(items)} {htype} -> helpers/{htype}.yaml")

        cats = ws.call("config/category_registry/list", scope="automation")
        (helpers_dir / "categories.yaml").write_text(dump_yaml(cats), encoding="utf-8")
        print(f"Exported {len(cats)} automation categories -> helpers/categories.yaml")

        default_cfg = ws.call("lovelace/config")
        (dash_dir / "lovelace.yaml").write_text(dump_yaml(default_cfg), encoding="utf-8")
        print("Exported default dashboard -> dashboards/lovelace.yaml")

        dbs = ws.call("lovelace/dashboards/list")
        (dash_dir / "_dashboards_meta.yaml").write_text(dump_yaml(dbs), encoding="utf-8")
        for db in dbs:
            up = db.get("url_path")
            if up in ("omar-home", "smart-home-control"):
                cfg = ws.call("lovelace/config", url_path=up)
                (dash_dir / f"{up}.yaml").write_text(dump_yaml(cfg), encoding="utf-8")
                print(f"Exported dashboard '{db.get('title')}' -> dashboards/{up}.yaml")


def apply_scripts(client: HaClient):
    script_dir = REPO_ROOT / "scripts"
    if not script_dir.exists():
        return

    meta_map = {}
    meta_file = script_dir / "_scripts_meta.yaml"
    if meta_file.exists():
        loaded = yaml.safe_load(meta_file.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            meta_map = {str(k): str(v).strip() for k, v in loaded.items() if v}

    with client.ws_session() as ws:
        reg = ws.call("config/entity_registry/list")
        live_uid_map = {
            r["entity_id"].split(".", 1)[1]: str(r["unique_id"]).strip()
            for r in reg
            if r.get("entity_id", "").startswith("script.") and r.get("unique_id")
        }

    for p in sorted(script_dir.glob("*.yaml")):
        if p.name.startswith("_"):
            continue
        cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
        target_id = live_uid_map.get(p.stem) or meta_map.get(p.stem) or p.stem
        client.api("POST", f"/api/config/script/config/{target_id}", cfg)
        suffix = f" (id={target_id})" if target_id != p.stem else ""
        print(f"Applied script.{p.stem}{suffix}")


def apply_all(client: HaClient):
    # Push local scripts
    apply_scripts(client)

    # Push local automations
    auto_dir = REPO_ROOT / "automations"
    if auto_dir.exists():
        for p in sorted(auto_dir.glob("*.yaml")):
            cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
            aid = str(cfg.get("id", p.stem))
            client.api("POST", f"/api/config/automation/config/{aid}", cfg)
            print(f"Applied automation id={aid} ({cfg.get('alias')})")

    # Push local dashboards
    dash_dir = REPO_ROOT / "dashboards"
    if dash_dir.exists():
        with client.ws_session() as ws:
            for p in sorted(dash_dir.glob("*.yaml")):
                if p.name.startswith("_"):
                    continue
                cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
                if p.stem == "lovelace":
                    ws.call("lovelace/config/save", config=cfg)
                else:
                    ws.call("lovelace/config/save", url_path=p.stem, config=cfg)
                print(f"Applied dashboard /{p.stem}")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "export"
    ha_url, ha_token = load_env()
    client = HaClient(ha_url, ha_token)
    if cmd == "export":
        export_all(client)
    elif cmd == "apply":
        apply_all(client)
    else:
        raise SystemExit(f"Unknown command: {cmd}. Use 'export' or 'apply'.")


if __name__ == "__main__":
    main()
