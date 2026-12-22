"""Synthetic overlay endpoints only. No SSH server or system service required."""
import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import mobile_relay as relay


@pytest.mark.parametrize("address", ["::", "0.0.0.0", "100.128.0.1", "100.63.0.1", "127.0.0.1",
                                     "fd7a:115c:a1e0::3%en0", "test.invalid", "10.0.0.1", 1, None])
def test_reject_foreign_addresses(address):
    assert relay.overlay(address) is None


@pytest.mark.parametrize("master", [False, True])
def test_ssh_transports(master, monkeypatch):
    import forward_diagnostics

    desktop, phone = "fd7a:115c:a1e0::10", "fd7a:115c:a1e0::11"
    command = relay.relay_command("install", desktop, 48000, phone, "f" * 64, True)
    session = SimpleNamespace(is_alive=lambda: True, host_config=object())

    def inspect(cmd, timeout):
        assert cmd == command and timeout == 60
        return 'banner\nSTELLAR-RELAY {"installed":false}\n'

    if master:
        monkeypatch.setattr(forward_diagnostics, "master_inspect", lambda cfg, *args: inspect(*args))
    else:
        session.inspect = inspect
    assert not relay.execute(session, command)["installed"]
    for source in (desktop, "100.75.4.10", "not an address"):
        with pytest.raises(ValueError):
            relay.relay_command("install", desktop, 48000, source)
    with pytest.raises(RuntimeError):
        relay.parse_reply('STELLAR-RELAY {"listen":"192.0.2.4"}')


@pytest.mark.skipif(sys.platform == "win32", reason="Linux service uses POSIX file locking")
def test_relay_refuses_unauthorized_peer_before_dialing(monkeypatch, tmp_path):
    from relay.stellar_relay import check, Forwarder

    config = dict(listen="100.75.4.10", phone="100.75.4.11", desktop="100.75.4.12", port=48000)
    check(config)
    for key, value in (("port", 80), ("phone", config["desktop"]), ("desktop", "localhost"),
                       ("listen", "fd7a:115c:a1e0::1")):
        with pytest.raises(ValueError):
            check(dict(config, **{key: value}))
    dial = AsyncMock()
    monkeypatch.setattr(asyncio, "open_connection", dial)
    server = Forwarder(config, tmp_path / "stats")
    closed = []
    client = SimpleNamespace(get_extra_info=lambda _: (config["desktop"], 1025), close=lambda: closed.append(True))
    asyncio.run(server.handle(None, client))
    server.publish()
    assert closed and not dial.called
    assert json.loads(server.stats.read_text())["connections"] == 0


@pytest.mark.parametrize(("via", "expected"), [("DERP(ams)", "DERP(ams)"), ("peer-relay(test)", "peer-relay"),
                                               ("192.0.2.8:3456", "direct"), ("unexpected", "")])
def test_only_valid_transport_labels(via, expected):
    from mobile_discovery import transport_path
    assert transport_path(f"pong from sample via {via} in 5ms") == expected


def test_reuse_requires_opt_in_and_distinct_authorization(tmp_path):
    from relay_maintenance import reuse_candidates

    path = tmp_path / "sample.json"
    first = dict(ssh="sample", reuse=True, enabled=True, binding="a" * 64)
    second = dict(first, binding="b" * 64)
    path.write_text(json.dumps(dict(relayRoutes=[
        dict(first, enabled=False), dict(first, reuse=False), dict(first, binding=None),
        first, first, second])))
    assert list(reuse_candidates([path], None, [])) == [first, second]
    assert not list(reuse_candidates([path], path, []))
    assert not list(reuse_candidates([path], None, [first]))


@pytest.mark.skipif(sys.platform == "win32", reason="Linux user manager")
def test_node_binding_survives_ip_version_change_but_not_reassignment(monkeypatch):
    from relay import stellar_relay as server
    nodes = [dict(ID=str(i), TailscaleIPs=[f"100.75.4.{i}", f"fd7a:115c:a1e0::{i}"]) for i in (21, 22, 23)]
    monkeypatch.setattr(server, "run", lambda *args: json.dumps(dict(Self=nodes[0], Peer=dict(a=nodes[1], b=nodes[2]))))

    def binding(index):
        return server.identity({key: n["TailscaleIPs"][index]
                                for key, n in zip(("listen", "phone", "desktop"), nodes)})

    old = binding(0)
    assert old and old == binding(1)
    nodes[1]["ID"] = "replacement"
    assert binding(0) != old
    nodes[1].pop("ID")
    assert not binding(0)


@pytest.mark.skipif(sys.platform == "win32", reason="Linux user manager")
def test_restart_policy_respects_individual_boot_choices():
    from relay.stellar_relay import running
    for boot in (True, False):
        entry = dict(boot=boot, running=not boot, bootID="previous")
        assert running(entry, "previous") != boot
        assert running(entry, "next") == boot


@pytest.mark.skipif(sys.platform == "win32", reason="Linux user manager")
def test_failure_classification_and_listener_isolation(monkeypatch):
    from relay.stellar_relay import Forwarder, validated
    from mobile_relay_ui import failure_text
    good = dict(listen="100.75.4.10", phone="100.75.4.11", desktop="100.75.4.12",
                port=48000, revision="test", bootID="local", running=True, boot=False)
    wanted, issues = validated({"48000": good, "48001": None, "48002": good,
                                "48003": dict(good, port=48003, running=1)}, "local")
    assert wanted == {"48000": good} and set(issues) == {"48001", "48002", "48003"}
    pipe = Forwarder(good, None)
    client = type("Client", (), {"get_extra_info": lambda self, _: (good["phone"], 1025),
                                 "close": lambda self: None})()
    for error, reason in [(ConnectionRefusedError(), "refused"), (asyncio.TimeoutError(), "timeout"),
                          (ConnectionResetError(), "reset"), (OSError("private"), "network")]:
        monkeypatch.setattr(asyncio, "open_connection", AsyncMock(side_effect=error))
        asyncio.run(pipe.handle(None, client))
        event = pipe.snapshot()["lastFailure"]
        assert event["code"] == reason and event["stage"] == "connect" and event["at"] > 0
        assert "private" not in failure_text(event, lambda zh, en: en)
    assert pipe.snapshot()["failures"] == 4 and not pipe.clients


@pytest.mark.skipif(sys.platform == "win32", reason="Linux user manager")
def test_daemon_recovers_bad_file_and_busy_port_without_rebinding_neighbors(tmp_path, monkeypatch):
    from relay import stellar_relay as server
    from unittest.mock import Mock
    import ipaddress
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server, "SETTINGS", tmp_path / "routes.json")
    monkeypatch.setattr(server, "boot_id", lambda: "test")
    monkeypatch.setattr(server, "notify", lambda: None)
    monkeypatch.setattr(server, "NETWORKS", [ipaddress.ip_network("127.0.0.0/8")])
    real_atomic = server.atomic
    writes = Mock(side_effect=real_atomic)
    monkeypatch.setattr(server, "atomic", writes)

    async def exercise():
        async def listener():
            return await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
        first, busy = await listener(), await listener()
        a, b = (str(item.sockets[0].getsockname()[1]) for item in (first, busy))
        first.close()
        await first.wait_closed()
        entries = {k: dict(port=int(k), listen="127.0.0.1", desktop="127.0.0.2", phone="127.0.0.3",
                           bootID="test", revision=k, boot=False, running=True) for k in (a, b)}
        settings = server.SETTINGS
        settings.write_text(json.dumps(entries))
        status = tmp_path / "status.json"
        ticks = asyncio.Queue()
        resume = asyncio.Queue()

        async def step(_):
            await ticks.put(json.loads(status.read_text()))
            await resume.get()

        monkeypatch.setattr(server.asyncio, "sleep", step)
        task = asyncio.create_task(server.serve())

        async def tick():
            resume.put_nowait(True)
            return await asyncio.wait_for(ticks.get(), 3)

        try:
            state = await asyncio.wait_for(ticks.get(), 3)
            assert set(state["ports"]) == {a} and state["issues"] == {b: "bind"}
            await tick()
            assert writes.call_count == 1
            busy.close()
            await busy.wait_closed()
            assert set((await tick())["ports"]) == {a, b}
            settings.write_text(json.dumps({a: entries[a], b: None}))
            state = await tick()
            assert set(state["ports"]) == {a} and state["issues"] == {b: "invalid"}
            settings.write_text("{")
            state = await tick()
            assert not state["ports"] and state["issues"] == {"file": "invalid"}
            settings.write_text(json.dumps(entries))
            assert set((await tick())["ports"]) == {a, b}
            settings.write_text("{}")
            assert not (await tick())["ports"]
        finally:
            busy.close()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(exercise())


def test_lightweight_sample_checks_pairing_revision_and_pid(tmp_path, monkeypatch, capsys):
    from pathlib import Path
    import shlex
    import subprocess

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: "123\n")
    root = tmp_path / ".local/share/stellar-relay/shared"
    root.mkdir(parents=True)
    entry = dict(desktop="100.75.4.10", phone="100.75.4.11", listen="100.75.4.12", pin="c"*64, revision="rev")
    cmd = relay.sample_command(48000, entry["desktop"], entry["phone"], entry["pin"])
    assert len(cmd) < 2000

    def sample():
        exec(shlex.split(cmd)[-1], {})
        return relay.parse_reply(capsys.readouterr().out)

    assert sample() == {"recheck": True}
    for revision, pid, pin, valid in (("rev", 123, entry["pin"], True), ("old", 123, entry["pin"], False),
                                      ("rev", 456, entry["pin"], False), ("rev", 123, "d"*64, False)):
        (root / "routes.json").write_text(json.dumps({"48000": dict(entry, pin=pin)}))
        (root / "status.json").write_text(json.dumps(dict(pid=pid, version=2, ports={"48000": dict(revision=revision)})))
        result = sample()
        assert result.get("installed" if valid else "recheck") is True


@pytest.mark.skipif(sys.platform == "win32", reason="Linux service uses POSIX file locking")
@pytest.mark.parametrize("problem,code", [(ValueError(), "tls"), (ConnectionRefusedError(), "refused"),
                                          (TimeoutError(), "timeout"), (OSError(), "network")])
def test_health_distinguishes_desktop_from_listener(tmp_path, monkeypatch, problem, code):
    from relay import stellar_relay as server
    from mobile_relay_ui import health_lines

    config = dict(listen="100.75.4.10", phone="100.75.4.11", desktop="100.75.4.12", port=48000)
    settings = tmp_path / "routes.json"
    settings.write_text(json.dumps({"48000": dict(config, boot=True)}))
    monkeypatch.setattr(server, "SETTINGS", settings)
    monkeypatch.setattr(server, "BASE", tmp_path)
    monkeypatch.setattr(server, "run", lambda *args: config["listen"])
    monkeypatch.setattr(server, "identity", lambda *_: None)
    monkeypatch.setattr(server, "stats", lambda: {"ports": {}})

    def unavailable(*args):
        raise problem

    monkeypatch.setattr(server, "test_target", unavailable)
    request = dict(action="check", config=config, pin="f" * 64)
    report = server.operate(request, b"")
    assert report["targetIssue"] == code and report["state"] == "inactive" and "ms" not in report
    for language in (0, 1):
        messages = health_lines(report, lambda *labels: labels[language])
        assert len(messages) == 3 and all(messages)
    with pytest.raises(type(problem)):
        server.operate(dict(request, action="install"), b"")
    monkeypatch.setattr(server, "test_target", lambda *_: 17)
    assert server.operate(request, b"")["ms"] == 17


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX service and file descriptors")
def test_relay_releases_both_sockets_after_repeated_connections():
    import os
    from relay.stellar_relay import Forwarder

    async def echo(reader, writer):
        try:
            writer.write(await reader.readexactly(4))
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def exercise():
        local = "127.0.0.1"
        async with await asyncio.start_server(echo, local, 0) as upstream:
            target = upstream.sockets[0].getsockname()[1]
            pipe = Forwarder(dict(listen=local, phone=local, desktop=local, port=target), None)
            async with await asyncio.start_server(pipe.handle, local, 0) as service:
                port = service.sockets[0].getsockname()[1]
                before = len(os.listdir("/dev/fd"))
                for i in range(250):
                    reader, writer = await asyncio.open_connection(local, port)
                    try:
                        value = i.to_bytes(4, "big")
                        writer.write(value)
                        await writer.drain()
                        assert await asyncio.wait_for(reader.read(), 2) == value
                    finally:
                        writer.close()
                        await writer.wait_closed()
                await asyncio.sleep(.05)
                assert not pipe.clients and not pipe.links
                assert pipe.counters["active"] == pipe.counters["failures"] == 0
                assert pipe.counters["up"] == pipe.counters["down"] == 1000
                assert len(os.listdir("/dev/fd")) <= before + 1

    asyncio.run(exercise())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX subprocess and Linux service")
def test_daemon_reopens_listener_after_abrupt_exit(tmp_path, monkeypatch):
    import socket
    import subprocess
    import time
    from relay import stellar_relay as server

    # Use the real daemon loop in a child with one local-only test listener.
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    source = """
import asyncio, runpy, sys
from pathlib import Path
serve = runpy.run_path(sys.argv[1])["serve"]
root = Path.cwd()
entry = dict(port=int(sys.argv[2]), listen="127.0.0.1", phone="127.0.0.2", revision="test")
serve.__globals__.update(ROOT=root, SETTINGS=root / "routes.json", boot_id=lambda: "trial",
                         notify=lambda: None, validated=lambda *_: ({sys.argv[2]: entry}, {}))
asyncio.run(serve())
"""
    (tmp_path / "routes.json").write_text("{}")
    monkeypatch.setattr(server, "ROOT", tmp_path)
    assert b"Restart=on-failure" in server.unit_text()
    for _ in range(3):
        child = subprocess.Popen([sys.executable, "-I", "-c", source, server.__file__, str(port)], cwd=tmp_path)
        try:
            monkeypatch.setattr(server, "ctl", lambda *a, **kw: str(child.pid))
            deadline = time.monotonic() + 5
            while str(port) not in server.stats()["ports"]:
                assert child.poll() is None and time.monotonic() < deadline
                time.sleep(.02)
            with socket.socket() as probe:
                assert probe.connect_ex(("127.0.0.1", port)) == 0
        finally:
            child.kill()
            child.wait(timeout=5)
        monkeypatch.setattr(server, "ctl", lambda *a, **kw: "0")
        assert not server.stats()["ports"]
