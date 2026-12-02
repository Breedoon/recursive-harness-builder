"""Start and tear down the reviewed, run-scoped host CLI-OOM broker."""
from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import subprocess
from pathlib import Path

BROKER_SHA256 = "32235a5b5cac1b9948322ffb5d035efe567be6a0f4ff3314d74d9f710b06f2e6"
HELPER_SHA256 = "d0c02e3badbfdfde19230bc621a38156bda1a23bf0fabee734f60cf90cfbaa0d"
VAULT = Path("/workspace/runtime/git/obs-vault-active/Projects/Personal Projects/Host Maintenance")
RUN_RE = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{6}\Z")


def _host(*args: str, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess:
    command = shlex.join(["sudo", "-n", *args])
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "ubuntu-host", command],
                          capture_output=True, text=True, timeout=timeout, check=check)


def state(run_id: str) -> dict:
    if not RUN_RE.fullmatch(run_id):
        raise ValueError("invalid broker run id")
    root = f"/run/obs-e2e-oom/{run_id}"
    return {"run_id": run_id, "root": root, "unit": f"e2e-oom-broker-{run_id}",
            "unit_attempted": False, "helper_installed": False, "root_attempted": False, "root_created": False}


def start(docker, state: dict, run_dir: Path, private: Path, lanes: list[str]) -> str:
    run_id, root = state["run_id"], state["root"]
    if not lanes or any(not re.fullmatch(r"lane[1-9][0-9]*", lane) for lane in lanes):
        raise ValueError("invalid broker lane list")
    nonce = secrets.token_hex(24)
    source_nonce = private / "oom-broker-nonce"
    fd = os.open(source_nonce, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(nonce)
    for path in (run_dir / "oom" / "request", run_dir / "oom" / "receipt"):
        path.mkdir(parents=True, mode=0o700, exist_ok=False)
    _host("mkdir", "-m", "0755", "/run/obs-e2e-oom", check=False)
    verify_parent = ("import os,pathlib,stat; p=pathlib.Path('/run/obs-e2e-oom'); s=p.lstat(); "
                     "assert stat.S_ISDIR(s.st_mode) and s.st_uid==0 and not (s.st_mode & 0o022); "
                     "assert os.path.realpath(p)==str(p)")
    _host("/usr/bin/python3", "-c", verify_parent)
    state["root_attempted"] = True
    _host("mkdir", "-m", "0755", root)
    state["root_created"] = True
    _host("install", "-d", "-o", "root", "-g", "root", "-m", "0755", root + "/oom")
    _host("install", "-d", "-o", "1000", "-g", "1000", "-m", "0700", root + "/oom/request")
    _host("install", "-d", "-o", "root", "-g", "root", "-m", "0755", root + "/oom/receipt")
    _host("install", "-o", "root", "-g", "root", "-m", "0600", docker.to_host_path(source_nonce), root + "/nonce")
    for name, digest in (("e2e-oom-broker.py", BROKER_SHA256), ("e2e-cli-oom.py", HELPER_SHA256)):
        source = docker.to_host_path(VAULT / name)
        target = root + "/" + name
        _host("install", "-o", "root", "-g", "root", "-m", "0500", source, target)
        actual = _host("sha256sum", target).stdout.split()[0]
        if actual != digest:
            raise RuntimeError(f"reviewed {name} digest differs")
        if name == "e2e-cli-oom.py":
            state["helper_installed"] = True
    state["unit_attempted"] = True
    recovery = f"ExecStopPost=/usr/bin/python3 {root}/e2e-cli-oom.py --recover --run-id {run_id}"
    _host("systemd-run", "--collect", "--unit=" + state["unit"], "-p", "RuntimeMaxSec=5h", "-p", "KillMode=mixed",
          "-p", "TimeoutStopSec=120", "-p", recovery, "/usr/bin/python3", root + "/e2e-oom-broker.py",
          "--run-id", run_id, "--run-dir", root, "--lanes", ",".join(lanes),
          "--nonce-file", root + "/nonce", "--helper", root + "/e2e-cli-oom.py")
    active = _host("systemctl", "is-active", state["unit"] + ".service", check=False)
    if active.returncode != 0 or active.stdout.strip() != "active":
        raise RuntimeError("run-scoped OOM broker did not start")
    return nonce


def stop(docker, state: dict, run_dir: Path) -> None:
    """Stop just this run, recover its lane limits, retain receipts and remove staging."""
    root, unit, run_id = state["root"], state["unit"] + ".service", state["run_id"]
    if not state["root_created"]:
        if state["root_attempted"]:
            raise RuntimeError("broker staging creation failed or its outcome is uncertain")
        return
    errors = []
    if state["unit_attempted"]:
        try:
            _host("systemctl", "stop", unit, check=False, timeout=150)
            active = _host("systemctl", "is-active", unit, check=False)
            if active.returncode not in (3, 4) or active.stdout.strip() not in {"inactive", "failed", "unknown"}:
                errors.append("broker did not stop or its status is unknown")
        except (OSError, subprocess.SubprocessError):
            errors.append("broker stop could not be verified")
    if state["helper_installed"]:
        try:
            result = _host("/usr/bin/python3", root + "/e2e-cli-oom.py", "--recover", "--run-id", run_id, check=False)
            try:
                report = json.loads(result.stdout.strip().splitlines()[-1])
            except (ValueError, IndexError):
                report = {}
            statuses = [str(row.get("status", "")) for row in report.get("results", [])]
            if result.returncode or not report.get("ok") or any(s.startswith(("unresolved", "skipped", "refused", "left_alone")) for s in statuses):
                errors.append("run-scoped OOM recovery was not verified")
        except (OSError, subprocess.SubprocessError):
            errors.append("run-scoped OOM recovery could not be attempted")
    if errors:
        raise RuntimeError("; ".join(errors))
    copy_receipts = r'''import os,re,stat,sys
source, target = sys.argv[1:]
assert os.path.realpath(source) == source and os.path.realpath(target) == target
if not os.path.isdir(source): sys.exit(0)
src = os.open(source, os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
run = os.open(target, os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
oom = os.open('oom', os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW, dir_fd=run)
os.mkdir('broker-evidence', 0o700, dir_fd=oom)
dst = os.open('broker-evidence', os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW, dir_fd=oom)
os.fchown(dst, 1000, 1000)
for name in os.listdir(src):
    if name != 'receipt.json' and not re.fullmatch(r'refusal-[0-9]+\.json', name): continue
    inp = os.open(name, os.O_RDONLY|os.O_NOFOLLOW, dir_fd=src)
    st = os.fstat(inp)
    assert stat.S_ISREG(st.st_mode) and st.st_size <= 4*1024*1024
    out = os.open(name, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o600, dir_fd=dst)
    os.fchown(out, 1000, 1000)
    while True:
        data = os.read(inp, 65536)
        if not data: break
        view = memoryview(data)
        while view: view = view[os.write(out, view):]
    os.fsync(out); os.close(out); os.close(inp)
os.fsync(dst)
'''
    _host("/usr/bin/python3", "-c", copy_receipts, root + "/oom/receipt", docker.to_host_path(run_dir))
    cleanup = ("import os,pathlib,re,shutil,stat,sys; p=pathlib.Path(sys.argv[1]); "
               "assert re.fullmatch(r'/run/obs-e2e-oom/\\d{8}T\\d{6}Z-[0-9a-f]{6}',str(p)); "
               "assert os.path.realpath(p)==str(p) and p.is_dir() and p.stat().st_uid==0; "
               "assert shutil.rmtree.avoids_symlink_attacks; shutil.rmtree(p)")
    _host("/usr/bin/python3", "-c", cleanup, root)
