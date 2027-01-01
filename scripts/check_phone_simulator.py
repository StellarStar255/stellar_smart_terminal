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


def peer(folder, *, stress=False, relay=False, soak=False):
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    sys.path.insert(0, str(ROOT))
    from PyQt6.QtCore import QSettings, QTimer
    from PyQt6.QtWidgets import QApplication, QMainWindow, QWidget
    import pyte
    from terminal_screen import CompatibleHistoryScreen
    import mobile_terminal as mobile

    app = QApplication([])
    windows = "--windows" in sys.argv
    host = "::1" if folder.name == "south" else "127.0.0.1"
    mobile.addresses = lambda: [host]
    from scripts.phone_test_vault import TestVault
    vault = TestVault()
    mobile.mobile_keys._backend = lambda: vault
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
    if stress:
        # Each write must reach its original synthetic pane, in order, exactly once.
        expected = [(index % 2, bytes([byte])) for index in range(120)
                    for byte in f"leaf{index:04d}\r".encode()]

        def consume_at(index, data):
            if not expected or (index, data) != expected.pop(0):
                (folder / "unexpected-write").touch()
                return False
            if not expected:
                (folder / "consumed").touch()
            return True

        for index, pane in enumerate(panes):
            pane._write_to_backend = lambda data, i=index: consume_at(i, data)
    elif folder.name == "south":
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
    elif not soak and not relay:
        panes[1].screen = CompatibleHistoryScreen(60, 6, history=20)
        application = pyte.Stream(panes[1].screen)
        application.feed("\x1b[?1049h\x1b[?1000h\x1b[?1006hMaple current")
        up, down = b"\x1b[<64;31;4M" * 3, b"\x1b[<65;31;4M" * 3
        events = [(up, "earlier"), (down, "current")] * 11
        events += [(up, "earlier"), (up, "oldest"), (down, "earlier"), (down, "current")]

        panes[1]._mouse_click_forward_enabled = True
        events += [(up, "earlier"), (b"\x1b[<0;7;1M\x1b[<0;7;1m", "current")]
        panes[1]._phone_input = mobile.InputTurn(panes[1]._backend, None, True, protected_until=0)
        first_input = [b"sprout", b"m", b"aple", b"\r"]
        change = dialog.change_input_owner

        def change_before_first_claim(term, message):
            dialog.change_input_owner = change
            term._phone_input = mobile.InputTurn(term._backend, None, True, protected_until=0)
            return change(term, message)

        dialog.change_input_owner = change_before_first_claim

        def wheel(data):
            if first_input:
                if data != first_input.pop(0):
                    (folder / "unexpected-write").touch()
                    return False
                return True
            if not events or events[0][0] != data:
                (folder / "unexpected-write").touch()
                return False
            application.feed("\rMaple " + events.pop(0)[1])
            return True

        panes[1]._write_to_backend = wheel
    # Reject the first attachment and interrupt a second pane mid-batch.
    replies = [False, True, False, True, True, True, True, True]

    tokens = []

    def image_reply(socket, payload):
        data = bytes(payload)
        if not replies or data[:28] != dialog.selected.encode() + b"STI1" or data[44:] != b"Maple":
            (folder / "unexpected-write").touch()
            return
        token = data[28:44]
        # Same JPEG at distinct positions must get distinct IDs. Retries retain theirs.
        repeat = {3: 2, 7: 0}.get(len(tokens))
        if (token in tokens if repeat is None else token != tokens[repeat]):
            (folder / "unexpected-write").touch()
        tokens.append(token)
        socket.sendTextMessage(json.dumps({"accepted": replies.pop(0)}))

    dialog.receive_image = image_reply
    dialog.scrollback.setChecked(True)
    dialog.targets[secrets.token_hex(12)] = (owner, panes[1], panes[1]._backend)
    if windows:
        # Two same-named folders, only the second can launch. Never start a real process.
        owners = [QMainWindow(), QMainWindow()]
        for index, window in enumerate(owners):
            path = folder.resolve() / str(index) / "Gallery"
            path.mkdir(parents=True)
            window._window_cwd = str(path)
            window.tab_terminals = {}
        panel = SimpleNamespace(_ordered_main_windows=lambda app: owners, _folder_aliases={}, _folder_key=lambda w: "")
        owner._iter_navigators = lambda: [panel]
        destination = owners[1]
        destination.local_presets = [dict(name="Draw", commands=["echo line", "echo curve"])]
        destination.presets = [dict(name="Palette", commands=["echo blue"])]
        mobile.phone_input_program = lambda term: "shell"
        mobile.preset_shell_directory = lambda backend: destination._window_cwd
        destination.active_terminal = None
        destination.tab_widget = SimpleNamespace(currentWidget=lambda: None, tabText=lambda i: "Sketch")
        destination._owns_terminal = lambda term: term.parent() is destination

        def add_tab(**kwargs):
            index = len(destination.tab_terminals)
            child = QWidget(destination)
            child._backend = None
            child._cleaned_up = False
            child._screen_lock = threading.Lock()
            child.get_split_label = lambda: None
            child.is_running = lambda: True
            child.is_starting = lambda: False
            child.screen = SimpleNamespace(display=[f"Sketch {index}"])

            def start(command, cwd):
                assert cwd == destination._window_cwd
                child._backend = SimpleNamespace()
                # Alternate which arrives first: the screen or the creation receipt.
                if index % 2:
                    child._screen_lock.acquire()
                    QTimer.singleShot(80, child._screen_lock.release)
                (folder / "consumed").write_text(str(index + 1))

            def write(data):
                if index != 0 or data != b"echo line\recho curve\r" or (folder / "drawn").exists():
                    (folder / "unexpected-write").touch()
                    return False
                (folder / "drawn").touch()
                destination.local_presets = [dict(name="Draw", commands=["echo circle"])]
                return True

            child._write_to_backend = write
            child.start_process = start
            destination.tab_terminals[index] = [child]
            return index

        destination._add_new_tab = add_tab
        dialog.multiple.setChecked(True)
        dialog.window_list.setChecked(True)
    dialog.show()
    dialog.listen()
    assert dialog.server.serverAddress().isLoopback()
    if relay:
        dialog.host.addItem("100.94.1.10")
        dialog.host.setCurrentText("100.94.1.10")
        dialog.relay_routes = [dict(host=ip, desktop="100.94.1.10", enabled=True)
                               for ip in ("100.94.1.11", "100.94.1.12")]
        mobile.addresses = lambda: ["100.94.1.10"]
    dialog.remember.setChecked(True)
    cert = dialog.server.sslConfiguration().localCertificate().toDer()
    invite = dict(v=1, host=dialog.host.currentText(), port=dialog.server.serverPort(),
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
            if windows:
                dialog.share_presets.setChecked(True)
                dialog.launch.setChecked(True)
                dialog.add_project(destination._window_cwd)
            dialog.hide()
        if dialog.approved:
            if relay and dialog.economy_frames and not (folder / "economy").exists():
                (folder / "economy").touch()
            counter += 1
            if stress or soak:
                stream.feed((f"Birch {counter} " + "leaf " * 9 + "\r\n") * 8)
                panes[1].screen.display = [f"Maple {counter} " * 8] * 60
            else:
                stream.feed(f"\rBirch {counter}")
            dialog.refresh()

    timer = QTimer()
    timer.timeout.connect(tick)
    timer.start(30 if stress or soak else 100)
    QTimer.singleShot(720000 if soak or relay else 240000, app.quit)
    app.exec()


def sim(*args, timeout=35):
    return subprocess.check_output(["xcrun", "simctl", *args], text=True, timeout=timeout).strip()


def relay_paths(port):
    """The simulator sees three different handshake latencies, all on loopback."""
    import asyncio
    import socket

    async def forward(reader, writer, delay):
        from relay.stellar_relay import Forwarder
        pipe = Forwarder(dict(phone="127.0.0.1", desktop="127.0.0.1", listen="127.0.0.1", port=port), None)
        await asyncio.sleep(delay)
        await pipe.handle(reader, writer)

    async def start():
        servers = []
        for pause in (.47, .005, .12):
            servers.append(await asyncio.start_server(
                lambda r, w, d=pause: forward(r, w, d), "127.0.0.1", 0))
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        print(*(s.sockets[0].getsockname()[1] for s in servers), dead.getsockname()[1], flush=True)
        await asyncio.Event().wait()

    sys.path.insert(0, str(ROOT))
    asyncio.run(start())


def wait_for_invite(service, folder, timeout=60):
    """Cold simulator hosts may take longer than ten seconds to load Qt."""
    invite = folder / "invite"
    deadline = time.monotonic() + timeout
    while True:
        code = service.poll()
        if code is not None:
            raise RuntimeError(f"{folder.name} pairing service exited with status {code}")
        if invite.exists():  # The peer publishes by atomic rename.
            return invite.read_text(encoding="utf-8")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{folder.name} pairing service not ready within {timeout}s")
        time.sleep(.1)


def check(folder, *, scene=False, overview=False, stress=False, relay=False, soak=False):
    # --soak retains the real Console and measures the same process across reconnects.
    scene = scene or soak
    windows = "--windows" in sys.argv
    route_cycles = 100 if relay and "--repeat" in sys.argv else 2
    cycles = 24 if soak else 9
    if sum((scene, overview, stress, relay, windows)) > 1:
        raise SystemExit("Choose one of --scene, --overview, --relay, --windows or --stress")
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
        method = "runWindows" if windows else "runRelay" if relay else "runStress" if stress else "runChecks"
        entry.write_text(text.replace("WindowGroup { Console() }",
                                      'WindowGroup { Text("Checking").task { await Link().' + method + '() } }'))
    peers = (folder / "north", folder / "south")
    services = []
    try:
        suite = (ROOT / "tests" / ("PhoneOverviewChecks.swift" if overview else "PhoneChecks.swift")).read_text()
        if relay:
            suite = (ROOT / "tests/PhoneRelayChecks.swift").read_text()
        # A cold simulator build can outlast both the peer and the pairing invite.
        # Load ephemeral values from the installed test app's sandbox at launch.
        suite = """
private let trialSettings = try! JSONDecoder().decode(
    [String: String].self,
    from: Data(contentsOf: URL.documentsDirectory.appending(path: "trial.json")))
""" + suite
        for key in ("TEST_INVITATION", "OTHER_INVITATION"):
            suite = suite.replace(f'#"{key}"#', f'trialSettings["{key}"]!')
        if relay:
            for key in ("SLOW_PORT", "FAST_PORT", "BACKUP_PORT", "DEAD_PORT"):
                suite = suite.replace(key, f'Int(trialSettings["{key}"]!)!')
            suite = suite.replace("ROUTE_CYCLES", str(route_cycles))
            link_file = source / "Link.swift"
            content = link_file.read_text().replace("ProcessInfo.processInfo.isLowPowerModeEnabled",
                                                    "TrialRoutes.lowPower")
            # Dropping metadata with an installed callback reports cancellation immediately.
            # Simulate silence before registering any network callback.
            probe = "let metadata = NWProtocolWebSocket.Metadata(opcode: .ping)"
            assert content.count(probe) == 1
            content = content.replace(probe, """if TrialRoutes.dropResumeProbe {
            TrialRoutes.dropResumeProbe = false
            return
        }
        """ + probe)
            login = "self.send(login, on: ws)"
            assert content.count(login) == 1
            content = content.replace(login, """if TrialRoutes.interruptNextLogin {
                        TrialRoutes.interruptNextLogin = false
                        ws.cancel()
                        return
                    }
                    """ + login)
            assert content.count("NWConnection(to: .url(url)") == 1
            link_file.write_text(content.replace("NWConnection(to: .url(url)",
                                                 "NWConnection(to: .url(TrialRoutes.local(url))"))
        with (entry if overview else source / "Link.swift").open("a") as link:
            link.write("\n" + suite)
        build = folder / "build"
        subprocess.run(["xcodebuild", "-quiet", "-project", str(project / "TerminalPhone.xcodeproj"),
                        "-scheme", "TerminalPhone", "-destination", "id=" + device,
                        "-derivedDataPath", str(build), "PRODUCT_BUNDLE_IDENTIFIER=" + bundle,
                        "build"], check=True, timeout=360)
        # Cold hosted simulators can spend over 35 seconds installing the first app.
        sim("install", device, str(build / "Build/Products/Debug-iphonesimulator/TerminalPhone.app"),
            timeout=150)
        try:
            result = Path(sim("get_app_container", device, bundle, "data")) / "Documents/result"
            settings = {}
            for path, key in zip(peers, ("TEST_INVITATION", "OTHER_INVITATION")):
                if windows and path != peers[0]:
                    break
                path.mkdir()
                command = [sys.executable, str(Path(__file__).resolve()), "--peer", str(path)]
                if windows:
                    command.append("--windows")
                if relay:
                    command.append("--relay")
                if soak:
                    command.append("--soak")
                service = subprocess.Popen(command + (["--stress"] if stress else []))
                services.append(service)
                invitation = wait_for_invite(service, path)
                settings[key] = invitation
                if relay:
                    port = json.loads(invitation)["port"]
                    paths = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--paths", str(port)],
                                             stdout=subprocess.PIPE, text=True)
                    services.append(paths)
                    ports = paths.stdout.readline().split()
                    settings.update(zip(("SLOW_PORT", "FAST_PORT", "BACKUP_PORT", "DEAD_PORT"), ports, strict=True))
                    break
            result.with_name("trial.json").write_text(json.dumps(settings), encoding="utf-8")
            stages = [f"cycle{i}" for i in range(cycles)] if scene else ([] if overview or stress or relay or windows else ["paired"])
            started = time.monotonic()
            first_pid = None
            for stage in [*stages, "PASS"]:
                launch = sim("launch", device, bundle, *(["-SoakCycles", str(cycles)] if soak else []))
                if soak:
                    pid = int(launch.split()[-1])
                    first_pid = first_pid or pid
                    assert pid == first_pid, "unexpected process restart"
                limit = 110 + 4 * route_cycles if relay else 110 if overview or stress else 60
                for tick in range(limit * 10):
                    if result.exists() and result.read_text() == stage:
                        break
                    if tick % 10 == 0:
                        try:
                            os.kill(int(launch.split()[-1]), 0)
                        except ProcessLookupError as exc:
                            last = result.read_text() if result.exists() else "launch"
                            raise RuntimeError("Simulator app exited after " + last) from exc
                    time.sleep(.1)
                else:
                    raise RuntimeError("Failed after " + (result.read_text() if result.exists() else "launch"))
                assert not any((path / "unexpected-write").exists() for path in peers)
                if stage == "PASS" and relay:
                    assert (peers[0] / "economy").exists(), "Missing low power frame acknowledgement"
                if stage == "PASS" and not scene and not overview and not relay:
                    assert (peers[0 if stress or windows else 1] / "consumed").exists()
                if windows:
                    assert (peers[0] / "consumed").read_text() == "5"
                    assert (peers[0] / "drawn").exists()
                if soak:
                    stats = subprocess.check_output(["ps", "-p", str(pid), "-o", "time=,rss="], text=True).split()
                    print(f"elapsed={time.monotonic()-started:.2f} cpu={stats[0]} rssKiB={stats[1]}", flush=True)
                print(stage, flush=True)
                if scene and stage != "PASS":
                    sim("launch", device, "com.apple.Preferences")
                    time.sleep(32 if not soak and stage == "cycle8" else 1.3)
                else:
                    sim("terminate", device, bundle)
        finally:
            sim("uninstall", device, bundle)
    finally:
        for service in services:
            service.terminate()
            service.wait(timeout=10)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--paths"]:
        relay_paths(int(sys.argv[2]))
    elif sys.argv[1:2] == ["--peer"]:
        peer(Path(sys.argv[2]), stress="--stress" in sys.argv, relay="--relay" in sys.argv, soak="--soak" in sys.argv)
    else:
        with tempfile.TemporaryDirectory(prefix="terminal-check-") as temp:
            check(Path(temp), scene="--scene" in sys.argv[1:], overview="--overview" in sys.argv[1:],
                  stress="--stress" in sys.argv[1:], relay="--relay" in sys.argv[1:], soak="--soak" in sys.argv[1:])
