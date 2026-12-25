"""Run the installed copy from the systemd state directory, never from a checkout."""

import json
import select
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

REMOTE = "https://github.com/robot-assisted-projects/slaccbot-bleau.git"
PROJECT = "slaccbot-bleau"
CONFIG = Path(__file__).resolve().parent
LIVE = "/home/codex/slaccbot_blue"
BOT = f"{PROJECT}-bot-1"
DEPLOYED = Path("deployed")
FAILED = Path("failed")
PENDING = Path("switch.json")
TARGETS = {
    "bot": ("bot",),
    "media": ("media",),
    "pi": ("pi", "support"),
    "proxy": ("proxy", "model-proxy"),
}

# Use the running bot's private tmpfs. The kernel releases the exclusive lock
# on container exit or when the host closes stdin, including on deploy failure.
HOLD = """
import fcntl, pathlib, sqlite3, sys, time, signal, http.client
signal.alarm(150)
if pathlib.Path("/app/bleau/activity.py").exists():
    handle = open("/tmp/bleau-work.lock", "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("busy")
        sys.exit()
elif sys.argv[1] == "bootstrap":
    # Only the pre-installation version lacks queue locks.
    db = next(pathlib.Path("/state").glob("*.sqlite"))
    conn = sqlite3.connect(db.as_uri()+"?mode=ro",uri=True)
    pending = conn.execute("SELECT 1 FROM diagnostics WHERE outcome='pending' LIMIT 1").fetchone()
    last = conn.execute("SELECT COALESCE(MAX(created),0) FROM events").fetchone()[0]
    if pending or time.time() - last < 60:
        print("busy")
        sys.exit()
    for worker in ("media", "pi", "support"):
        client = http.client.HTTPConnection(worker, 8080, timeout=2)
        client.request("GET", "/health")
        if client.getresponse().status != 204:
            sys.exit(1)
        client.close()
else:
    sys.exit("Missing activity lock support")
print("idle", flush=True)
sys.stdin.buffer.read(1)
"""

HEALTH = """
import pathlib, socket, sys
if pathlib.Path("/app/bleau/activity.py").exists():
    if not pathlib.Path("/tmp/bleau-connected").is_file():
        sys.exit(1)
elif sys.argv[1] != "rollback":
    sys.exit(1)
for worker in ("media", "pi", "support", "proxy", "model-proxy"):
    with socket.create_connection((worker,8080), timeout=2):
        pass
"""


def run(*args, **options):
    return subprocess.run(args, check=True, **options)


def output(*args):
    return run(*args, stdout=subprocess.PIPE).stdout.decode().strip()


def record(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(value + "\n")
    temp.replace(path)


def current(path):
    return path.read_text().strip() if path.exists() else None


def fetch():
    # Only the public main ref. No workspace, push URL or deploy key.
    git = ("git", "--git-dir=repo.git")
    if not Path("repo.git").is_dir():
        run("git", "init", "--quiet", "--bare", "repo.git")
    run(
        *git,
        "fetch",
        "--quiet",
        "--no-tags",
        REMOTE,
        "refs/heads/main:refs/heads/main",
        timeout=45,
    )
    return output(*git, "rev-parse", "--verify", "refs/heads/main^{commit}")


def image_id(service):
    return output(
        "docker", "inspect", "--format", "{{.Image}}", f"{PROJECT}-{service}-1"
    )


def prepare(revision):
    archive = run(
        "git",
        "--git-dir=repo.git",
        "archive",
        "--format=tar",
        revision,
        stdout=subprocess.PIPE,
    ).stdout
    # BuildKit reuses unchanged target layers. Build only from the fetched
    # archive so host credentials and uncommitted edits cannot enter a build.
    changes = {}
    for target, services in TARGETS.items():
        tag = f"{PROJECT}-{target}:candidate"
        run(
            "docker",
            "build",
            "--quiet",
            "--provenance=false",
            "--target",
            target,
            "--tag",
            tag,
            "-",
            input=archive,
            timeout=600,
        )
        candidate = output("docker", "image", "inspect", "--format", "{{.Id}}", tag)
        for service in services:
            old = image_id(service)
            if old != candidate:
                changes[service] = (old, candidate)
    print(f"Testing {revision}", flush=True)
    run(
        "docker",
        "run",
        "--rm",
        "-i",
        "--init",
        "--pull",
        "never",
        "--network",
        "none",
        "--read-only",
        "--user",
        "10001:10001",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        "64",
        "--memory",
        "512m",
        "--cpus",
        "1",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,nodev,size=64m",
        "--workdir",
        "/tmp",
        "--entrypoint",
        "/usr/bin/timeout",
        f"{PROJECT}-bot:candidate",
        "-k",
        "5s",
        "60s",
        "sh",
        "-ec",
        "tar -xf - && python -m unittest discover -q",
        input=archive,
        timeout=90,
    )
    return changes


@contextmanager
def hold(bootstrap):
    mode = "bootstrap" if bootstrap else "normal"
    with subprocess.Popen(
        ["docker", "exec", "-i", BOT, "python", "-I", "-c", HOLD, mode],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as proc:
        try:
            if not select.select([proc.stdout], [], [], 15)[0]:
                raise TimeoutError("Bot did not report activity")
            status = proc.stdout.readline().strip()
            if status not in (b"idle", b"busy"):
                raise RuntimeError("Could not verify bot activity")
            yield status == b"idle"
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def activate(images):
    # Only use locally installed Compose definitions. A new commit must never
    # grant itself host mounts, a Docker socket or additional credentials.
    for service, image in images.items():
        run("docker", "image", "tag", image, f"{PROJECT}-{service}:latest")
    run(
        "docker",
        "compose",
        "--project-directory",
        LIVE,
        "--project-name",
        PROJECT,
        "-f",
        CONFIG / "compose.yaml",
        "-f",
        CONFIG / "compose.pi.yaml",
        "up",
        "-d",
        "--no-build",
        "--pull",
        "never",
        "--no-deps",
        *images,
        timeout=100,
    )


def verify(images, rollback=False):
    for service, expected in images.items():
        if image_id(service) != expected:
            raise RuntimeError(f"Unexpected {service} image")
    deadline = time.monotonic() + 90
    mode = "rollback" if rollback else "normal"
    while time.monotonic() < deadline:
        status = subprocess.run(
            ["docker", "exec", BOT, "python", "-I", "-c", HEALTH, mode],
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
        if status.returncode == 0:
            return
        time.sleep(2)
    raise RuntimeError("Slack or worker connectivity check failed")


def rollback():
    previous = json.loads(PENDING.read_text())
    if current(DEPLOYED) != previous["revision"]:
        print("Restoring previous images", flush=True)
        activate(previous["images"])
        verify(previous["images"], rollback=True)
        record(FAILED, previous["revision"])
    PENDING.unlink()


def deploy():
    if PENDING.exists():
        rollback()
    revision = fetch()
    if revision in (current(DEPLOYED), current(FAILED)):
        return
    # Avoid repeating builds and tests during a long Pi job. Take the lock
    # again at cutover since new jobs can arrive while building.
    with hold(bootstrap=not DEPLOYED.exists()) as idle:
        if not idle:
            print("Waiting for queued and running work to finish")
            return
    print(f"Preparing {revision}", flush=True)
    changes = prepare(revision)
    if fetch() != revision:
        print("Main advanced during testing. Deferring to the next check.")
        return
    if changes:
        previous = {s: old for s, (old, new) in changes.items()}
        candidates = {s: new for s, (old, new) in changes.items()}
        for service, old in previous.items():
            run("docker", "image", "tag", old, f"{PROJECT}-{service}:previous")
        with hold(bootstrap=not DEPLOYED.exists()) as idle:
            if not idle:
                print("Waiting for queued and running work to finish")
                return
            print("Updating", *changes, flush=True)
            record(PENDING, json.dumps({"revision": revision, "images": previous}))
            try:
                activate(candidates)
            except Exception:
                rollback()
                raise
        try:
            verify(candidates)
        except Exception:
            rollback()
            raise
    record(DEPLOYED, revision)
    PENDING.unlink(missing_ok=True)
    FAILED.unlink(missing_ok=True)
    print(
        f"Deployed {revision}" if changes else f"Verified {revision}, images unchanged"
    )


if __name__ == "__main__":
    deploy()
