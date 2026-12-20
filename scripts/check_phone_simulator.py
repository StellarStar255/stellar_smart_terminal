"""Run the phone client against a synthetic Qt peer on a booted iPhone simulator."""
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
    dialog = mobile.Pairing(owner, panes[0])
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
            panes[0].screen.display = [f"Birch {counter}"]
            dialog.refresh()

    timer = QTimer()
    timer.timeout.connect(tick)
    timer.start(100)
    QTimer.singleShot(240000, app.quit)
    app.exec()


def sim(*args):
    return subprocess.check_output(["xcrun", "simctl", *args], text=True, timeout=35).strip()


def check(folder):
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
    assert text.count("WindowGroup { Console() }") == 1
    entry.write_text(text.replace("WindowGroup { Console() }",
                                  'WindowGroup { Text("Checking").task { await Link().runChecks() } }'))
    service = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--peer", str(folder)])
    try:
        for _ in range(100):
            if (folder / "invite").exists() or service.poll() is not None:
                break
            time.sleep(.1)
        suite = (ROOT / "tests/PhoneChecks.swift").read_text()
        with (source / "Link.swift").open("a") as link:
            link.write("\n" + suite.replace("TEST_INVITATION", (folder / "invite").read_text()))
        build = folder / "build"
        subprocess.run(["xcodebuild", "-quiet", "-project", str(project / "TerminalPhone.xcodeproj"),
                        "-scheme", "TerminalPhone", "-destination", "id=" + device,
                        "-derivedDataPath", str(build), "PRODUCT_BUNDLE_IDENTIFIER=" + bundle,
                        "build"], check=True, timeout=150)
        sim("install", device, str(build / "Build/Products/Debug-iphonesimulator/TerminalPhone.app"))
        try:
            result = Path(sim("get_app_container", device, bundle, "data")) / "Documents/result"
            for stage in ("paired", "PASS"):
                sim("launch", device, bundle)
                for _ in range(300):
                    if result.exists() and result.read_text() == stage:
                        break
                    time.sleep(.1)
                else:
                    raise RuntimeError("Failed after " + (result.read_text() if result.exists() else "launch"))
                assert not (folder / "unexpected-write").exists()
                sim("terminate", device, bundle)
                print(stage, flush=True)
        finally:
            sim("uninstall", device, bundle)
    finally:
        service.terminate()
        service.wait(timeout=10)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--peer"]:
        peer(Path(sys.argv[2]))
    else:
        with tempfile.TemporaryDirectory(prefix="terminal-check-") as temp:
            check(Path(temp))
