"""Stellar Relay. Standalone Linux user service, Python 3.10+, no Qt or third-party dependencies."""
import asyncio
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time

NETWORKS = tuple(map(ipaddress.ip_network, ("100.64.0.0/10", "fd7a:115c:a1e0::/48")))


def address(value):
    ip = ipaddress.ip_address(value)
    if not isinstance(value, str) or "%" in value or not any(ip in net for net in NETWORKS):
        raise ValueError("Expected a Tailscale IP")
    return str(ip)


def check(config):
    port = config["port"]
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("Invalid sharing port")
    ips = [address(config[k]) for k in ("listen", "phone", "desktop")]
    if len(set(ips)) != 3 or len({":" in ip for ip in ips}) != 1:
        raise ValueError("Use three different Tailscale addresses of the same IP version")
    if not all(config[k] == address(config[k]) for k in ("listen", "phone", "desktop")):
        raise ValueError("Use canonical IP addresses")


def atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            if path.name != "status.json":
                os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


class Forwarder:
    def __init__(self, config, stats):
        self.config = config
        self.stats = stats
        self.counters = dict(active=0, up=0, down=0, connections=0, failures=0, pid=os.getpid())
        self.previous = None
        self.clients = set()
        self.links = {}
        self.retired = False

    def fail(self, stage, exc):
        code = ("timeout" if isinstance(exc, asyncio.TimeoutError) else
                "refused" if isinstance(exc, ConnectionRefusedError) else
                "reset" if isinstance(exc, (ConnectionResetError, BrokenPipeError)) else "network")
        self.counters["failures"] += 1
        self.counters["lastFailure"] = dict(stage=stage, code=code, at=int(time.time()))

    def snapshot(self):
        result = self.counters.copy()
        for client, upstream in self.links.items():
            try:
                # Linux tcp_info.tcpi_rtt is a smoothed round trip in microseconds.
                hops = [struct.unpack_from("=I", w.get_extra_info("socket").getsockopt(
                        socket.IPPROTO_TCP, socket.TCP_INFO, 104), 68)[0] for w in (client, upstream)]
                if min(hops) > 0:
                    result["hops"] = [max(1, round(n / 1000)) for n in hops]
                    break
            except (AttributeError, OSError, struct.error):
                continue
        return result

    def publish(self):
        current = self.snapshot()
        if current != self.previous:
            atomic(self.stats, json.dumps(current).encode())
            self.previous = current

    async def copy(self, reader, writer, key):
        while True:
            chunk = await asyncio.wait_for(reader.read(65536), 120)
            if not chunk:
                return
            writer.write(chunk)
            await asyncio.wait_for(writer.drain(), 30)
            self.counters[key] += len(chunk)

    async def handle(self, reader, client):
        # Never open an upstream connection for any other device.
        peer = client.get_extra_info("peername")
        if self.retired or not peer or peer[0] != self.config["phone"] or self.counters["active"] >= 4:
            client.close()
            return
        self.counters["lastConnection"] = int(time.time())
        self.clients.add(client)
        self.counters["active"] += 1
        self.counters["connections"] += 1
        upstream = None
        tasks = []
        try:
            back, upstream = await asyncio.wait_for(
                asyncio.open_connection(self.config["desktop"], self.config["port"],
                                        local_addr=(self.config["listen"], 0)), 6)
            if self.retired:
                return
            self.links[client] = upstream
            tasks = [asyncio.create_task(self.copy(reader, upstream, "up")),
                     asyncio.create_task(self.copy(back, client, "down"))]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                try:
                    task.result()
                except (OSError, asyncio.TimeoutError) as exc:
                    if not self.retired:
                        self.fail("up" if task is tasks[0] else "down", exc)
                    break
        except (OSError, asyncio.TimeoutError) as exc:
            if not self.retired:
                self.fail("connect", exc)
        finally:
            self.links.pop(client, None)
            self.clients.discard(client)
            self.counters["active"] -= 1
            for task in tasks:
                task.cancel()
            client.close()
            if upstream:
                upstream.close()
            await asyncio.gather(*tasks, return_exceptions=True)


def run(*args, required=True):
    process = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=12)
    if required and process.returncode:
        raise RuntimeError(process.stderr.strip()[-300:] or f"{args[0]} failed")
    return process.stdout.strip()


def unit_text():
    return """[Unit]
Description=Stellar Relay shared listeners
StartLimitIntervalSec=0

[Service]
ExecStart=/usr/bin/python3 -I %h/.local/share/stellar-relay/shared/server.py serve
Restart=on-failure
RestartSec=5
WatchdogSec=30
NoNewPrivileges=yes
UMask=0077
LimitNOFILE=1024

[Install]
WantedBy=default.target
""".encode()


def test_target(config, pin):
    # Get only the public leaf certificate. No enrollment secret is supplied.
    started = time.monotonic()
    pem = ssl.get_server_certificate((config["desktop"], config["port"]), timeout=5)
    if hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest() != pin:
        raise ValueError("Desktop certificate mismatch")
    return round(1000 * (time.monotonic() - started))


VERSION = 2
UNIT = "stellar-relay.service"
BASE = Path.home() / ".local/share/stellar-relay"
ROOT = BASE / "shared"
UNITS = Path.home() / ".config/systemd/user"
SETTINGS = ROOT / "routes.json"
SCRIPT = ROOT / "server.py"


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def running(entry, current_boot):
    return entry["running"] if entry["bootID"] == current_boot else entry["boot"]


def notify():
    target = os.getenv("NOTIFY_SOCKET")
    if target:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(b"WATCHDOG=1", "\0" + target[1:] if target.startswith("@") else target)


def validated(entries, current_boot):
    if not isinstance(entries, dict):
        raise ValueError("Invalid route file")
    wanted, issues = {}, {}
    for key, entry in entries.items():
        try:
            check(entry)
            if (key != str(entry["port"]) or type(entry["boot"]) is not bool
                    or type(entry["running"]) is not bool or not isinstance(entry["bootID"], str)
                    or not isinstance(entry["revision"], str) or not entry["revision"]):
                raise ValueError("Invalid listener")
            if running(entry, current_boot):
                wanted[key] = entry
        except (KeyError, TypeError, ValueError):
            if key.isascii() and key.isdecimal() and len(key) <= 5:
                issues[key] = "invalid"
            else:
                issues["file"] = "invalid"
    return wanted, issues


async def serve():
    listeners = {}
    current_boot = boot_id()
    previous = signature = urgent = None
    last_write = 0
    while True:
        try:
            info = SETTINGS.stat()
            marker = (info.st_ino, info.st_mtime_ns, info.st_size)
            if signature != marker:
                wanted, invalid = validated(json.loads(SETTINGS.read_text()), current_boot)
                signature = marker
        except (OSError, ValueError, RecursionError):
            # Do not keep forwarding under unreadable or revoked permissions.
            signature, wanted, invalid = None, {}, {"file": "invalid"}
        issues = invalid.copy()
        for key, (server, pipe) in list(listeners.items()):
            if wanted.get(key) != pipe.config or not server.is_serving():
                pipe.retired = True
                server.close()
                await server.wait_closed()
                for client in list(pipe.clients):
                    client.close()
                del listeners[key]
        for key, entry in wanted.items():
            if key in listeners:
                continue
            pipe = Forwarder(entry, None)
            try:
                server = await asyncio.start_server(pipe.handle, entry["listen"], entry["port"], backlog=16)
            except OSError:
                issues[key] = "bind"
                # A missing interface or busy port must not take down other listeners.
                continue
            listeners[key] = server, pipe
        priority = (issues, {key: (pipe.config["revision"], pipe.counters["active"],
                                  pipe.counters["failures"]) for key, (_, pipe) in listeners.items()})
        path = ROOT / "status.json"
        if priority != urgent or time.monotonic() - last_write >= 8 or not path.exists():
            snapshot = dict(pid=os.getpid(), version=VERSION, issues=issues,
                            ports={key: dict(pipe.snapshot(), revision=pipe.config["revision"])
                                   for key, (_, pipe) in listeners.items()})
            raw = json.dumps(snapshot).encode()
            if raw != previous or not path.exists():
                try:
                    atomic(path, raw)
                    previous = raw
                except OSError:
                    previous = None
            urgent = priority
            last_write = time.monotonic()
        notify()
        await asyncio.sleep(1)


def ctl(*args, required=True):
    return run("systemctl", "--user", *args, required=required)


def stats():
    path = ROOT / "status.json"
    if path.exists():
        data = json.loads(path.read_text())
        if str(data["pid"]) == ctl("show", UNIT, "-p", "MainPID", "--value", required=False):
            return data
    return {"ports": {}}


def identity(config):
    # Bind reuse to the same three tailnet nodes, even across address families.
    state = json.loads(run("tailscale", "status", "--json"))
    nodes = [state["Self"], *(state.get("Peer") or {}).values()]
    ids = []
    for field in ("listen", "desktop", "phone"):
        found = [node.get("ID") for node in nodes if config[field] in (node.get("TailscaleIPs") or [])]
        if len(found) != 1 or not found[0]:
            return None
        ids.append(found[0])
    if len(set(ids)) != 3:
        return None
    return hashlib.sha256(json.dumps(ids).encode()).hexdigest()


def legacy_info(folder):
    port = int(folder.name)
    unit = f"stellar-relay-{port}.service"
    service = UNITS / unit
    if service.is_symlink() or not service.is_file() or not service.read_bytes().startswith(
            f"[Unit]\nDescription=Stellar Relay TCP {port}\n".encode()):
        raise ValueError("Unmanaged legacy service")
    entry = json.loads((folder / "config.json").read_text())
    check(entry)
    if entry["port"] != port:
        raise ValueError("Legacy port mismatch")
    entry.update(boot=ctl("is-enabled", unit, required=False) == "enabled", unit=unit,
                 running=ctl("is-active", unit, required=False) == "active")
    path = folder / "stats.json"
    if path.exists():
        entry["stats"] = json.loads(path.read_text())
    return entry


def remove_legacy(entry):
    ctl("disable", "--now", entry["unit"])
    (UNITS / entry["unit"]).unlink()
    folder = BASE / str(entry["port"])
    for name in ("config.json", "server.py", "stats.json"):
        (folder / name).unlink(missing_ok=True)
    if not any(folder.iterdir()):
        folder.rmdir()
    ctl("daemon-reload")


def inventory(entries):
    result = []
    snapshot = stats()
    _, issues = validated(entries, boot_id()) if entries else ({}, {})
    for key, entry in entries.items():
        if key in issues or not key.isascii() or not key.isdecimal() or len(key) > 5:
            continue
        result.append(dict(entry, lastConnection=snapshot["ports"].get(key, {}).get("lastConnection"),
                           version=snapshot.get("version", VERSION),
                           active=snapshot["ports"].get(key, {}).get("active", 0)))
    if BASE.exists():
        for folder in BASE.iterdir():
            if folder.name.isdecimal() and (folder / "config.json").exists():
                entry = legacy_info(folder)
                result.append(dict(entry, version=1, active=entry.get("stats", {}).get("active", 0)))
    return result


def reconcile(entries, source, key, legacy=None):
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    UNITS.mkdir(parents=True, exist_ok=True)
    unit = UNITS / UNIT
    if unit.is_symlink() or (unit.exists() and not unit.read_bytes().startswith(b"[Unit]\nDescription=Stellar Relay shared")):
        raise ValueError("Unmanaged systemd unit")
    before = {p: p.read_bytes() if p.exists() else None for p in (SETTINGS, SCRIPT, unit)}
    enabled = ctl("is-enabled", UNIT, required=False) == "enabled"
    active = ctl("is-active", UNIT, required=False) == "active"
    upgrade = source is not None and (before[SCRIPT] != source or before[unit] != unit_text())
    if upgrade and active and (any(v["active"] for v in stats()["ports"].values()) or any(
            run("ss", "-Htn", "state", "established", "sport", "=", ":" + k) for k in entries)):
        raise RuntimeError("Update deferred until all shared listeners are idle")
    try:
        if legacy:
            ctl("stop", legacy["unit"])
        if not entries:
            ctl("disable", "--now", UNIT)
            for path in (*before, ROOT / "status.json"):
                path.unlink(missing_ok=True)
            ctl("daemon-reload")
            return
        if upgrade:
            atomic(SCRIPT, source)
            atomic(unit, unit_text())
            ctl("daemon-reload")
        atomic(SETTINGS, json.dumps(entries).encode())
        boot = any(isinstance(item, dict) and item.get("boot") is True for item in entries.values())
        if enabled != boot:
            ctl("enable" if boot else "disable", UNIT)
        if upgrade or not active:
            ctl("restart", UNIT)
        entry = entries.get(key)
        wanted = entry["revision"] if entry and running(entry, boot_id()) else None
        for _ in range(30):
            snap = stats()
            if snap.get("pid") and snap["ports"].get(key, {}).get("revision") == wanted:
                return
            time.sleep(.15)
        raise RuntimeError("Listener did not become ready. Check the Tailscale address and port.")
    except Exception:
        if upgrade or not entries:
            ctl("disable", "--now", UNIT, required=False)
        for path, data in before.items():
            if data is None:
                path.unlink(missing_ok=True)
            else:
                atomic(path, data)
        ctl("daemon-reload")
        if before[unit]:
            ctl("enable" if enabled else "disable", UNIT)
            if active:
                ctl("start", UNIT)
        if legacy and legacy["running"]:
            ctl("start", legacy["unit"])
        raise


def manage(request, source):
    if sys.version_info < (3, 10) or sys.platform != "linux":
        raise RuntimeError("Requires Linux, Python 3.10+ and systemd --user")
    user = run("id", "-un")
    ctl("show", "-p", "Version")
    runtime = Path(run("loginctl", "show-user", user, "-p", "RuntimePath", "--value"))
    with (runtime / "stellar-relay.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = operate(request, source)
        result["linger"] = run("loginctl", "show-user", user, "-p", "Linger", "--value", required=False) == "yes"
        if request["action"] == "install" and request["boot"] and not result["linger"]:
            run("loginctl", "--no-ask-password", "enable-linger", user, required=False)
            result["linger"] = run("loginctl", "show-user", user, "-p", "Linger", "--value", required=False) == "yes"
        return result


def operate(request, source):
    action, config = request["action"], request["config"].copy()
    entries = json.loads(SETTINGS.read_text()) if SETTINGS.exists() else {}
    if action == "inventory":
        return dict(routes=inventory(entries), version=VERSION)
    port = config["port"]
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("Invalid sharing port")
    key = str(port)
    folder = BASE / key
    legacy = legacy_info(folder) if (folder / "config.json").exists() else None
    if legacy and key in entries:
        raise ValueError("Duplicate listener")
    entry = legacy or entries.get(key)
    result = {}
    if action == "retire":
        if not entry:
            return dict(installed=False)
        if legacy or not entry.get("pin") or entry["pin"] != request.get("pin"):
            raise ValueError("Cannot automatically retire an unverified listener")
        action = "uninstall"
    if action == "cleanup":
        if not entry:
            return dict(installed=False)
        counters = entry.get("stats", {}) if legacy else stats()["ports"].get(key, {})
        if counters.get("active") or run("ss", "-Htn", "state", "established", "sport", "=", ":" + key):
            raise RuntimeError("Listener still active")
        action = "uninstall"
    binding = None
    if action == "install":
        config["listen"] = address(run("tailscale", "ip", "-6" if ":" in config["desktop"] else "-4"))
        check(config)
        binding = identity(config)
        if request.get("binding") and binding != request["binding"]:
            raise ValueError("Automatic reuse requires the original devices")
    same_nodes = bool(action == "install" and entry and binding and binding == entry.get("binding")
                      and request.get("pin") == entry.get("pin"))
    if entry:
        check(entry)
        if (not same_nodes and entry["desktop"] != config["desktop"]) or entry["port"] != port:
            raise ValueError("Port belongs to another desktop")
        if not same_nodes and action not in ("status", "check") and entry["phone"] != config["phone"]:
            raise ValueError("Another phone owns this listener")
        if entry.get("pin") and entry["pin"] != request.get("pin") and action not in ("status", "check"):
            raise ValueError("Listener belongs to another pairing")
    if action == "ensure":
        if not entry or legacy or not running(entry, boot_id()):
            raise RuntimeError("Listener missing, legacy or stopped")
        if key not in stats()["ports"]:
            reconcile(entries, None, key)
        action = "status"
    if action == "check":
        config["listen"] = address(run("tailscale", "ip", "-6" if ":" in config["desktop"] else "-4"))
        check(config)
    if action in ("install", "check"):
        if entry and not same_nodes and entry["listen"] != config["listen"]:
            raise ValueError("Relay address changed")
        result["listen"] = config["listen"]
        try:
            result["ms"] = test_target(config, request["pin"])
        except (OSError, ValueError) as exc:
            # A read-only check can still report the listener independently.
            # Never install or update a route whose desktop failed verification.
            if action != "check":
                raise
            if isinstance(exc, (ssl.SSLError, ValueError)):
                result["targetIssue"] = "tls"
            elif isinstance(exc, ConnectionRefusedError):
                result["targetIssue"] = "refused"
            elif isinstance(exc, TimeoutError):
                result["targetIssue"] = "timeout"
            else:
                result["targetIssue"] = "network"
        if not entry:
            with socket.socket(socket.AF_INET6 if ":" in config["listen"] else socket.AF_INET) as probe:
                probe.bind((config["listen"], port))
    if action == "install":
        if request.get("binding") and entry:
            if not same_nodes or not running(entry, boot_id()):
                raise ValueError("Automatic reuse cannot overwrite an existing listener")
            if all(config[k] == entry[k] for k in ("desktop", "phone", "listen")):
                action = "status"
            elif run("ss", "-Htn", "state", "established", "sport", "=", ":" + key):
                raise RuntimeError("Wait for the old route to go idle")
    if action == "install":
        if legacy and legacy["running"] and (legacy.get("stats", {}).get("active") or
                run("ss", "-Htn", "state", "established", "sport", "=", ":" + key)):
            raise RuntimeError("Legacy connection active. Update when idle.")
        if not entry and len(entries) >= 64:
            raise ValueError("Listener limit reached")
        entry = dict(config, binding=binding, pin=request["pin"], running=True, boot=request["boot"],
                     bootID=boot_id(), revision=os.urandom(12).hex())
        entries[key] = entry
        reconcile(entries, source, key, legacy)
        if legacy:
            remove_legacy(legacy)
        legacy = None
    elif action == "uninstall":
        if legacy:
            remove_legacy(legacy)
        elif entry:
            del entries[key]
            reconcile(entries, None, key)
        entry = None
    elif action in ("start", "restart", "stop"):
        if not entry:
            raise ValueError("Not installed")
        if legacy:
            ctl(action, legacy["unit"])
            entry = legacy_info(folder)
        else:
            if action != "start" or not running(entry, boot_id()):
                entry.update(bootID=boot_id(), running=action != "stop", revision=os.urandom(12).hex())
            reconcile(entries, None, key)
    elif action not in ("check", "status"):
        raise ValueError("Unknown action")
    result["installed"] = bool(entry)
    if entry:
        snapshot = stats() if not legacy else {}
        counters = entry.get("stats") if legacy else snapshot["ports"].get(key)
        ready = entry["running"] if legacy else counters is not None
        result.update(listen=entry["listen"], phone=entry["phone"], enabled=entry["boot"],
                      state="active" if ready else "inactive", binding=entry.get("binding"),
                      version=1 if legacy else snapshot.get("version", VERSION))
        if key in snapshot.get("issues", {}):
            result["issue"] = snapshot["issues"][key]
        if ready and counters:
            result["stats"] = counters
    return result


if __name__ == "__main__":
    if sys.argv[1:] == ["serve"]:
        asyncio.run(serve())
    elif len(sys.argv) == 3 and sys.argv[1] == "uninstall":
        item = json.loads(SETTINGS.read_text())[str(int(sys.argv[2]))]
        manage(dict(action="uninstall", config=item, pin=item["pin"]), None)
    else:
        raise SystemExit("Usage: server.py serve | uninstall PORT")
