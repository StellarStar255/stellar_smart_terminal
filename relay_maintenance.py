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
_installing = {}


def track_install(path, record, route):
    """Include outstanding installs when revoking, even before the SSH reply."""
    ticket = object()
    identity = {"cert": record["cert"], "port": record["port"]}
    _installing[ticket] = (path, identity, route)

    def finish():
        _installing.pop(ticket, None)
        if not path.exists():
            # The SSH reply can be lost even when installation succeeded.
            retire_late_install(path, route, identity)

    return finish


def installing_routes(path, record):
    return [route for source, identity, route in _installing.values()
            if path == source and record.get("cert") == identity["cert"] and record.get("port") == identity["port"]]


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
    installed = None
    if action == "install":
        installed = track_install(dialog.device_file, record,
                                  dict(route, phone=phone, desktop=addr, version=RELAY_VERSION))

    def finish(result):
        _pending.discard(token)
        if installed:
            installed()
        if not result or not result.get("installed") or result.get("phone") != phone:
            return
        if sip.isdeleted(dialog) or dialog.settings_hash != record["hash"] or not dialog.persistent:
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


def describe(item):
    alias = str(item.get("alias") or item.get("desktop") or "—").replace("\n", " ")[:48]
    return f"{alias} · TCP {item.get('port', '—')}"


def queue_retirement(path, routes, record):
    from mobile_terminal import save_device
    manual = []
    for route in routes:
        try:
            if not route.get("ssh") or route.get("version") != RELAY_VERSION:
                raise ValueError()
            item = dict(ssh=route["ssh"], port=record["port"], desktop=route["desktop"],
                        phone=route["phone"], pin=fingerprint(record), file=path.name)
            digest = hashlib.sha256(json.dumps(item).encode()).hexdigest()
            save_device(path.with_name("retire-" + digest + ".json"), dict(item, alias=route.get("alias")))
        except (OSError, ValueError, TypeError, KeyError):
            manual.append(describe(dict(route, port=record.get("port"))))
    return manual


def retire_late_install(path, route, record):
    from mobile_terminal import cleanup_event, label
    manual = queue_retirement(path, [route], record)
    if manual:
        cleanup_event(label("中继需手动检查", "Check relay manually"), manual[0])
    else:
        start_cleanup(path.parent)


_cleanup_state = {}
_last_attempt = {}


def cleanup_rows(folder):
    from mobile_terminal import label
    states = {
        "installing": label("等待安装结束", "Waiting for installation"),
        "busy": label("正在清理", "Removing"),
        "retry": label("未确认，等待重试", "Unconfirmed, retry pending"),
        "protected": label("仍有配对，已保留", "Paired, protected"),
        "invalid": label("记录异常，需检查", "Check cleanup record"),
        "local": label("远端已清理，本地记录待删除", "Removed remotely, local record remains"),
    }
    for path in sorted(folder.glob("retire-*.json")):
        try:
            item = json.loads(path.read_text())
            title = describe(item)
        except (OSError, ValueError, AttributeError):
            title = "—"
            _cleanup_state[path] = "invalid"
        yield title + " · " + states.get(_cleanup_state.get(path), label("待清理", "Pending"))


def drain(folder):
    from mobile_terminal import cleanup_event, label
    # The Linux service uses one nonblocking management lock per account.
    # Rotate attempts so one offline or superseded port cannot starve another.
    for path in sorted(folder.glob("retire-*.json"), key=lambda p: _last_attempt.get(p, 0)):
        try:
            item = json.loads(path.read_text())
            source = folder / item["file"]
            if source.parent != folder or not source.name.startswith("phone") or not source.name.endswith(".json"):
                raise ValueError()
            if source.exists() and fingerprint(json.loads(source.read_text())) == item["pin"]:
                _cleanup_state[path] = "protected"
                continue
            key = item["ssh"]
            if not isinstance(key, str) or not key or not isinstance(item["pin"], str) or len(item["pin"]) != 64:
                raise ValueError()
            token = (key, item["port"])
            if any((route["ssh"], identity["port"]) == token for _, identity, route in _installing.values()):
                _cleanup_state[path] = "installing"
                continue
            if any(host == key for host, _ in _pending):
                continue
            command = relay_command("retire", item["desktop"], item["port"], item["phone"], item["pin"])
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            _cleanup_state[path] = "invalid"
            continue
        _pending.add(token)
        _last_attempt[path] = time.monotonic()
        _cleanup_state[path] = "busy"

        def finished(result, path=path, token=token, title=describe(item)):
            _pending.discard(token)
            if not result or result.get("installed") is not False:
                _cleanup_state[path] = "retry"
                return
            try:
                path.unlink(missing_ok=True)
            except OSError:
                _cleanup_state[path] = "local"
                return
            _cleanup_state.pop(path, None)
            _last_attempt.pop(path, None)
            cleanup_event(label("已确认中继端口不存在", "Relay port confirmed absent"), title)

        dispatch(key, command, finished)


def start_cleanup(folder):
    app = QApplication.instance()
    if not hasattr(app, "_relay_cleanup"):
        timer = app._relay_cleanup = QTimer(app, interval=60000)

        def retry():
            if any(folder.glob("retire-*.json")):
                drain(folder)
            else:
                timer.stop()

        timer.timeout.connect(retry)
    if not app._relay_cleanup.isActive():
        app._relay_cleanup.start()
    drain(folder)
