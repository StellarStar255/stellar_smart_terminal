"""Build and update Stellar Terminal on a paired USB iPhone without uninstalling it."""
import argparse
import datetime
import json
import os
import plistlib
import re
import subprocess
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = "dev.stellar.smartterminal.phone"


def output(*args, **kwargs):
    return subprocess.check_output(args, cwd=ROOT, encoding="utf-8", **kwargs).strip()


def device_info(*args):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "result.json"
        output("xcrun", "devicectl", *args, "--timeout", "30", "--json-output", path)
        return json.loads(path.read_text(encoding="utf-8"))["result"]


def choose(devices, wanted):
    phones = []
    for device in devices:
        hw, link = device["hardwareProperties"], device["connectionProperties"]
        if (hw.get("reality") == "physical" and hw.get("productType", "").startswith("iPhone")
                and link.get("transportType") == "wired" and link.get("pairingState") == "paired"
                and (not wanted or wanted in (hw.get("udid"), device["identifier"]))):
            phones.append(device)
    if len(phones) != 1:
        raise SystemExit("请用 USB 连接并信任一部 iPhone。多台设备请用 --device 指定 UDID。")
    phone = phones[0]
    if phone["deviceProperties"].get("developerModeStatus") == "disabled":
        raise SystemExit("请先开启 iPhone 开发者模式。")
    return phone["hardwareProperties"]["udid"]


def signing_team():
    certs = output("security", "find-certificate", "-a", "-c", "Apple Development", "-p")
    teams = set()
    for cert in re.findall(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", certs, re.S):
        subject = output("openssl", "x509", "-noout", "-subject", "-nameopt", "multiline", input=cert+"\n")
        teams.update(re.findall(r"organizationalUnitName\s*=\s*([A-Z0-9]{10})\b", subject))
    if len(teams) != 1:
        raise SystemExit("请用 --team 指定 Xcode 开发团队 ID。")
    return teams.pop()


def check_lock(udid):
    state = device_info("device", "info", "lockState", "--device", udid)
    if state.get("passcodeRequired") is not False or not state.get("unlockedSinceBoot"):
        raise SystemExit("手机已锁定或无法确认解锁状态，请解锁后重试。未安装。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device")
    parser.add_argument("--team", default=os.getenv("DEVELOPMENT_TEAM"))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="仅检查连接、签名团队和锁屏状态")
    modes.add_argument("--build-only", action="store_true", help="仅构建并验签，不安装")
    args = parser.parse_args()
    if Path("/Applications/Xcode.app/Contents/Developer").exists():
        os.environ.setdefault("DEVELOPER_DIR", "/Applications/Xcode.app/Contents/Developer")
    udid = choose(device_info("list", "devices")["devices"], args.device)
    team = args.team or signing_team()
    if not re.fullmatch("[A-Z0-9]{10}", team):
        raise SystemExit("开发团队 ID 格式错误。")
    if not args.build_only:
        check_lock(udid)
    if args.check:
        print("USB 连接、解锁状态和开发团队检查通过。")
        return
    version = re.search(r'^version = "([0-9.]+)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.M)[1]
    revision = output("git", "rev-parse", "--short", "HEAD")
    if output("git", "status", "--porcelain", "--", "ios"):
        revision += " + 本地修改"
    now = datetime.datetime.now().astimezone()
    derived = Path.home() / "Library/Caches/StellarTerminal/PhoneBuild"
    derived.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%Y-%m-%d %H:%M:%S %z")
    info = plistlib.loads((ROOT / "ios/Discovery.plist").read_bytes())
    number = str(int(now.timestamp()))
    info.update(StellarBuildTime=stamp, StellarRevision=revision)
    source = derived / "PhoneInfo.plist"
    source.write_bytes(plistlib.dumps(info))
    print(f"构建 {version} · {revision} · {stamp}", flush=True)
    subprocess.run(["xcodebuild", "-quiet", "-project", "ios/TerminalPhone.xcodeproj",
                    "-scheme", "TerminalPhone", "-configuration", "Release", "-destination", "id="+udid,
                    "-derivedDataPath", derived, "INFOPLIST_FILE="+str(source), "DEVELOPMENT_TEAM="+team,
                    "MARKETING_VERSION="+version, "CURRENT_PROJECT_VERSION="+number,
                    "build"], check=True, cwd=ROOT)
    app = derived / "Build/Products/Release-iphoneos/TerminalPhone.app"
    subprocess.run(["codesign", "--verify", "--deep", "--strict", app], check=True)
    built = plistlib.loads((app / "Info.plist").read_bytes())
    if (built.get("CFBundleIdentifier") != BUNDLE or built.get("StellarRevision") != revision
            or built.get("CFBundleVersion") != number or built.get("StellarBuildTime") != stamp or built.get("CFBundleShortVersionString") != version):
        raise SystemExit("构建信息不匹配，停止安装。")
    print("构建及验签通过。", flush=True)
    if args.build_only:
        return
    choose(device_info("list", "devices")["devices"], udid)
    check_lock(udid)
    output("xcrun", "devicectl", "device", "install", "app", "--device", udid, app)
    print("已安装。若启动验证失败，请解锁并手动打开 Stellar Terminal。", flush=True)
    output("xcrun", "devicectl", "device", "process", "launch", "--device", udid, BUNDLE)
    time.sleep(3)
    if "TerminalPhone.app/TerminalPhone" not in output(
            "xcrun", "devicectl", "device", "info", "processes", "--device", udid):
        raise SystemExit("未确认应用进程。")
    print("已确认应用启动。")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        raise SystemExit(f"{error.cmd[0]} 执行失败，退出码 {error.returncode}。") from None
