"""NC Inovar Agente.

Calls the NC Inovar server, never the other way round, and accepts only the commands in COMMANDS.
Anything the client must approve is approved here, in the client's own Home Assistant."""
import asyncio
import base64
import calendar
import fcntl
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import ssl
import struct
import sys
import time
from pathlib import Path

import aiohttp
from aiohttp import web
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from panel import page

VERSION = "1.0.0"
DATA = Path(os.environ.get("AGENT_DATA", "/data"))
SUP = os.environ.get("AGENT_SUPERVISOR", "http://supervisor")
TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
HA_HOST = os.environ.get("AGENT_HA_HOST", "127.0.0.1")
INGRESS_PEER = os.environ.get("AGENT_INGRESS_PEER", "172.30.32.2")
NETBIRD_NET = ipaddress.ip_network(os.environ.get("AGENT_NETBIRD_NET", "100.64.0.0/10"))
SCREEN_PORT, MCP_PORT = 18123, 18583
STATUS_EVERY = float(os.environ.get("AGENT_STATUS_EVERY", "60"))
HA_MCP_PORT = int(os.environ.get("AGENT_HA_MCP_PORT", "9583"))
PAIR = re.compile(r"^NCHA1-(?P<host>[^\s-]+:\d{2,5})-(?P<fp>[0-9a-f]{64})-(?P<code>[A-Z0-9]{16})$")
SLUG = re.compile(r"^[a-z0-9_-]{1,80}$")
VERSION_RX = re.compile(r"^[A-Za-z0-9._+-]{1,40}$")
log = logging.getLogger("agent")


class Failed(Exception):
    """Reported to the dashboard as the reason."""


def read_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return default


def slug(v) -> str:
    if not isinstance(v, str) or not SLUG.match(v):
        raise Failed("Nome inválido")
    return v


def netbird_ip() -> str | None:
    """This machine's address inside NetBird."""
    if os.environ.get("AGENT_NETBIRD_IP"):              # tests only
        return os.environ["AGENT_NETBIRD_IP"]
    s, found = socket.socket(socket.AF_INET, socket.SOCK_DGRAM), None
    with s:
        for _, name in socket.if_nameindex():
            try:
                ip = socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", name.encode()[:15]))[20:24])
            except OSError:
                continue
            if ipaddress.ip_address(ip) in NETBIRD_NET and (name.startswith("wt") or not found):
                found = ip
    return found


# ---------------------------------------------------------------- Home Assistant
class HomeAssistant:
    """Supervisor API, Core API and one Core WebSocket."""

    def __init__(self):
        self.http: aiohttp.ClientSession | None = None
        self.ws, self.n, self.waiting, self.topics = None, 0, {}, {}
        self.ready = asyncio.Event()
        self.on_event = lambda e: None

    async def sup(self, method: str, path: str, body=None, timeout: float = 60):
        async with self.http.request(method, SUP + path, json=body, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            data = await r.json(content_type=None) if "json" in r.headers.get("content-type", "") else {}
            if r.status >= 400 or data.get("result") == "error":
                raise Failed(str(data.get("message") or f"Supervisor: {r.status}")[:300])
            return data.get("data", data)

    async def core(self, method: str, path: str, body=None, timeout: float = 60):
        async with self.http.request(method, f"{SUP}/core/api/{path}", json=body, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            text = await r.text()
            try:
                data = json.loads(text)
            except ValueError:
                data = {}
            if r.status >= 400:
                raise Failed(str(data.get("message") if isinstance(data, dict) and data.get("message") else f"Home Assistant: {r.status}")[:400])
            return data

    async def call(self, kind: str, timeout: float = 30, **kw):
        if not self.ready.is_set():
            raise Failed("O Home Assistant ainda está a arrancar")
        self.n += 1
        n, fut = self.n, asyncio.get_running_loop().create_future()
        self.waiting[n] = fut
        try:
            await self.ws.send_json({"id": n, "type": kind, **kw})
            return await asyncio.wait_for(fut, timeout)
        except (ConnectionError, aiohttp.ClientError, TimeoutError) as e:
            raise Failed("O Home Assistant não respondeu") from e
        finally:
            self.waiting.pop(n, None)

    async def subscribe(self, kind: str, handler, **kw):
        self.topics[self.n + 1] = handler
        await self.call(kind, **kw)

    async def run(self, on_ready):
        """Keep the WebSocket open for ever."""
        while True:
            try:
                async with self.http.ws_connect(SUP + "/core/websocket", heartbeat=30, max_msg_size=64 * 1024 * 1024) as ws:
                    self.ws, self.n, self.topics = ws, 0, {}
                    await ws.receive_json(timeout=15)
                    await ws.send_json({"type": "auth", "access_token": TOKEN})
                    if (await ws.receive_json(timeout=15)).get("type") != "auth_ok":
                        raise Failed("Acesso recusado pelo Home Assistant")
                    self.ready.set()
                    setup = asyncio.create_task(on_ready())
                    try:
                        async for m in ws:
                            if m.type != aiohttp.WSMsgType.TEXT:
                                continue
                            for d in (lambda x: x if isinstance(x, list) else [x])(m.json()):
                                fut = self.waiting.get(d.get("id"))
                                if d["type"] == "event" and d["id"] in self.topics:
                                    self.topics[d["id"]](d["event"])
                                elif d["type"] == "result" and fut and not fut.done():
                                    if d["success"]:
                                        fut.set_result(d["result"])
                                    else:
                                        fut.set_exception(Failed(str(d["error"].get("message"))[:300]))
                    finally:
                        setup.cancel()
            except (aiohttp.ClientError, OSError, TimeoutError, Failed, ValueError, TypeError, KeyError) as e:
                log.info("Home Assistant not reachable: %s", type(e).__name__)
            self.ready.clear()
            for f in self.waiting.values():
                if not f.done():
                    f.set_exception(Failed("O Home Assistant reiniciou"))
            await asyncio.sleep(5)


# ---------------------------------------------------------------- doors that open for a limited time
class Door:
    """Listens on the NetBird address only, for listed computers only, until a set time."""

    def __init__(self, name: str, port: int, on_close):
        self.name, self.port, self.on_close = name, port, on_close
        self.server, self.end, self.ips, self.links, self.timer = None, 0.0, set(), set(), None

    @property
    def is_open(self) -> bool:
        return bool(self.server) and time.time() < self.end

    async def open(self, end: float, ips: list[str], target_port: int):
        await self.close()
        host = netbird_ip()
        if not host:
            raise Failed("O NetBird não está ligado neste servidor")
        self.ips = {str(ipaddress.ip_address(i)) for i in ips}
        if not self.ips:
            raise Failed("Nenhum computador autorizado")
        self.end, self.target = end, target_port
        self.server = await asyncio.start_server(self._link, host, self.port)
        self.timer = asyncio.create_task(self._expire())
        log.info("%s opened on %s:%s until %s", self.name, host, self.port, time.strftime("%H:%M:%S", time.localtime(end)))

    async def _expire(self):
        await asyncio.sleep(max(0, self.end - time.time()))
        self.timer = None
        await self.close()
        await self.on_close()

    async def close(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.server:
            self.server.close()
            self.server = None
            log.info("%s closed", self.name)
        for w in list(self.links):
            w.transport.abort()
        self.links.clear()
        self.end = 0.0

    async def _link(self, r: asyncio.StreamReader, w: asyncio.StreamWriter):
        peer = (w.get_extra_info("peername") or ("",))[0]
        if peer not in self.ips or not self.is_open:
            log.warning("%s: refused %s", self.name, peer)
            w.transport.abort()
            return
        out = None
        try:
            r2, out = await asyncio.wait_for(asyncio.open_connection(HA_HOST, self.target), 10)
            self.links |= {w, out}

            async def pump(a, b):
                try:
                    while data := await a.read(65536):
                        b.write(data)
                        await b.drain()
                except (ConnectionError, OSError):
                    pass
                finally:
                    b.close()
            await asyncio.gather(pump(r, out), pump(r2, w))
        except (OSError, TimeoutError):
            pass
        finally:
            for x in (w, out):
                if x:
                    self.links.discard(x)
                    x.close()


# ---------------------------------------------------------------- agent
class Agent:
    def __init__(self):
        self.opt = {"pairing_code": "", "zigbee2mqtt_topic": "zigbee2mqtt", "notify_services": [], "keep_ha_mcp_off": True, **read_json(DATA / "options.json", {})}
        self.state = read_json(DATA / "agent.json", {})
        self.ha = HomeAssistant()
        self.ws = None
        self.linked = False
        self.results: dict[str, dict] = {}          # command id -> stored answer
        self.running: dict[str, asyncio.Task] = {}
        self.pending: dict[str, dict] = {}          # questions waiting for the client
        self.screen_q: dict | None = None
        self.screen = Door("Screen access", SCREEN_PORT, self._screen_expired)
        self.mcp = Door("HA-MCP", MCP_PORT, self._mcp_expired)
        self.csrf = secrets.token_urlsafe(24)
        self.me, self.cpu_last, self.sent = None, None, {}
        self.z = {"state": "unknown", "ch": None, "devs": {}, "last": {}, "avail": {}}
        self.auto_lock = asyncio.Lock()
        self.kick_autos, self.kick_status = asyncio.Event(), asyncio.Event()
        self.editable: dict[str, tuple[str, bool]] = {}

    def save(self):
        tmp = DATA / "agent.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.state, f)
        tmp.rename(DATA / "agent.json")

    # ---------- pairing ----------
    async def pair(self):
        line = "".join(str(self.opt["pairing_code"]).split())
        used = hashlib.sha256(line.encode()).hexdigest()
        if not line or self.state.get("line") == used:
            return
        m = PAIR.match(line)
        if not m:
            log.error("The connection code is not complete. Copy the full line from HA Manager.")
            return
        url = f"https://{m['host']}"
        while True:
            try:
                blind = ssl.create_default_context()
                blind.check_hostname, blind.verify_mode = False, ssl.CERT_NONE
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
                    async with s.get(url + "/agent/ca.crt", ssl=blind) as r:
                        ca = await r.text()
                    if hashlib.sha256(ssl.PEM_cert_to_DER_cert(ca)).hexdigest() != m["fp"]:
                        log.error("The server's certificate is not the expected one. Pairing refused.")
                        return
                    key = Ed25519PrivateKey.generate()
                    pub = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
                    async with s.post(url + "/agent/pair", json={"code": m["code"], "pub": base64.b64encode(pub).decode()}, ssl=ssl.create_default_context(cadata=ca)) as r:
                        if r.status != 200:
                            log.error("Pairing refused: %s", (await r.text())[:200])
                            return
                        client = (await r.json())["client"]
                raw = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
                self.state = {"line": used, "url": url, "fp": m["fp"], "ca": ca, "client": client, "key": base64.b64encode(raw).decode()}
                self.save()
                log.info("Paired as %s", client)
                return
            except (aiohttp.ClientError, OSError, TimeoutError, ValueError) as e:
                log.warning("Server not reachable, is NetBird connected? %s. Trying again.", type(e).__name__)
                await asyncio.sleep(15)

    # ---------- connection to the dashboard ----------
    async def link(self):
        delay = 2
        while True:
            if not self.state.get("client"):
                await asyncio.sleep(5)
                continue
            try:
                ctx = ssl.create_default_context(cadata=self.state["ca"])
                async with self.http.ws_connect(self.state["url"].replace("https", "wss", 1) + "/agent/ws", ssl=ctx, heartbeat=30, max_msg_size=32 * 1024 * 1024) as ws:
                    nonce = (await ws.receive_json(timeout=15))["nonce"]
                    key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(self.state["key"]))
                    sig = key.sign(f"ncha-v1|{nonce}|{self.state['client']}|{self.state['fp']}".encode())
                    await ws.send_json({"client": self.state["client"], "sig": base64.b64encode(sig).decode()})
                    if "welcome" not in await ws.receive_json(timeout=15):
                        raise ValueError("refused")
                    log.info("Connected to HA Manager")
                    self.ws, self.linked, self.sent, delay = ws, True, {}, 2
                    self.kick_status.set()
                    self.kick_autos.set()
                    async for m in ws:
                        if m.type == aiohttp.WSMsgType.TEXT:
                            self.command(m.json())
            except (aiohttp.ClientError, OSError, TimeoutError, ValueError, KeyError, TypeError) as e:
                log.warning("No connection to HA Manager (%s)", type(e).__name__)
            self.ws, self.linked = None, False
            await asyncio.sleep(delay + secrets.randbelow(3))
            delay = min(delay * 2, 60)

    async def push(self, kind: str, data, only_changes: bool = False) -> bool:
        if not self.ws:
            return False
        if only_changes:
            h = hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()
            if self.sent.get(kind) == h:
                return True
        try:
            await self.ws.send_str(json.dumps({"push": kind, "data": data}, default=str))
        except (ConnectionError, aiohttp.ClientError):
            return False
        if only_changes:
            self.sent[kind] = h
        return True

    def command(self, msg: dict):
        cid, cmd = str(msg.get("id")), msg.get("cmd")
        if cid in self.results:
            asyncio.create_task(self._reply(self.results[cid]))
        elif cid in self.running:
            return                                      # still working: the answer goes out when it ends
        elif msg.get("again"):
            self._store(cid, {"id": cid, "ok": True, "result": {"lost": True}})
            asyncio.create_task(self._reply(self.results[cid]))
        else:
            self.running[cid] = asyncio.create_task(self._do(cid, cmd, msg.get("args") or {}))

    def _store(self, cid: str, answer: dict):
        self.results[cid] = answer
        while len(self.results) > 100:
            self.results.pop(next(iter(self.results)))

    async def _do(self, cid: str, cmd: str, args: dict):
        fn = COMMANDS.get(cmd)
        try:
            if not fn:
                log.warning("Refused unknown command %r", cmd)
                raise Failed("Comando não permitido")
            ans = {"id": cid, "ok": True, "result": await fn(self, args)}
        except Failed as e:
            ans = {"id": cid, "ok": False, "error": str(e)}
        except (aiohttp.ClientError, OSError, TimeoutError) as e:
            ans = {"id": cid, "ok": False, "error": f"Sem resposta do sistema ({type(e).__name__})"}
        except Exception as e:
            log.exception("Command %s failed", cmd)
            ans = {"id": cid, "ok": False, "error": f"Erro no agente ({type(e).__name__})"}
        self._store(cid, ans)
        self.running.pop(cid, None)
        await self._reply(ans)

    async def _reply(self, ans: dict):
        try:
            if self.ws:
                await self.ws.send_str(json.dumps(ans, default=str))
        except (ConnectionError, aiohttp.ClientError):
            pass                                        # the dashboard asks for this id again

    # ---------- commands: backups ----------
    async def job(self, r: dict, timeout: float = 3 * 3600) -> dict:
        """Wait for a Supervisor background job."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                j = await self.ha.sup("GET", f"/jobs/{slug(r['job_id'])}")
                if j.get("done"):
                    if j.get("errors"):
                        raise Failed("; ".join(str(e.get("message")) for e in j["errors"])[:300])
                    return j
            except (aiohttp.ClientError, OSError, TimeoutError):
                pass
            await asyncio.sleep(3)
        raise Failed("O trabalho demorou demasiado")

    async def backup_create(self, a):
        host = await self.ha.sup("GET", "/host/info")
        used = [b.get("size", 0) for b in (await self.ha.sup("GET", "/backups"))["backups"]]
        need = max(1.0, max(used, default=0) / 1024 * 1.3)
        if float(host.get("disk_free") or 0) < need:
            raise Failed(f"Espaço insuficiente no servidor: livres {host.get('disk_free')} GB, precisos {need:.1f} GB")
        r = await self.ha.sup("POST", "/backups/new/full", {"name": str(a["name"])[:80], "password": str(a["password"]), "background": True}, 600)
        s = r.get("slug") or (await self.job(r)).get("reference")
        if not s:
            raise Failed("O Supervisor não devolveu a cópia")
        i = await self.ha.sup("GET", f"/backups/{slug(s)}/info")
        return {"slug": s, "size": i.get("size_bytes") or int(float(i.get("size", 0)) * 1048576)}

    async def backup_upload(self, a):
        path, sha = str(a["path"]), hashlib.sha256()
        if not path.startswith("/agent/files/"):
            raise Failed("Destino inválido")
        long = aiohttp.ClientTimeout(total=None, sock_read=600, sock_connect=30)
        async with self.ha.http.get(f"{SUP}/backups/{slug(a['slug'])}/download", timeout=long) as src:
            if src.status != 200:
                raise Failed("A cópia já não existe no servidor")

            async def body():
                async for chunk in src.content.iter_chunked(262144):
                    sha.update(chunk)
                    yield chunk
            async with self.http.put(self.state["url"] + path, data=body(), ssl=ssl.create_default_context(cadata=self.state["ca"]), timeout=long) as r:
                if r.status != 200:
                    raise Failed(f"O VPS recusou o ficheiro ({r.status})")
        return {"sha256": sha.hexdigest()}

    async def backup_fetch(self, a):
        path, sha, tmp = str(a["path"]), hashlib.sha256(), DATA / "fetch.tar"
        if not path.startswith("/agent/files/"):
            raise Failed("Origem inválida")
        long = aiohttp.ClientTimeout(total=None, sock_read=600, sock_connect=30)
        try:
            async with self.http.get(self.state["url"] + path, ssl=ssl.create_default_context(cadata=self.state["ca"]), timeout=long) as r:
                if r.status != 200:
                    raise Failed("O VPS não enviou o ficheiro")
                with tmp.open("wb") as f:
                    async for chunk in r.content.iter_chunked(262144):
                        sha.update(chunk)
                        f.write(chunk)
            if sha.hexdigest() != a.get("sha256"):
                raise Failed("O ficheiro chegou danificado")
            with tmp.open("rb") as f:
                form = aiohttp.FormData()
                form.add_field("file", f, filename="backup.tar", content_type="application/x-tar")
                async with self.ha.http.post(f"{SUP}/backups/new/upload", data=form, timeout=long) as r:
                    d = await r.json(content_type=None)
                    if r.status != 200 or d.get("result") != "ok":
                        raise Failed(str(d.get("message"))[:300])
                    return {"slug": d["data"]["slug"]}
        finally:
            tmp.unlink(missing_ok=True)

    async def backup_delete(self, a):
        s = slug(a["slug"])
        if any(b["slug"] == s for b in (await self.ha.sup("GET", "/backups"))["backups"]):
            await self.ha.sup("DELETE", f"/backups/{s}", timeout=120)
        return {}

    async def backup_restore(self, a):
        body = {"password": str(a["password"]), "background": True}
        kind = "full" if a.get("full") else "partial"
        if kind == "partial":
            body |= {"homeassistant": bool(a.get("core")), "addons": [slug(s) for s in a.get("apps", [])]}
        r = await self.ha.sup("POST", f"/backups/{slug(a['slug'])}/restore/{kind}", body, 600)
        if r.get("job_id"):
            await self.job(r)
        return {}

    # ---------- commands: updates ----------
    async def update(self, a):
        k, v = a.get("k"), str(a.get("version", ""))
        if not VERSION_RX.match(v):
            raise Failed("Versão inválida")
        hour = 3600
        if k == "core":
            await self.ha.sup("POST", "/core/update", {"version": v, "backup": False}, hour)
        elif k in ("os", "sup"):
            try:
                await self.ha.sup("POST", "/os/update" if k == "os" else "/supervisor/update", {"version": v}, hour)
            except (aiohttp.ClientError, OSError):
                pass                                    # expected: the machine or the Supervisor restarts
        elif k in ("z2m", "mcp", "apps"):
            await self.ha.sup("POST", f"/store/addons/{slug(a['slug'])}/update", {"backup": False}, hour)
        elif k == "hacs":
            e = str(a.get("entity", ""))
            if not re.fullmatch(r"update\.[a-z0-9_]+", e) or not any(h["entity"] == e for h in await self.hacs()):
                raise Failed("Componente HACS desconhecido")
            await self.ha.call("call_service", 1200, domain="update", service="install", target={"entity_id": e})
        else:
            raise Failed("Componente desconhecido")
        self.kick_status.set()
        return {}

    async def version(self, a):
        k = a.get("k")
        if k in ("core", "os"):
            d = await self.ha.sup("GET", f"/{k}/info")
            if d.get("version_pending"):
                raise Failed("Actualização por activar")
            return d["version"]
        if k == "sup":
            return (await self.ha.sup("GET", "/supervisor/info"))["version"]
        return (await self.ha.sup("GET", f"/addons/{slug(a['slug'])}/info"))["version"]

    async def core_restart(self, a):
        await self.ha.sup("POST", "/core/restart", {}, 1200)
        return {}

    async def health(self, a):
        try:
            core = "running" if (await self.ha.core("GET", "config", timeout=20)).get("state") == "RUNNING" else "starting"
        except (Failed, aiohttp.ClientError, OSError, TimeoutError):
            return {"core": "down"}
        try:
            autos = [s for s in await self.ha.call("get_states") if s["entity_id"].startswith("automation.")]
        except Failed:
            return {"core": "starting"}
        return {"core": core, "z2m": self.z["state"], "autos": len(autos), "bad": sum(s["state"] == "unavailable" for s in autos)}

    # ---------- commands: automations ----------
    async def automation_save(self, a):
        i, conf = str(a["id"]), a["config"]
        if not re.fullmatch(r"[\w-]{1,120}", i) or not isinstance(conf, dict):
            raise Failed("Automação inválida")
        async with self.auto_lock:
            await self.ha.core("POST", f"config/automation/config/{i}", conf)
            ent = None
            for _ in range(20):
                await asyncio.sleep(0.5)
                ent = next((s["entity_id"] for s in await self.ha.call("get_states") if s["entity_id"].startswith("automation.") and s["attributes"].get("id") == i), None)
                if ent:
                    break
        self.kick_autos.set()
        return {"entity_id": ent}

    async def automation_delete(self, a):
        i = str(a["id"])
        if not re.fullmatch(r"[\w-]{1,120}", i):
            raise Failed("Automação inválida")
        async with self.auto_lock:
            await self.ha.core("DELETE", f"config/automation/config/{i}")
        self.kick_autos.set()
        return {}

    async def automation_toggle(self, a):
        e = str(a["entity_id"])
        if not re.fullmatch(r"automation\.[a-z0-9_]+", e):
            raise Failed("Automação inválida")
        await self.ha.call("call_service", domain="automation", service="turn_on" if a.get("on") else "turn_off", target={"entity_id": e})
        self.kick_autos.set()
        return {}

    async def refresh(self, a):
        autos = await self.collect_autos()
        if autos is None:
            raise Failed("O Home Assistant ainda está a arrancar")
        return {"autos": autos}

    # ---------- commands: Zigbee ----------
    async def firmware(self, a):
        d = str(a["id"])
        if d not in self.z["devs"]:
            raise Failed("Dispositivo desconhecido")
        if any((self.z["last"].get(n, {}).get("update") or {}).get("state") == "updating" for n in self.z["devs"]):
            raise Failed("Já há um dispositivo a actualizar. Um de cada vez.")
        await self.ha.call("call_service", domain="mqtt", service="publish",
                           service_data={"topic": f"{self.opt['zigbee2mqtt_topic']}/bridge/request/device/ota_update/update", "payload": json.dumps({"id": d})})
        return {}

    # ---------- commands: HA-MCP ----------
    async def mcp_app(self) -> dict | None:
        for x in (await self.ha.sup("GET", "/addons"))["addons"]:
            if x["slug"].endswith("_ha_mcp") or x["slug"] == "ha_mcp":
                return x
        return None

    async def mcp_on(self, a):
        minutes = int(a["minutes"])
        if not 1 <= minutes <= 120:
            raise Failed("Duração inválida")
        x = await self.mcp_app()
        if not x:
            raise Failed("O HA-MCP não está instalado")
        end = time.time() + minutes * 60
        self.state["mcp_end"] = end
        self.save()
        try:
            await self.ha.sup("POST", f"/addons/{x['slug']}/options", {"boot": "manual", "watchdog": False})
            if x.get("state") != "started":
                await self.ha.sup("POST", f"/addons/{x['slug']}/start", {}, 300)
            await self.mcp.open(end, a["ips"], HA_MCP_PORT)
        except BaseException:
            await self.mcp_off({})
            raise
        self.kick_status.set()
        return {}

    async def mcp_off(self, a):
        await self.mcp.close()
        self.state.pop("mcp_end", None)
        self.save()
        x = await self.mcp_app()
        if x and x.get("state") == "started":
            await self.ha.sup("POST", f"/addons/{x['slug']}/stop", {}, 120)
        self.kick_status.set()
        return {}

    async def _mcp_expired(self):
        for _ in range(20):
            try:
                await self.mcp_off({})
                return
            except (Failed, aiohttp.ClientError, OSError, TimeoutError):
                await asyncio.sleep(15)

    # ---------- commands: questions to the client ----------
    async def consent(self, a):
        q = {"id": str(a["id"]), "kind": a.get("kind"), "why": str(a.get("why", ""))[:120], "minutes": int(a["minutes"]), "ip": str(a.get("ip", "")), "at": time.time()}
        if q["kind"] not in ("screen", "early", "session", "test") or not 1 <= q["minutes"] <= 120:
            raise Failed("Pedido inválido")
        if q["kind"] == "screen" and not netbird_ip():
            raise Failed("O NetBird não está ligado neste servidor")
        self.pending[q["id"]] = q
        text = 'Abra "NC Inovar" no menu lateral para aceitar ou recusar.'
        title = {"screen": "A NC Inovar pede acesso ao seu ecrã", "early": "A NC Inovar pede para actualizar agora", "session": "A NC Inovar pede para trabalhar agora", "test": "Pedido de teste da NC Inovar"}[q["kind"]]
        await self._tell("persistent_notification", "create", {"notification_id": f"ncinovar_{q['id'][:8]}", "title": title, "message": f"{q['why']}\n\n{text}"})
        for n in self.opt["notify_services"]:
            await self._tell("notify", n.split(".", 1)[1], {"title": title, "message": f"{q['why']}. {text}"})
        return {}

    async def _tell(self, domain: str, service: str, data: dict):
        try:
            await self.ha.call("call_service", domain=domain, service=service, service_data=data)
        except Failed as e:
            log.warning("Notification %s.%s failed: %s", domain, service, e)

    async def answer(self, qid: str, ok: bool, who: str):
        q = self.pending.pop(qid, None)
        if not q:
            return
        await self._tell("persistent_notification", "dismiss", {"notification_id": f"ncinovar_{qid[:8]}"})
        if ok and q["kind"] == "screen":
            info = await self.ha.sup("GET", "/core/info")
            q["end"] = time.time() + q["minutes"] * 60
            try:
                await self.screen.open(q["end"], [q["ip"]], int(info.get("port") or 8123))
            except (Failed, OSError, ValueError) as e:
                log.error("Screen access could not open: %s", e)
                await self._outbox({"id": qid, "state": "no", "who": who})
                return
            self.screen_q = q
        await self._outbox({"id": qid, "state": "ok" if ok else "no", "who": who})

    async def _outbox(self, item: dict):
        """Answers are kept until the dashboard gets them."""
        if not await self.push("consent", item):
            self.state.setdefault("outbox", []).append(item)
            self.save()

    async def end_screen(self, who: str | None):
        q, self.screen_q = self.screen_q, None
        await self.screen.close()
        if q and who:
            await self._outbox({"id": q["id"], "state": "ended", "who": who})

    async def _screen_expired(self):
        await self.end_screen("Relógio")

    async def consent_end(self, a):
        qid = str(a["id"])
        if self.pending.pop(qid, None):
            await self._tell("persistent_notification", "dismiss", {"notification_id": f"ncinovar_{qid[:8]}"})
        if self.screen_q and self.screen_q["id"] == qid:
            await self.end_screen(None)
        return {}

    # ---------- what is sent to the dashboard ----------
    def machine(self) -> dict:
        out = {"cpu": 0.0, "ram": 0.0, "temp": None, "up": 0}
        try:
            f = [int(x) for x in Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:9]]
            idle, total = f[3] + f[4], sum(f)
            if self.cpu_last and total > self.cpu_last[1]:
                out["cpu"] = round(100 * (1 - (idle - self.cpu_last[0]) / (total - self.cpu_last[1])), 1)
            self.cpu_last = (idle, total)
            m = {l.split(":")[0]: int(l.split()[1]) for l in Path("/proc/meminfo").read_text().splitlines() if ":" in l}
            out["ram"] = round(100 * (1 - m["MemAvailable"] / m["MemTotal"]), 1)
            out["up"] = int(float(Path("/proc/uptime").read_text().split()[0]))
            t = [int(p.read_text()) / 1000 for p in Path("/sys/class/thermal").glob("thermal_zone*/temp")]
            out["temp"] = round(max(x for x in t if 0 < x < 130)) if any(0 < x < 130 for x in t) else None
        except (OSError, ValueError, KeyError, IndexError):
            pass
        return out

    async def hacs(self) -> list[dict]:
        ents = {e["entity_id"] for e in await self.ha.call("config/entity_registry/list") if e.get("platform") == "hacs" and e["entity_id"].startswith("update.")}
        return [{"entity": s["entity_id"], "name": s["attributes"].get("title") or s["attributes"].get("friendly_name"), "from": s["attributes"].get("installed_version"), "to": s["attributes"].get("latest_version")}
                for s in await self.ha.call("get_states") if s["entity_id"] in ents and s["state"] == "on"]

    async def status(self) -> dict:
        s, v = self.ha.sup, {}
        core, osi, sup, host, apps = await asyncio.gather(s("GET", "/core/info"), s("GET", "/os/info"), s("GET", "/supervisor/info"), s("GET", "/host/info"), s("GET", "/addons"))
        if not self.me:
            self.me = (await s("GET", "/addons/self/info")).get("slug")
        pair = lambda d: {"v": d.get("version"), "latest": d.get("version_latest") or d.get("version")}
        v["core"], v["sup"] = pair(core), pair(sup)
        if osi.get("version"):
            v["os"] = pair(osi)
        other = []
        for a in apps["addons"]:
            k = "z2m" if a["slug"].endswith(("_zigbee2mqtt", "_zigbee2mqtt_edge")) else "mcp" if a["slug"].endswith("_ha_mcp") or a["slug"] == "ha_mcp" else None
            if k:
                v[k] = {**pair(a), "slug": a["slug"], "state": a.get("state")}
            elif a.get("update_available") and a["slug"] != self.me:
                other.append({"slug": a["slug"], "name": a["name"], "from": a["version"], "to": a["version_latest"]})
        try:
            hacs = await self.hacs()
        except Failed:
            hacs = []
        total, used = float(host.get("disk_total") or 0), float(host.get("disk_used") or 0)
        return {**self.machine(), "v": v, "apps": other, "hacs": hacs, "disk": round(100 * used / total, 1) if total else 0, "disk_total": total,
                "z2m_state": self.z["state"], "ch": self.z["ch"], "agent": VERSION, "ip": netbird_ip(), "mcp_on": self.mcp.is_open, "screen_on": self.screen.is_open}

    async def collect_autos(self) -> list[dict] | None:
        """All automations as stored, with the ones kept in separate YAML files marked view-only."""
        async with self.auto_lock:
            try:
                if (await self.ha.core("GET", "config", timeout=20)).get("state") != "RUNNING":
                    return None
                states = [s for s in await self.ha.call("get_states") if s["entity_id"].startswith("automation.")]
                out = []
                for s in states:
                    i = s["attributes"].get("id")
                    if s["state"] == "unavailable" and s["attributes"].get("restored"):
                        continue                        # leftover of a deleted automation
                    conf = (await self.ha.call("automation/config", entity_id=s["entity_id"]))["config"]
                    if not conf:
                        continue
                    h = json.dumps(conf, sort_keys=True, default=str)
                    if not i:
                        edit = False
                    elif self.editable.get(i, ("",))[0] == h:
                        edit = self.editable[i][1]
                    else:
                        try:
                            await self.ha.core("GET", f"config/automation/config/{i}")
                            edit = True
                        except Failed:
                            edit = False
                        self.editable[i] = (h, edit)
                    out.append({"id": i, "entity_id": s["entity_id"], "config": conf, "on": s["state"] != "off", "last": s["attributes"].get("last_triggered"), "editable": edit})
                return out
            except (Failed, aiohttp.ClientError, OSError, TimeoutError):
                return None

    async def collect_ents(self) -> dict:
        reg = await self.ha.call("config/entity_registry/list")
        ids = {s["entity_id"] for s in await self.ha.call("get_states")} | {e["entity_id"] for e in reg if not e.get("disabled_by")}
        return {"e": sorted(ids), "a": [{"id": a["area_id"], "name": a["name"]} for a in await self.ha.call("config/area_registry/list")]}

    # ---------- Zigbee2MQTT ----------
    def on_mqtt(self, e: dict):
        base = self.opt["zigbee2mqtt_topic"].rstrip("/") + "/"
        topic = e["topic"].removeprefix(base)
        try:
            data = json.loads(e["payload"]) if e["payload"] else None
        except ValueError:
            data = e["payload"]
        z = self.z
        if topic == "bridge/state":
            z["state"] = data.get("state") if isinstance(data, dict) else str(data)
        elif topic == "bridge/info" and isinstance(data, dict):
            z["ch"] = (data.get("network") or {}).get("channel")
        elif topic == "bridge/devices" and isinstance(data, list):
            z["devs"] = {d["friendly_name"]: d for d in data if d.get("type") != "Coordinator" and d.get("friendly_name")}
        elif topic.endswith("/availability"):
            z["avail"][topic[:-13]] = data.get("state") if isinstance(data, dict) else data
        elif topic in z["devs"] and isinstance(data, dict):
            z["last"][topic] = {**z["last"].get(topic, {}), **{k: data[k] for k in ("linkquality", "battery", "last_seen", "update") if k in data}, **({} if e.get("retain") else {"_at": time.time()})}

    def devices(self) -> list[dict]:
        out = []
        for n, d in self.z["devs"].items():
            s, up = self.z["last"].get(n, {}), None
            seen = s.get("last_seen")
            if isinstance(seen, str):
                try:
                    seen = time.mktime(time.strptime(seen[:19], "%Y-%m-%dT%H:%M:%S")) if not seen.endswith("Z") else calendar.timegm(time.strptime(seen[:19], "%Y-%m-%dT%H:%M:%S"))
                except ValueError:
                    seen = None
            elif isinstance(seen, (int, float)):
                seen /= 1000
            seen = seen or s.get("_at")
            up = s.get("update") or {}
            av = self.z["avail"].get(n)
            battery = "Battery" in str(d.get("power_source"))
            desc = (d.get("definition") or {}).get("description") or d.get("model_id") or "Zigbee"
            out.append({"id": n, "n": n, "type": [desc, desc], "lqi": s.get("linkquality"), "bat": round(s["battery"]) if battery and isinstance(s.get("battery"), (int, float)) else None, "mains": not battery,
                        "seen": int(seen * 1000) if seen else None, "fw": up.get("state") == "available", "fwp": up.get("progress", 0) if up.get("state") == "updating" else None,
                        "off": av == "offline" if av else bool(seen and time.time() - seen > 26 * 3600)})
        return out

    # ---------- loops ----------
    async def on_ready(self):
        """After every Home Assistant start."""
        self.z["state"] = "unknown"
        for ev in ("automation_reloaded", "homeassistant_started"):
            await self.ha.subscribe("subscribe_events", lambda e: self.kick_autos.set(), event_type=ev)
        await self.ha.subscribe("subscribe_events", lambda e: self.kick_autos.set() if str((e.get("data") or {}).get("entity_id", "")).startswith("automation.") else None, event_type="entity_registry_updated")
        self.kick_autos.set()
        self.kick_status.set()
        while True:
            try:
                await self.ha.subscribe("mqtt/subscribe", self.on_mqtt, topic=self.opt["zigbee2mqtt_topic"].rstrip("/") + "/#")
                return
            except Failed:
                await asyncio.sleep(20)                 # MQTT not ready yet

    async def wait(self, ev: asyncio.Event, seconds: float):
        try:
            await asyncio.wait_for(ev.wait(), seconds)
        except TimeoutError:
            pass
        ev.clear()

    async def loop_status(self):
        n = 0
        while True:
            if self.linked:
                try:
                    for item in self.state.pop("outbox", []):
                        await self._outbox(item)
                    await self.push("status", await self.status())
                    await self.push("devs", self.devices(), True)
                    if n % 5 == 0 or "ents" not in self.sent:
                        await self.push("ents", await self.collect_ents(), True)
                    n += 1
                except (Failed, aiohttp.ClientError, OSError, TimeoutError) as e:
                    log.info("Status not complete: %s", e)
            busy = any(d.get("fwp") is not None for d in self.devices())
            await self.wait(self.kick_status, 10 if busy else STATUS_EVERY)

    async def loop_autos(self):
        while True:
            await self.wait(self.kick_autos, STATUS_EVERY)
            await asyncio.sleep(1)                      # let a burst of changes finish
            self.kick_autos.clear()
            if self.linked and self.ha.ready.is_set():
                autos = await self.collect_autos()
                if autos is not None:
                    await self.push("autos", autos, True)

    async def loop_guard(self):
        """HA-MCP must be off unless a session is running, also after a power cut."""
        while True:
            try:
                if self.opt["keep_ha_mcp_off"] and not self.mcp.is_open and not any(t for t in self.running.values() if not t.done()):
                    x = await self.mcp_app()
                    if x and x.get("state") == "started":
                        log.warning("HA-MCP was on without a session: switching it off")
                        await self.mcp_off({})
                for q in [q for q in self.pending.values() if time.time() - q["at"] > 24 * 3600]:
                    self.pending.pop(q["id"], None)
            except (Failed, aiohttp.ClientError, OSError, TimeoutError):
                pass
            await asyncio.sleep(max(5, STATUS_EVERY))

    # ---------- page for the client ----------
    async def web(self):
        @web.middleware
        async def only_ingress(req, handler):
            if req.remote != INGRESS_PEER:
                raise web.HTTPForbidden()
            return await handler(req)

        async def show(req):
            body = page(req.headers.get("Accept-Language", "pt"), self.csrf, list(self.pending.values()), self.screen_q if self.screen.is_open else None, self.mcp.end if self.mcp.is_open else None, self.linked, bool(self.state.get("client")))
            return web.Response(text=body, content_type="text/html", headers={"Cache-Control": "no-store", "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'"})

        async def reply(req):
            f = await req.post()
            if not secrets.compare_digest(str(f.get("csrf", "")), self.csrf):
                raise web.HTTPForbidden()
            who = (req.headers.get("X-Remote-User-Display-Name") or req.headers.get("X-Remote-User-Name") or "Cliente")[:60]
            qid, a = str(f.get("id")), f.get("answer")
            if a == "end" and self.screen_q and self.screen_q["id"] == qid:
                await self.end_screen(who)
            elif a in ("ok", "no"):
                await self.answer(qid, a == "ok", who)
            raise web.HTTPSeeOther("./")

        app = web.Application(middlewares=[only_ingress])
        app.add_routes([web.get("/", show), web.post("/answer", reply)])
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        port = int(os.environ.get("AGENT_WEB_PORT") or 0)
        while not port:
            try:
                port = int((await self.ha.sup("GET", "/addons/self/info")).get("ingress_port") or 0)
            except (Failed, aiohttp.ClientError, OSError, TimeoutError):
                pass
            if not port:
                await asyncio.sleep(5)
        await web.TCPSite(runner, "0.0.0.0", port).start()

    async def main(self):
        log.info("NC Inovar Agente %s", VERSION)
        async with aiohttp.ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as sup, aiohttp.ClientSession() as self.http:
            self.ha.http = sup
            self.state.pop("mcp_end", None)             # a session never survives a restart
            await asyncio.gather(self.web(), self.pair(), self.link(), self.ha.run(self.on_ready), self.loop_status(), self.loop_autos(), self.loop_guard())


COMMANDS = {n: getattr(Agent, n) for n in (
    "backup_create", "backup_upload", "backup_fetch", "backup_delete", "backup_restore", "update", "version", "core_restart", "health",
    "automation_save", "automation_delete", "automation_toggle", "refresh", "firmware", "mcp_on", "mcp_off", "consent", "consent_end")}

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S", stream=sys.stdout)
    asyncio.run(Agent().main())
