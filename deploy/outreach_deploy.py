#!/usr/bin/env python3
"""Deploy changes from the bot's GitHub main branch without replacing its working data."""

import argparse
from dataclasses import dataclass
import fcntl
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
from urllib.request import build_opener, ProxyHandler


REPOSITORY = "https://github.com/IvanHero777/telegram_news_neurocommenting.git"
APP = Path("/opt/outreach")
STATE = Path("/var/lib/outreach-deploy")
SERVICE = "outreach.service"
HEALTH = "http://127.0.0.1:9011/api/neurocomments"
INSTALLED = Path("/usr/local/sbin/outreach-deploy")
SYSTEMD = Path("/etc/systemd/system")


@dataclass(frozen=True)
class Change:
    path: Path
    before: bytes | None
    after: bytes | None
    mode: int
    uid: int
    gid: int


def command(*args, cwd=None):
    return subprocess.check_output(args, cwd=cwd, timeout=90)


def git(repo, *args):
    return command("git", *args, cwd=repo)


def managed(path):
    return bool(re.fullmatch(
        r"(?:[a-zA-Z_][\w-]*\.py|static/[\w.-]+\.(?:html|css|js)|tools/[\w-]+\.py)",
        path,
    ))


def read_blob(repo, ref, name):
    entry = git(repo, "ls-tree", "-z", ref, "--", name)
    if not entry:
        return None
    if not entry.startswith((b"100644 blob ", b"100755 blob ")):
        raise ValueError(f"{name}: Git entry must be a regular file")
    return git(repo, "show", f"{ref}:{name}")


def normalize(content):
    return content.replace(b"\r\n", b"\n") if content is not None else None


def plan(repo, app, previous, target):
    paths = git(repo, "diff", "--name-only", "--no-renames", "-z", previous, target)
    changes = []
    for path in filter(None, os.fsdecode(paths).split("\0")):
        if path == "requirements.txt":
            raise ValueError("requirements.txt changed; update the VPS environment before deployment")
        if not managed(path):
            continue
        destination = app / path
        if destination.resolve() != app.resolve() / path:
            raise ValueError(f"{path}: deployment destination must not be a symlink")
        before = destination.read_bytes() if destination.exists() else None
        after = read_blob(repo, target, path)
        if normalize(before) == normalize(after):
            continue
        if normalize(before) != normalize(read_blob(repo, previous, path)):
            raise ValueError(f"{path}: live file differs from the previous deployed revision")
        if after is not None and destination.suffix == ".py":
            compile(after, path, "exec")
        meta = destination.stat() if before is not None else app.stat()
        mode = stat.S_IMODE(meta.st_mode) if before is not None else 0o644
        changes.append(Change(destination, before, after, mode, meta.st_uid, meta.st_gid))
    return changes


def write_file(path, content, mode, uid, gid):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        staged = Path(handle.name)
        try:
            handle.write(content)
            handle.flush()
            os.fchown(handle.fileno(), uid, gid)
            os.fchmod(handle.fileno(), mode)
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)


def apply(change, content):
    if content is None:
        change.path.unlink(missing_ok=True)
    else:
        write_file(change.path, content, change.mode, change.uid, change.gid)


def restart_and_check():
    command("systemctl", "restart", SERVICE)
    opener = build_opener(ProxyHandler({}))
    for _ in range(20):
        try:
            with opener.open(HEALTH, timeout=2) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        time.sleep(1)
    raise RuntimeError(f"{SERVICE} did not return HTTP 200 after restart")


def deploy(baseline):
    repo = STATE / "repo"
    deployed = STATE / "revision"
    if not (repo / ".git").is_dir():
        repo.mkdir(exist_ok=True)
        git(repo, "init", "--quiet")
    git(repo, "fetch", "--quiet", "--no-tags", REPOSITORY, "refs/heads/main")
    target = git(repo, "rev-parse", "FETCH_HEAD").decode().strip()
    if not deployed.exists() and not baseline:
        raise ValueError("Supply the revision currently running on the server with --install BASELINE")
    previous = deployed.read_text().strip() if deployed.exists() else baseline
    if not re.fullmatch(r"[a-f0-9]{7,40}", previous):
        raise ValueError("Invalid previous revision")
    git(repo, "merge-base", "--is-ancestor", previous, target)
    if previous == target:
        return
    changes = plan(repo, APP, previous, target)
    applied = []
    try:
        for change in changes:
            print(f"Deploying {change.path.relative_to(APP)}", flush=True)
            apply(change, change.after)
            applied.append(change)
        if changes:
            restart_and_check()
        write_file(deployed, (target + "\n").encode(), 0o600, 0, 0)
    except Exception:
        for change in reversed(applied):
            apply(change, change.before)
        if applied:
            restart_and_check()
        raise
    print(f"Deployment verified at {target}", flush=True)


def install():
    write_file(INSTALLED, Path(__file__).read_bytes(), 0o755, 0, 0)
    units = {
        "outreach-deploy.service": (
            "[Unit]\nDescription=Deploy the Telegram bot from GitHub main\n"
            "Wants=network-online.target\nAfter=network-online.target\n"
            f"[Service]\nType=oneshot\nExecStart=/usr/bin/python3 {INSTALLED}\n"
        ),
        "outreach-deploy.timer": (
            "[Unit]\nDescription=Check GitHub main for Telegram bot updates\n"
            "[Timer]\nOnActiveSec=15s\nOnUnitActiveSec=60s\nAccuracySec=5s\n"
            "[Install]\nWantedBy=timers.target\n"
        ),
    }
    for name, body in units.items():
        write_file(SYSTEMD / name, body.encode(), 0o644, 0, 0)
    command("systemctl", "daemon-reload")
    command("systemctl", "enable", "--now", "outreach-deploy.timer")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", metavar="BASELINE", help="Install the timer and deploy from the current revision")
    args = parser.parse_args()
    STATE.mkdir(mode=0o700, exist_ok=True)
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        deploy(args.install)
        if args.install:
            install()


if __name__ == "__main__":
    main()
