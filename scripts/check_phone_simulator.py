"""Run the phone client against two synthetic Qt peers on a booted iPhone simulator."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]


def peer(folder):
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    sys.path.insert(0, str(ROOT))
    from PyQt6.QtCore import QSettings, QTimer
    from PyQt6.QtWidgets import QApplication, QMainWindow, QWidget
    import pyte
    from terminal_screen import CompatibleHistoryScreen
    import mobile_terminal as mobile

    app = QApplication([])
    mobile.addresses = lambda: ["127.0.0.1"]
    mobile.pairing_file = lambda: folder / "phone.json"
    mobile.safety_store = lambda: QSettings(str(folder / "settings.ini"), QSettings.Format.IniFormat)
    owner = QMainWindow()
    panes = []
    owner._owns_terminal = lambda item: item in panes
    for name in ("Birch", "Maple"):
        pane = QWidget(owner)
        pane._working_dir = name
        pane._backend = SimpleNamespace()
        pane._cleaned_up = False
        pane.is_running = lambda: True
        pane.get_cwd = lambda: None
        pane.screen = SimpleNamespace(display=[name])
        pane._screen_lock = threading.Lock()
        pane._write_to_backend = lambda data: (folder / "unexpected-write").touch() is None
        panes.append(pane)
    panes[0].screen = CompatibleHistoryScreen(60, 6, history=300)
    stream = pyte.Stream(panes[0].screen)
    stream.feed("".join(f"Birch row {i}\r\n" for i in range(245)))
    panes[0]._command_marks = [30, 200]
    stream.feed("Error: book not found\r\nContinue [y/n]\r\n")
    dialog = mobile.Pairing(owner, panes[0])
    if folder.name == "south":
        # Drop the transport after the synthetic backend consumes the bytes
        # but before the peer can deliver either acknowledgement.
        expected = [b"first sample", b"second sample", b"\r"]

        def consume(data):
            if not expected or data != expected.pop(0):
                (folder / "unexpected-write").touch()
                return False
            if len(expected) != 1:
                dialog.phone.abort()
            if not expected:
                (folder / "consumed").touch()
            return True

        panes[0]._write_to_backend = consume
    dialog.scrollback.setChecked(True)
    dialog.targets[secrets.token_hex(12)] = (owner, panes[1], panes[1]._backend)
    dialog.show()
    dialog.listen()
    assert dialog.server.serverAddress().isLoopback()
    dialog.remember.setChecked(True)
    cert = dialog.server.sslConfiguration().localCertificate().toDer()
    invite = dict(v=1, host="127.0.0.1", port=dialog.server.serverPort(),
                  pin=hashlib.sha256(bytes(cert)).hexdigest(), secret=dialog.secret)
    pending = folder / "invite.tmp"
    pending.write_text(json.dumps(invite))
    pending.replace(folder / "invite")
    counter = 0

    def tick():
        nonlocal counter
        if dialog.phone and not dialog.approved and not dialog.persistent:
            dialog.approve()
            dialog.control.setChecked(True)
            dialog.hide()
        if dialog.approved:
            counter += 1
            stream.feed(f"\rBirch {counter}")
            dialog.refresh()

    timer = QTimer()
    timer.timeout.connect(tick)
    timer.start(100)
    QTimer.singleShot(240000, app.quit)
    app.exec()


def sim(*args):
    return subprocess.check_output(["xcrun", "simctl", *args], text=True, timeout=35).strip()


def check(folder, *, scene=False, overview=False):
    devices = json.loads(sim("list", "devices", "booted", "-j"))["devices"]
    phones = [dev["udid"] for group in devices.values() for dev in group
              if "iPhone" in dev.get("deviceTypeIdentifier", "")]
    device = os.getenv("SIMULATOR_UDID") or next(iter(phones), None)
    if device not in phones:
        raise SystemExit("Boot an iPhone simulator first (optionally set SIMULATOR_UDID).")
    bundle = "dev.stellar.smartterminal.check" + secrets.token_hex(8)
    project = folder / "ios"
    shutil.copytree(ROOT / "ios", project, ignore=shutil.ignore_patterns("build", "xcuserdata"))
    source = project / "TerminalPhone"
    entry = source / "TerminalPhone.swift"
    text = entry.read_text()
    if overview:
        assert text.count("link.startOnce()") == 1
        entry.write_text(text.replace("link.startOnce()", "Task { await checkOverview() }"))
    elif scene:
        assert text.count("link.startOnce()") == 1
        entry.write_text(text.replace("link.startOnce()", "link.startSceneCheck()"))
    else:
        assert text.count("WindowGroup { Console() }") == 1
        entry.write_text(text.replace("WindowGroup { Console() }",
                                      'WindowGroup { Text("Checking").task { await Link().runChecks() } }'))
    peers = (folder / "north", folder / "south")
    services = []
    try:
        suite = (ROOT / "tests" / ("PhoneOverviewChecks.swift" if overview else "PhoneChecks.swift")).read_text()
        for path, key in zip(peers, ("TEST_INVITATION", "OTHER_INVITATION")):
            path.mkdir()
            service = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--peer", str(path)])
            services.append(service)
            for _ in range(100):
                if (path / "invite").exists() or service.poll() is not None:
                    break
                time.sleep(.1)
            suite = suite.replace(key, (path / "invite").read_text())
        with (entry if overview else source / "Link.swift").open("a") as link:
            link.write("\n" + suite)
        build = folder / "build"
        subprocess.run(["xcodebuild", "-quiet", "-project", str(project / "TerminalPhone.xcodeproj"),
                        "-scheme", "TerminalPhone", "-destination", "id=" + device,
                        "-derivedDataPath", str(build), "PRODUCT_BUNDLE_IDENTIFIER=" + bundle,
                        "build"], check=True, timeout=150)
        sim("install", device, str(build / "Build/Products/Debug-iphonesimulator/TerminalPhone.app"))
        try:
            result = Path(sim("get_app_container", device, bundle, "data")) / "Documents/result"
            stages = [f"cycle{i}" for i in range(8)] if scene else ([] if overview else ["paired"])
            for stage in [*stages, "PASS"]:
                sim("launch", device, bundle)
                for _ in range(1100 if overview else 300):
                    if result.exists() and result.read_text() == stage:
                        break
                    time.sleep(.1)
                else:
                    raise RuntimeError("Failed after " + (result.read_text() if result.exists() else "launch"))
                assert not any((path / "unexpected-write").exists() for path in peers)
                if stage == "PASS" and not scene and not overview:
                    assert (peers[1] / "consumed").exists()
                print(stage, flush=True)
                if scene and stage != "PASS":
                    sim("launch", device, "com.apple.Preferences")
                    time.sleep(1.3)
                else:
                    sim("terminate", device, bundle)
        finally:
            sim("uninstall", device, bundle)
    finally:
        for service in services:
            service.terminate()
            service.wait(timeout=10)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--peer"]:
        peer(Path(sys.argv[2]))
    else:
        with tempfile.TemporaryDirectory(prefix="terminal-check-") as temp:
            check(Path(temp), scene="--scene" in sys.argv[1:], overview="--overview" in sys.argv[1:])
