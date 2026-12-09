"""Manual, bounded TCP diagnostics. Never create forwards or authenticate again."""
from dataclasses import dataclass
import ipaddress
import json
import shlex
import socket
import struct
import subprocess
import time

from i18n import t
import ssh_control


@dataclass(frozen=True)
class Check:
    status: str
    detail: str = ''


@dataclass(frozen=True)
class ForwardCheck:
    kind: str
    forward_state: str
    listen_host: str
    listen_port: int
    target_host: str
    target_port: int
    listener: Check
    target: Check


def parse_target(value: str) -> tuple:
    host, separator, port = str(value).strip().rpartition(':')
    if not separator or not host:
        raise ValueError(t('remote.fwd_probe_target_format'))
    ssh_control.forward_args(dict(type='L', bind_port=1, dest_host=host, dest_port=port))
    return host.strip().removeprefix('[').removesuffix(']'), int(port)


def _connect_host(host):
    host = host.removeprefix('[').removesuffix(']')
    return {'0.0.0.0': '127.0.0.1', '::': '::1'}.get(host, host)


def _tcp(host, port, timeout):
    try:
        with socket.create_connection((_connect_host(host), port), timeout=timeout):
            return Check('ok')
    except OSError as exc:
        return Check('failed', str(exc))


_REMOTE_PREFIX = 'STELLAR_TCP_RESULT='
_REMOTE_PROGRAM = '''import json, socket, sys
try:
    sock = socket.create_connection((sys.argv[1], int(sys.argv[2])), float(sys.argv[3]))
    sock.close()
    result = {'status': 'ok', 'detail': ''}
except (OSError, IOError) as error:
    result = {'status': 'failed', 'detail': str(error)}
print('STELLAR_TCP_RESULT=' + json.dumps(result))
'''


def master_inspect(cfg, command, timeout):
    ctl = ssh_control.control_path_for(cfg)
    identity = ssh_control._forward_socket_identity(ctl) if ctl else None
    if identity is None or not ssh_control.master_pid(cfg):
        raise RuntimeError(t('remote.fwd_master_gone'))
    proc = subprocess.run([
        'ssh', '-T', '-o', f'ControlPath={ctl}', '-o', 'ControlMaster=no',
        '-o', 'BatchMode=yes', '-o', 'ProxyCommand=false', '-o', 'ConnectTimeout=3',
        '-o', 'ConnectionAttempts=1', '-o', 'ClearAllForwardings=yes',
        '-o', 'RemoteCommand=none', '-o', 'LogLevel=ERROR',
        ssh_control.ssh_target(cfg), command],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=timeout)
    if ssh_control._forward_socket_identity(ctl) != identity:
        raise RuntimeError(t('remote.fwd_master_gone'))
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or b'').decode('utf-8', 'replace').strip()[-500:])
    if len(proc.stdout or b'') > 256 * 1024:
        raise RuntimeError(t('remote.fwd_discover_large'))
    return (proc.stdout or b'').decode('utf-8', 'replace')


def _remote_tcp(cfg, host, port, timeout, *, inspect=None):
    arguments = ' '.join(shlex.quote(str(value)) for value in (
        '-c', _REMOTE_PROGRAM, _connect_host(host), port, timeout))
    missing = _REMOTE_PREFIX + json.dumps({'status': 'unknown', 'detail': 'missing_probe_tool'})
    command = (
        f'if command -v python3 >/dev/null 2>&1; then exec python3 {arguments}; '
        f'elif command -v python >/dev/null 2>&1; then exec python {arguments}; '
        f'else printf "%s\\n" {shlex.quote(missing)}; fi')
    try:
        output = (inspect or (lambda cmd, limit: master_inspect(cfg, cmd, limit)))(command, timeout + 5)
        for line in reversed(output.splitlines()):
            if not line.startswith(_REMOTE_PREFIX):
                continue
            result = json.loads(line[len(_REMOTE_PREFIX):])
            if not isinstance(result, dict) or result.get('status') not in ('ok', 'failed', 'unknown'):
                break
            detail = str(result.get('detail') or '')[:500]
            if detail == 'missing_probe_tool':
                detail = t('remote.fwd_probe_missing_tool')
            return Check(result['status'], detail)
        return Check('unknown', t('remote.fwd_probe_remote_unavailable', error=''))
    except (OSError, subprocess.TimeoutExpired, ValueError, RuntimeError) as exc:
        return Check('unknown', t('remote.fwd_probe_remote_unavailable', error=str(exc)[:500]))


_LISTENERS_COMMAND = '''export LC_ALL=C
if command -v ss >/dev/null 2>&1; then
    printf 'STELLAR_LISTENERS=ss\\n'; ss -H -ltn | head -n 4097
elif command -v lsof >/dev/null 2>&1; then
    printf 'STELLAR_LISTENERS=lsof\\n'
    lsof -nP -a -iTCP -sTCP:LISTEN -Fn | awk '/^n/' | head -n 4097
elif command -v netstat >/dev/null 2>&1; then
    printf 'STELLAR_LISTENERS=netstat\\n'
    case $(uname -s) in
        Darwin|*BSD) netstat -an -p tcp ;;
        *) netstat -ant ;;
    esac | awk '$1 ~ /^tcp/ && $NF == "LISTEN"' | head -n 4097
else
    printf 'STELLAR_LISTENERS=unavailable\\n'
fi'''


def discover_listeners(inspect):
    """Read TCP listeners from this host's existing SSH command channel."""
    output = inspect(_LISTENERS_COMMAND, 8).splitlines()
    tool = None
    listeners = set()
    for line in output:
        if line.startswith('STELLAR_LISTENERS='):
            tool = line.partition('=')[2]
            continue
        fields = line.split()
        if tool == 'ss' and len(fields) >= 5 and fields[0] == 'LISTEN':
            endpoint = fields[3]
            separator = ':'
        elif tool == 'lsof' and line.startswith('n'):
            endpoint = line[1:]
            separator = ':'
        elif tool == 'netstat' and len(fields) >= 6 and fields[0].startswith('tcp') and fields[-1] == 'LISTEN':
            endpoint = fields[3]
            separator = '.' if ':' not in endpoint or endpoint.rsplit('.', 1)[-1].isdigit() else ':'
        else:
            continue
        address, _, port = endpoint.rpartition(separator)
        address = address.removeprefix('[').removesuffix(']')
        if not 1 <= len(port) <= 5 or not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535:
            continue
        if address != '*':
            try:
                address = str(ipaddress.ip_address(address))
            except ValueError:
                continue
        listeners.add((address, int(port)))
    if tool not in ('ss', 'netstat', 'lsof'):
        raise RuntimeError(t('remote.fwd_discover_unavailable'))
    if len(output) >= 4098:
        raise RuntimeError(t('remote.fwd_discover_large'))
    return sorted(listeners, key=lambda entry: (entry[1], entry[0]))


def _socks(host, port, target_host, target_port, timeout):
    greeting_ok = False
    deadline = time.monotonic() + timeout
    try:
        with socket.create_connection((_connect_host(host), port), timeout=timeout) as stream:
            def receive(count):
                data = b''
                while len(data) < count:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(t('remote.fwd_probe_socks_timeout'))
                    stream.settimeout(remaining)
                    chunk = stream.recv(count - len(data))
                    if not chunk:
                        raise OSError(t('remote.fwd_probe_socks_eof'))
                    data += chunk
                return data
            stream.sendall(b'\x05\x01\x00')
            if receive(2) != b'\x05\x00':
                raise OSError(t('remote.fwd_probe_bad_socks'))
            greeting_ok = True
            try:
                ip = ipaddress.ip_address(target_host)
            except ValueError:
                ip = None
            if ip is not None and not getattr(ip, 'scope_id', None):
                endpoint = (b'\x01' if ip.version == 4 else b'\x04') + ip.packed
            else:
                address = target_host.encode('ascii')
                if len(address) > 255:
                    raise ValueError(t('remote.fwd_probe_target_format'))
                endpoint = b'\x03' + bytes([len(address)]) + address
            stream.sendall(b'\x05\x01\x00' + endpoint + struct.pack('!H', target_port))
            header = receive(4)
            if header[0] != 5 or header[2] != 0:
                raise OSError(t('remote.fwd_probe_bad_socks'))
            if header[1] != 0:
                return Check('ok'), Check('failed', t('remote.fwd_probe_socks_rejected', code=header[1]))
            length = {1: 4, 4: 16}.get(header[3])
            if header[3] == 3:
                length = receive(1)[0]
            if length is None:
                raise OSError(t('remote.fwd_probe_bad_socks'))
            receive(length + 2)
            return Check('ok'), Check('ok')
    except (OSError, ValueError) as exc:
        if greeting_ok:
            return Check('ok'), Check('failed', str(exc))
        return Check('failed', str(exc)), Check('unknown', t('remote.fwd_probe_no_socks_path'))


def check_forward(cfg, spec, target=None, timeout=3.0, *, statuses=None,
                  remote_tcp=None) -> ForwardCheck:
    """Check listener and destination independently; only SOCKS confirms a CONNECT path.

    L: listener TCP locally, destination TCP from the existing SSH master.
    R: listener TCP from the SSH host, destination TCP from this computer.
    D: SOCKS5 greeting and CONNECT to the explicitly supplied destination.
    No application protocol requests or credentials are sent to the destination.
    """
    ssh_control.forward_args(spec)
    kind = str(spec.get('type') or 'L').upper()
    host, port = str(spec.get('bind_host') or '127.0.0.1').strip(), int(spec['bind_port'])
    if kind == 'D':
        if target is None:
            raise ValueError(t('remote.fwd_probe_target_format'))
        target_host, target_port = parse_target(target)
    else:
        target_host = str(spec.get('dest_host') or '127.0.0.1').strip()
        target_port = int(spec['dest_port'])
    state = (statuses or ssh_control.forward_statuses)(cfg, [spec])[0]
    remote_tcp = remote_tcp or _remote_tcp
    listener = Check('skipped', t('remote.fwd_probe_listener_unverified'))
    if kind == 'D':
        destination = Check('skipped', t('remote.fwd_probe_listener_unverified'))
        if state == 'running':
            listener, destination = _socks(host, port, target_host, target_port, timeout)
    elif kind == 'L':
        if state == 'running':
            listener = _tcp(host, port, timeout)
        destination = remote_tcp(cfg, target_host, target_port, timeout)
    else:
        if state == 'running':
            listener = remote_tcp(cfg, host, port, timeout)
        destination = _tcp(target_host, target_port, timeout)
    return ForwardCheck(kind, state, host, port, target_host, target_port, listener, destination)
