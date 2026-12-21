"""Deploy the standalone relay through an existing authenticated SSH transport."""
import base64
import ipaddress
import json
from pathlib import Path
import shlex
import zlib

RELAY_VERSION = 2
MAX_RELAYS = 3
NETWORKS = tuple(map(ipaddress.ip_network, ("100.64.0.0/10", "fd7a:115c:a1e0::/48")))


def overlay(host):
    if not isinstance(host, str) or "%" in host:
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    return str(ip) if any(ip in net for net in NETWORKS) else None


def relay_command(action, desktop, port, phone="", pin="", boot=False, *, binding=None):
    # No third-party packages, SSH credentials, pairing secrets or private keys
    # cross this boundary. Encode both the bundled program and its fixed inputs.
    if action not in {"ensure", "retire", "cleanup", "inventory", "check", "install", "start", "stop", "restart", "status", "uninstall"}:
        raise ValueError("Unsupported relay operation")
    if action != "inventory" and (not overlay(desktop) or type(port) is not int or not 1024 <= port <= 65535):
        raise ValueError("Select a saved Tailscale pairing")
    if action not in ("status", "inventory") and (not overlay(phone) or (":" in desktop) != (":" in phone)
                               or overlay(phone) == overlay(desktop)):
        raise ValueError("Enter the phone’s Tailscale address in the same IP family")
    request = dict(action=action, config=dict(desktop=overlay(desktop), port=port, phone=overlay(phone)),
                   pin=pin, boot=boot, binding=binding)
    source = Path(__file__).with_name("relay").joinpath("stellar_relay.py").read_bytes()
    payload = base64.b64encode(zlib.compress(source, 9)).decode()
    args = base64.b64encode(json.dumps(request).encode()).decode()
    program = f"""import base64, json, zlib
try:
    src=zlib.decompress(base64.b64decode('{payload}'))
    ns={{'__name__':'relay'}}
    exec(compile(src,'stellar_relay.py','exec'),ns)
    result=ns['manage'](json.loads(base64.b64decode('{args}')),src)
except Exception as exc:
    result={{'error':str(exc)[:350]}}
print('STELLAR-RELAY '+json.dumps(result))"""
    return "/usr/bin/python3 -I -c " + shlex.quote(program)


def execute(session, command):
    if not session.is_alive():
        raise RuntimeError("SSH disconnected")
    if hasattr(session, "inspect"):
        output = session.inspect(command, 60)
    else:
        from forward_diagnostics import master_inspect
        output = master_inspect(session.host_config, command, 60)
    return parse_reply(output)


def parse_reply(output):
    marker = "STELLAR-RELAY "
    line = next((line for line in reversed(output.splitlines()) if line.startswith(marker)), None)
    if not line:
        raise RuntimeError("Relay did not respond. Check Python 3.10+ and systemd --user.")
    result = json.loads(line[len(marker):])
    if not isinstance(result, dict) or "error" in result:
        raise RuntimeError(str(result.get("error") if isinstance(result, dict) else "Invalid relay response"))
    if result.get("listen") and not overlay(result["listen"]):
        raise RuntimeError("Unexpected relay address")
    return result


def sample_command(port, desktop, phone, pin):
    """Read only this pairing's counters. The full manager handles any repair."""
    args = base64.b64encode(json.dumps([str(port), desktop, phone, pin]).encode()).decode()
    program = f"""import base64,json,pathlib,subprocess
key,desktop,phone,pin=json.loads(base64.b64decode('{args}'))
root=pathlib.Path.home()/'.local/share/stellar-relay/shared'
try:
    entry=json.loads((root/'routes.json').read_text())[key]
    snap=json.loads((root/'status.json').read_text())
    counters=snap['ports'][key]
    pid=subprocess.check_output(['systemctl','--user','show','stellar-relay.service','-p','MainPID','--value'],text=True)
    if (str(snap['pid'])!=pid.strip() or counters['revision']!=entry['revision'] or
            [entry['desktop'],entry['phone'],entry['pin']]!=[desktop,phone,pin]):
        raise ValueError()
    result=dict(installed=True,phone=phone,listen=entry['listen'],stats=counters,version=snap['version'])
except Exception:
    result=dict(recheck=True)
print('STELLAR-RELAY '+json.dumps(result))"""
    return "/usr/bin/python3 -I -c " + shlex.quote(program)
