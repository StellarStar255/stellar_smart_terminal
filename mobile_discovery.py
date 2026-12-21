"""Discovery for a single explicitly shared, remembered phone."""
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading

from app_logging import get_logger

logger = get_logger(__name__)
SERVICE = "_stellar-term._tcp.local."


def tailscale_binary():
    if sys.platform == "darwin":
        paths = ["/Applications/Tailscale.app/Contents/MacOS/Tailscale",
                 "/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale"]
    elif sys.platform == "win32":
        paths = [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale/tailscale.exe"]
    else:
        paths = ["/usr/bin/tailscale", "/usr/local/bin/tailscale", "/snap/bin/tailscale"]
    return next((str(path) for path in paths if Path(path).is_file()), None)


def ping_route(output):
    # The first pong can be relayed even when later ones are direct.
    route = None
    for via in re.findall(r"^pong from .* via (\S+) in ", output, re.MULTILINE):
        if via.startswith(("DERP(", "peer-relay(")):
            route = "relay"
            continue
        host, _, port = via.rpartition(":")
        try:
            if port.isdecimal() and ipaddress.ip_address(host.strip("[]")):
                route = "direct"
        except ValueError:
            continue
    return route


def transport_path(output):
    via = re.findall(r"^pong from .* via (\S+) in ", output, re.MULTILINE)
    if not via:
        return ""
    if re.fullmatch(r"DERP\([a-z0-9-]{1,12}\)", via[-1]):
        return via[-1]
    if via[-1].startswith("peer-relay("):
        return "peer-relay"
    return "direct" if ping_route(output) == "direct" else ""


def tailscale_dns(host):
    # Only query the local client, never enumerate peers or use the shell.
    binary = tailscale_binary()
    if binary is None:
        return ""
    try:
        data = subprocess.check_output([binary, "status", "--json", "--peers=false"],
                                       stderr=subprocess.DEVNULL, timeout=4,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        node = json.loads(data)["Self"]
        name = node["DNSName"].rstrip(".").lower()
        if host in node["TailscaleIPs"] and re.fullmatch(r"[a-z0-9.-]{1,245}\.ts\.net", name):
            return name
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return ""


class Advertisement:
    def __init__(self, host, port, pin, kind):
        self.closed = threading.Event()
        self.dns = ""
        if kind != "loopback":
            threading.Thread(target=self._publish, args=(host, port, pin, kind), daemon=True).start()

    def close(self):
        self.closed.set()

    def _publish(self, host, port, pin, kind):
        if kind == "tailscale":
            self.dns = tailscale_dns(host)
            return
        try:
            from zeroconf import IPVersion, ServiceInfo, Zeroconf
            # No device names, credentials, pane names or terminal content in DNS.
            tag = "st-" + pin[:20]
            ip = ipaddress.ip_address(host)
            info = ServiceInfo(SERVICE, tag + "." + SERVICE, port=port,
                               addresses=[ip.packed],
                               server=tag + ".local.", properties={"ip": host, "port": str(port)})
            if self.closed.is_set():
                return
            with Zeroconf(interfaces=[host], ip_version=IPVersion.V6Only if ip.version == 6 else IPVersion.V4Only) as zc:
                zc.register_service(info)
                self.closed.wait()
                zc.unregister_service(info)
        except Exception:
            logger.warning("Bonjour unavailable. Direct phone connections remain available.", exc_info=True)
