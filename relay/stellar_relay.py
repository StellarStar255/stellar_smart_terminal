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

    def publish(self):
        if self.previous != self.counters:
            atomic(self.stats, json.dumps(self.counters).encode())
            self.previous = self.counters.copy()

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
        if not peer or peer[0] != self.config["phone"] or self.counters["active"] >= 4:
            client.close()
            return
        self.counters["active"] += 1
        self.counters["connections"] += 1
        upstream = None
        tasks = []
        try:
            back, upstream = await asyncio.wait_for(
                asyncio.open_connection(self.config["desktop"], self.config["port"],
                                        local_addr=(self.config["listen"], 0)), 6)
            tasks = [asyncio.create_task(self.copy(reader, upstream, "up")),
                     asyncio.create_task(self.copy(back, client, "down"))]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except (OSError, asyncio.TimeoutError):
            self.counters["failures"] += 1
        finally:
            self.counters["active"] -= 1
            for task in tasks:
                task.cancel()
            client.close()
            if upstream:
                upstream.close()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def run(self):
        check(self.config)
        async with await asyncio.start_server(self.handle, self.config["listen"], self.config["port"], backlog=16):
            while True:
                self.publish()
                await asyncio.sleep(2)


def run(*args, required=True):
    process = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=12)
    if required and process.returncode:
        raise RuntimeError(process.stderr.strip()[-300:] or f"{args[0]} failed")
    return process.stdout.strip()


def unit_text(port):
    return f"""[Unit]
Description=Stellar Relay TCP {port}
StartLimitIntervalSec=0

[Service]
ExecStart=/usr/bin/python3 -I %h/.local/share/stellar-relay/{port}/server.py serve
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
UMask=0077
LimitNOFILE=128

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


def manage(request, source):
    if sys.version_info < (3, 10) or sys.platform != "linux":
        raise RuntimeError("Requires Linux, Python 3.10+ and systemd --user")
    action, config = request["action"], request["config"]
    port = config["port"]
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("Invalid sharing port")
    unit = f"stellar-relay-{port}.service"
    root = Path.home() / ".local/share/stellar-relay" / str(port)
    service = Path.home() / ".config/systemd/user" / unit
    script, settings, stats = [root / name for name in ("server.py", "config.json", "stats.json")]
    ctl = ("systemctl", "--user")
    user = run("id", "-un")
    run(*ctl, "show", "-p", "Version")  # verify the user bus before touching any files
    lock = Path(run("loginctl", "show-user", user, "-p", "RuntimePath", "--value")) / (unit + ".lock")
    with lock.open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        installed = settings.exists()
        if service.is_symlink() or (service.exists() and not service.read_bytes().startswith(b"[Unit]\nDescription=Stellar Relay TCP ")):
            raise RuntimeError("Unmanaged service exists")
        if not installed and (service.exists() or script.exists()):
            raise RuntimeError("Incomplete installation. Check the existing service before proceeding.")
        if installed:
            existing = json.loads(settings.read_text())
            check(existing)
            if existing["port"] != port or existing["desktop"] != config["desktop"]:
                raise ValueError("Port belongs to a different desktop")
            if existing["phone"] != config.get("phone") and action not in ("status", "check"):
                raise ValueError("A different phone owns this relay. Uninstall that relay first.")
        if action in ("install", "check", "start", "restart"):
            config["listen"] = address(run("tailscale", "ip", "-6" if ":" in config["desktop"] else "-4"))
            check(config)
            if installed and config != existing and action != "check":
                raise ValueError("Address changed. Uninstall the previous relay before installing again.")
        result = {}
        if action in ("install", "check"):
            result["ms"] = test_target(config, request["pin"])
            result["listen"] = config["listen"]
            if not installed:
                with socket.socket(socket.AF_INET6 if ":" in config["listen"] else socket.AF_INET) as probe:
                    probe.bind((config["listen"], port))
        if action == "install":
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            service.parent.mkdir(parents=True, exist_ok=True)
            previous = {p: p.read_bytes() if p.exists() else None for p in (script, service, settings)}
            enabled = run(*ctl, "is-enabled", unit, required=False) == "enabled"
            active = run(*ctl, "is-active", unit, required=False) == "active"
            try:
                atomic(script, source)
                atomic(settings, json.dumps(config).encode())
                atomic(service, unit_text(port))
                run(*ctl, "daemon-reload")
                run(*ctl, "enable" if request["boot"] else "disable", unit)
                run(*ctl, "restart", unit)
                wait_ready(ctl, unit, stats)
            except Exception:
                run(*ctl, "disable", "--now", unit, required=False)
                for path, data in previous.items():
                    if data is None:
                        path.unlink(missing_ok=True)
                    else:
                        atomic(path, data)
                run(*ctl, "daemon-reload")
                if enabled:
                    run(*ctl, "enable", unit)
                if active:
                    run(*ctl, "start", unit)
                raise
            installed = True
            existing = config
        elif action == "uninstall" and installed:
            run(*ctl, "disable", "--now", unit)
            for path in (service, script, stats, settings):
                path.unlink(missing_ok=True)
            run(*ctl, "daemon-reload")
            if not any(root.iterdir()):
                root.rmdir()
            installed = False
        elif action in ("start", "stop", "restart"):
            if not installed:
                raise ValueError("Not installed")
            run(*ctl, action, unit)
            if action != "stop":
                wait_ready(ctl, unit, stats)
        elif action not in ("status", "check", "uninstall"):
            raise ValueError("Unknown operation")
        linger = run("loginctl", "show-user", user, "-p", "Linger", "--value", required=False) == "yes"
        if action == "install" and request["boot"] and not linger:
            run("loginctl", "--no-ask-password", "enable-linger", user, required=False)
            linger = run("loginctl", "show-user", user, "-p", "Linger", "--value", required=False) == "yes"
        result.update(installed=installed, linger=linger)
        if installed:
            result.update(listen=existing["listen"], phone=existing["phone"],
                          enabled=run(*ctl, "is-enabled", unit, required=False) == "enabled",
                          state=run(*ctl, "is-active", unit, required=False))
            if stats.exists():
                snapshot = json.loads(stats.read_text())
                if result["state"] == "active" and str(snapshot["pid"]) == run(*ctl, "show", unit, "-p", "MainPID", "--value"):
                    result["stats"] = snapshot
        return result


def wait_ready(ctl, unit, stats):
    for _ in range(30):
        if stats.exists():
            snapshot = json.loads(stats.read_text())
            if str(snapshot["pid"]) == run(*ctl, "show", unit, "-p", "MainPID", "--value"):
                return
        time.sleep(.1)
    raise RuntimeError("Relay could not bind its Tailscale address. Check the port and service log.")


if __name__ == "__main__":
    folder = Path(__file__).resolve().parent
    config = json.loads((folder / "config.json").read_text())
    if sys.argv[1:] == ["serve"]:
        asyncio.run(Forwarder(config, folder / "stats.json").run())
    elif sys.argv[1:] == ["uninstall"]:
        check(config)
        if folder != Path.home() / ".local/share/stellar-relay" / str(config["port"]):
            raise SystemExit("Run from the installed relay")
        manage(dict(action="uninstall", config=config), None)
    else:
        raise SystemExit("Usage: server.py serve|uninstall")
