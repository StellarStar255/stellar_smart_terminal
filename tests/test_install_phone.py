import pytest

from scripts import install_phone


def phone(name="orchard", transport="wired", reality="physical", paired="paired"):
    return {
        "identifier": name,
        "hardwareProperties": {"reality": reality, "productType": "iPhone", "udid": name + "-usb"},
        "connectionProperties": {"transportType": transport, "pairingState": paired},
        "deviceProperties": {"developerModeStatus": "enabled"},
    }


def test_select_only_paired_usb_iphone():
    devices = [phone(transport="localNetwork"), phone(reality="simulated"), phone(paired="unpaired")]
    with pytest.raises(SystemExit):
        install_phone.choose(devices, None)
    devices.append(phone())
    assert install_phone.choose(devices, None) == "orchard-usb"
    devices.append(phone("grove"))
    with pytest.raises(SystemExit):
        install_phone.choose(devices, None)
    assert install_phone.choose(devices, "grove-usb") == "grove-usb"
    with pytest.raises(SystemExit):
        install_phone.choose(devices, "absent")


@pytest.mark.parametrize("state", [{}, {"passcodeRequired": True, "unlockedSinceBoot": True},
                                  {"passcodeRequired": False, "unlockedSinceBoot": False}])
def test_locked_or_unknown_never_installs(monkeypatch, state):
    monkeypatch.setattr(install_phone, "device_info", lambda *args: state)
    with pytest.raises(SystemExit):
        install_phone.check_lock("orchard")


def test_unlocked_phone(monkeypatch):
    monkeypatch.setattr(install_phone, "device_info",
                        lambda *args: {"passcodeRequired": False, "unlockedSinceBoot": True})
    install_phone.check_lock("orchard")


@pytest.mark.parametrize("relock", [True, False])
def test_update_rechecks_lock_and_launches_only_after_install(tmp_path, monkeypatch, relock):
    import plistlib
    import sys

    monkeypatch.setattr(sys, "argv", ["install_phone.py", "--team", "ABCDE12345"])
    monkeypatch.setattr(install_phone.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(install_phone.time, "sleep", lambda _: None)
    operations = []
    locks = iter([False, relock])

    def info(*args):
        if args[0] == "list":
            return {"devices": [phone()]}
        assert args[2] == "lockState"
        return {"passcodeRequired": next(locks), "unlockedSinceBoot": True}

    def run(cmd, **kwargs):
        if cmd[0] == "codesign":
            operations.append("verify")
            return
        assert cmd[0] == "xcodebuild"
        settings = dict(item.split("=", 1) for item in cmd if isinstance(item, str) and "=" in item)
        app = cmd[cmd.index("-derivedDataPath") + 1] / "Build/Products/Release-iphoneos/TerminalPhone.app"
        app.mkdir(parents=True)
        metadata = plistlib.loads(install_phone.Path(settings["INFOPLIST_FILE"]).read_bytes())
        metadata.update(CFBundleIdentifier=install_phone.BUNDLE, CFBundleVersion=settings["CURRENT_PROJECT_VERSION"],
                        CFBundleShortVersionString=settings["MARKETING_VERSION"])
        (app / "Info.plist").write_bytes(plistlib.dumps(metadata))
        operations.append("build")

    def output(*args):
        if args[0] == "git":
            return "abc1234" if args[1] == "rev-parse" else ""
        assert args[:3] == ("xcrun", "devicectl", "device")
        operations.append(args[3:5])
        return "TerminalPhone.app/TerminalPhone"

    monkeypatch.setattr(install_phone, "device_info", info)
    monkeypatch.setattr(install_phone.subprocess, "run", run)
    monkeypatch.setattr(install_phone, "output", output)
    if relock:
        with pytest.raises(SystemExit):
            install_phone.main()
        assert operations == ["build", "verify"]
    else:
        install_phone.main()
        assert operations == ["build", "verify", ("install", "app"), ("process", "launch"), ("info", "processes")]
