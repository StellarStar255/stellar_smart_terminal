"""Run the release phone suite or verify a maintainer's local preflight."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
DESCRIPTION = "Local iPhone simulator passed pairing, relay and 5 menu tests"
MENU = ("testLongStayAndRepeatedOpen", "testStaleSettings", "testRecovery",
        "testRotateAndLargeType", "testTransitions")


def suite(root):
    for args in ([], ["--relay"]):
        subprocess.run([sys.executable, "scripts/check_phone_simulator.py", *args],
                       cwd=root, check=True)
    subprocess.run(["bash", "scripts/check_phone_menu.sh",
                    *(f"-only-testing:MenuTests/MenuTests/{name}" for name in MENU)],
                   cwd=root, check=True)


def context(tag, sha):
    return f"release/local-iphone/{tag}/{sha}"


def trusted(statuses, tag, sha, actor):
    # GitHub returns the newest status first. Never reuse a superseded pass.
    for item in statuses:
        if item.get("context") == context(tag, sha):
            return (item.get("state") == "success"
                    and item.get("description") == DESCRIPTION
                    and (item.get("creator") or {}).get("login") == actor)
    return False


def output(*args):
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def select():
    env = os.environ
    local = False
    if env["GITHUB_EVENT_NAME"] == "push" and env["GITHUB_REF_TYPE"] == "tag":
        sha = env["GITHUB_SHA"]
        try:
            statuses = json.loads(output("gh", "api",
                f"repos/{env['GITHUB_REPOSITORY']}/commits/{sha}/statuses?per_page=100"))
            local = trusted(statuses, env["GITHUB_REF_NAME"], sha, env["GITHUB_ACTOR"])
        except (subprocess.CalledProcessError, ValueError):
            print("::warning::Could not verify local results. Running the hosted suite.")
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        print(f"local={str(local).lower()}", file=stream)


def record(tag):
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise SystemExit("Expected vMAJOR.MINOR.PATCH")
    sha = output("git", "rev-parse", "HEAD")
    if output("git", "rev-parse", f"refs/tags/{tag}^{{commit}}") != sha:
        raise SystemExit("Check out the release tag first")
    repo = output("gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner")
    if output("gh", "api", f"repos/{repo}/commits/main", "--jq", ".sha") != sha:
        raise SystemExit("Push the release commit to main first")
    # Only execute tracked files from the exact release commit.
    with tempfile.TemporaryDirectory() as folder:
        archive = Path(folder) / "source.tar"
        subprocess.run(["git", "archive", "-o", str(archive), sha], cwd=ROOT, check=True)
        subprocess.run(["tar", "-xf", str(archive)], cwd=folder, check=True)
        suite(Path(folder))
    subprocess.run(["gh", "api", f"repos/{repo}/statuses/{sha}", "--silent",
                    "-f", "state=success", "-f", f"context={context(tag, sha)}",
                    "-f", f"description={DESCRIPTION}"], check=True)
    print(f"Recorded local iPhone checks for {tag} at {sha}")


if __name__ == "__main__":
    if sys.argv[1:] == ["select"]:
        select()
    elif sys.argv[1:] == ["test"]:
        suite(ROOT)
    elif len(sys.argv) == 3 and sys.argv[1] == "record":
        record(sys.argv[2])
    else:
        raise SystemExit("Usage: release_phone.py test | record vX.Y.Z | select")
