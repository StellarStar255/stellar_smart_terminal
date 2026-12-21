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
