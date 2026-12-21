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
