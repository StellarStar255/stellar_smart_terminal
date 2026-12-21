"""Manage only known SSH hosts and explicitly authorized phone pairings."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import ssl
import time
from types import SimpleNamespace

from PyQt6 import sip
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication

from mobile_relay import execute, overlay, relay_command, sample_command, MAX_RELAYS, RELAY_VERSION

_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="relay")
_pending = set()


def host_key(host):
    return hashlib.sha256(json.dumps(host.credential_key).encode()).hexdigest()


def fingerprint(record):
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(record["cert"])).hexdigest()


def connected():
    sessions = {}
    for window in QApplication.topLevelWidgets():
        session = getattr(getattr(window, "remote_panel", None), "_session", None)
        if session and not sip.isdeleted(session) and session.is_alive():
            sessions[host_key(session.host_config)] = session
    return sessions


def master(key, command):
    import ssh_control
    from ssh_session import parse_ssh_config
    if ssh_control.is_supported():
        for host in parse_ssh_config():
            if host_key(host) == key and ssh_control.master_socket_exists(host):
                return execute(SimpleNamespace(host_config=host, is_alive=lambda: True), command)
    raise RuntimeError("SSH offline")


def dispatch(key, command, done):
    session = connected().get(key)
    try:
        future = session.submit(execute, session, command) if session else _workers.submit(master, key, command)
    except RuntimeError:
        done(None)
        return
    timer = QTimer(QApplication.instance())

    def poll():
        if not future.done():
            return
        timer.stop()
        timer.deleteLater()
        try:
            value = future.result()
        except Exception:
            value = None
        done(value)

    timer.timeout.connect(poll)
    timer.start(250)


def reuse_candidates(paths, current, existing):
    """No locally stored credentials. The Linux host verifies all three node IDs."""
    used = {r.get("ssh") for r in existing}
    seen = set()
    for path in paths:
        if current == path:
            continue
        try:
            record = json.loads(path.read_text())
            for route in record.get("relayRoutes", []):
                key = route.get("ssh")
                if (key and key not in used and (key, route.get("binding")) not in seen and route.get("enabled") is True and route.get("reuse") is True
                        and isinstance(route.get("binding"), str) and len(route["binding"]) == 64):
                    seen.add((key, route["binding"]))
                    yield route
        except (OSError, ValueError, TypeError, AttributeError):
            continue


def maintain(dialog, paths):
    if dialog.relay_page.busy or not dialog.settings_hash or not dialog.server.isListening():
        return
    addr = overlay(dialog.host.currentText())
    if not addr:
        return
    try:
        record = json.loads(dialog.device_file.read_text())
        if (record["hash"] != dialog.settings_hash or record["host"] != addr
                or record["port"] != dialog.server.serverPort()):
            return
        pin = fingerprint(record)
    except (OSError, TypeError, ValueError, KeyError):
        return
    routes = dialog.relay_routes
    peer = dialog.tailscale_peer()
    jobs = [("ensure" if r.get("version") == RELAY_VERSION else "status", r, r["phone"])
            for r in routes if r.get("enabled") and r.get("ssh") and r["desktop"] == addr]
    if peer:
        # A remembered desktop can switch from IPv4 to IPv6 without a new pin.
        jobs.extend(("install", r, peer) for r in routes if r.get("enabled") and r.get("binding")
                    and r.get("reuse") and r["desktop"] != addr)
        if len(routes) < MAX_RELAYS:
            jobs.extend(("install", r, peer) for r in reuse_candidates(paths, dialog.device_file, routes)
                        if r.get("ssh") not in record.get("excludedRelayHosts", [])
                        and r.get("host") != peer and ((":" in peer) != (":" in r["phone"]) or peer == r["phone"]))
    if not jobs:
        return
    # Rotate hosts, including several authorized phones using the same Linux account.
    index = getattr(dialog, "_relay_index", 0)
    action, route, phone = jobs[index % len(jobs)]
    dialog._relay_index = index + 1
    key = route["ssh"]
    token = (key, record["port"])
    if token in _pending:
        return
    try:
        if action == "ensure":
            cmd = sample_command(record["port"], addr, phone, pin)
        else:
            cmd = relay_command(action, addr, record["port"], phone, pin, route.get("boot", False),
                                binding=route.get("binding") if action == "install" else None)
    except (OSError, ValueError):
        return
    _pending.add(token)
    device_path = dialog.device_file

    def finish(result):
        _pending.discard(token)
        if not result or not result.get("installed") or result.get("phone") != phone:
            return
        if sip.isdeleted(dialog) or dialog.settings_hash != record["hash"] or not dialog.persistent:
            if action == "install" and not device_path.exists():
                try:
                    queue_retirement(device_path, [dict(route, phone=phone, desktop=addr)], record)
                except OSError:
                    pass
            return
        page = dialog.relay_page
        if result.get("version", 1) < RELAY_VERSION:
            page.upgrade_hint.show()
        if action == "install":
            if (dialog.server.serverPort() != record["port"] or dialog.host.currentText() != addr
                    or result.get("binding") != route["binding"] or page.busy
                    or any(r.get("ssh") == key and r["desktop"] == addr for r in dialog.relay_routes)):
                return
            try:
                page.apply(action, key, addr, phone, route.get("boot"), result, inherited=route)
            except (OSError, ValueError, KeyError):
                page.upgrade_hint.show()
        elif result.get("listen") == route["host"]:
            hops = result.get("stats", {}).get("hops")
            if (isinstance(hops, list) and len(hops) == 2 and
                    all(type(n) is int and 0 < n < 60000 for n in hops)):
                dialog.relay_hops[route["host"]] = (time.monotonic(), hops)

    def sampled(result):
        if (result and result.get("recheck") and not sip.isdeleted(dialog)
                and dialog.persistent and dialog.settings_hash == record["hash"]
                and route in dialog.relay_routes and not dialog.relay_page.busy):
            try:
                repair = relay_command("ensure", addr, record["port"], phone, pin)
            except (OSError, ValueError):
                finish(None)
                return
            dispatch(key, repair, finish)
        else:
            finish(result)

    dispatch(key, cmd, sampled if action == "ensure" else finish)


def queue_retirement(path, routes, record):
    from mobile_terminal import save_device
    for route in routes:
        if not route.get("ssh") or route.get("version") != RELAY_VERSION:
            continue
        item = dict(ssh=route["ssh"], port=record["port"], desktop=route["desktop"],
                    phone=route["phone"], pin=fingerprint(record), file=path.name)
        digest = hashlib.sha256(json.dumps(item).encode()).hexdigest()
        save_device(path.with_name("retire-" + digest + ".json"), item)


def drain(folder):
    for path in folder.glob("retire-*.json"):
        try:
            item = json.loads(path.read_text())
            if (folder / item["file"]).exists():
                current = json.loads((folder / item["file"]).read_text())
                if fingerprint(current) == item["pin"]:
                    continue
            key = item["ssh"]
            if key in _pending:
                continue
            command = relay_command("retire", item["desktop"], item["port"], item["phone"], item["pin"])
        except (OSError, ValueError, TypeError, KeyError):
            continue
        _pending.add(key)

        def finished(result, path=path, key=key):
            _pending.discard(key)
            if result and result.get("installed") is False:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

        dispatch(key, command, finished)


def start_cleanup(folder):
    app = QApplication.instance()
    if not hasattr(app, "_relay_cleanup"):
        timer = app._relay_cleanup = QTimer(app, interval=60000)
        timer.timeout.connect(lambda: drain(folder))
        timer.start()
    drain(folder)
