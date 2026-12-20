"""obs-test-side launcher for the SSH-controlled, container-isolated E2E run."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets as random_secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

HARNESS_ROOT = Path(__file__).resolve().parents[3]
E2E_ROOT = Path("/workspace/runtime/e2e")
PYTHON = "/workspace/obs/.venv/bin/python"
BASE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
RUN_ID = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{6}\Z")


class HarnessError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _registry_dir() -> Path:
    return Path(os.environ.get("OBS_E2E_REGISTRY_DIR") or E2E_ROOT / "registry").resolve()


def _atomic_json(path: Path, data) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _git(worktree: Path, *args: str) -> bytes:
    # INVARIANT(side-effects): the launcher only reads the --code checkout. GIT_OPTIONAL_LOCKS=0 stops `git status` from refreshing that checkout's index (which takes index.lock and would stall or race its owner). Breaking it makes a harness run write into a worktree it was only asked to test.
    # Doc: vault:Projects/Personal Projects/OBS Platform/E2E Harness/Components/Container and Isolation
    return subprocess.run(["git", "-C", str(worktree), *args], check=True, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout


def _sha_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def code_identity(code: str, run_dir: Path) -> tuple[Path, dict]:
    requested = Path(code).expanduser()
    if requested.is_dir():
        worktree = requested.resolve()
        head = _git(worktree, "rev-parse", "HEAD").decode().strip()
        status = _git(worktree, "status", "--porcelain=v1", "-z")
        diff = _git(worktree, "diff", "HEAD", "--binary")
        untracked = sorted(name for name in _git(worktree, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0") if name)
        digest = hashlib.sha256(diff)
        untracked_rows = []
        for raw in untracked:
            path = worktree / os.fsdecode(raw)
            if path.is_symlink():
                sha = hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
            elif path.is_file():
                sha = _sha_file(path)
            else:
                continue
            digest.update(len(raw).to_bytes(8, "big"))
            digest.update(raw)
            digest.update(bytes.fromhex(sha))
            untracked_rows.append({"path": os.fsdecode(raw), "sha256": sha})
        identity = {"requested": str(worktree), "worktree": str(worktree), "commit": head,
                    "dirty": bool(status), "dirty_hash": digest.hexdigest(),
                    "status_porcelain": os.fsdecode(status).split("\0"), "untracked": untracked_rows}
        if (worktree / ".env").exists() or (worktree / ".env").is_symlink():
            code_dir = run_dir / "code"
            code_dir.mkdir()
            # INVARIANT(credential-selection): a checkout's .env never becomes a container-readable mount; a --code dir holding one is snapshotted (tracked files only). Breaking it hands production tokens to every lane.
            # Doc: vault:Projects/Personal Projects/OBS Platform/E2E Harness/Components/Container and Isolation
            for raw in _git(worktree, "ls-files", "-z").split(b"\0"):
                if not raw:
                    continue
                relative = Path(os.fsdecode(raw))
                if relative.name == ".env":
                    continue
                source, target = worktree / relative, code_dir / relative
                if not source.exists() and not source.is_symlink():
                    continue  # A tracked deletion is part of the working-tree state.
                target.parent.mkdir(parents=True, exist_ok=True)
                if source.is_symlink():
                    if source.resolve().name == ".env":
                        continue
                    target.symlink_to(os.readlink(source))
                elif source.is_file():
                    shutil.copy2(source, target)
            identity.update(snapshot="tracked-working-tree", mounted_path=str(code_dir))
            return code_dir, identity
        identity["mounted_path"] = str(worktree)
        return worktree, identity
    commit = _git(HARNESS_ROOT, "rev-parse", "--verify", f"{code}^{{commit}}").decode().strip()
    code_dir = run_dir / "code"
    code_dir.mkdir()
    archive = _git(HARNESS_ROOT, "archive", commit)
    with tarfile.open(fileobj=io.BytesIO(archive)) as files:
        members = [member for member in files.getmembers() if Path(member.name).name != ".env"]
        files.extractall(code_dir, members=members, filter="data")
    return code_dir, {"requested": code, "commit": commit, "dirty": False,
                      "dirty_hash": None, "snapshot": "git-archive", "mounted_path": str(code_dir)}


def _common_env() -> dict[str, str]:
    return {"PATH": BASE_PATH, "HOME": "/home/agent", "LANG": "C.UTF-8", "TZ": "UTC",
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1", "PYTHONPATH": str(HARNESS_ROOT)}


def _mounts(code_dir: Path, run_dir: Path, cli_path: Path | None, extra_ro: tuple[Path, ...] = ()):
    from .docker import Mount
    paths = [code_dir, HARNESS_ROOT, Path("/workspace/obs/.venv"), Path("/workspace/runtime/bin"),
             Path("/workspace/runtime/reference/claude-code-src"),
             Path("/workspace/runtime/preserved/cache-proxy-request-log-freeze-20261020T200401Z"),
             E2E_ROOT / "fixtures"]
    if cli_path is not None and not any(cli_path.is_relative_to(path) for path in paths):
        paths.append(cli_path)
    paths.extend(extra_ro)
    mounts = [Mount(run_dir, str(run_dir))]
    seen = {str(run_dir)}
    for path in paths:
        if str(path) not in seen:
            mounts.append(Mount(path, str(path), ro=True))
            seen.add(str(path))
    return mounts


def _runner_env(secret_env: dict[str, str], userbot_id: int, run_id: str, *, prod_send: bool = False) -> dict[str, str]:
    from .secrets import resolve
    env = _common_env()
    for name in ("OBS_TEST_TELEGRAM_SESSION", "OBS_TEST_TELEGRAM_API_ID", "OBS_TEST_TELEGRAM_API_HASH"):
        env[name] = resolve(f"env:{name}", secret_env)
    if prod_send:
        from .profiles import load_profile
        env["OBS_E2E_PROD_SEND_TOKEN"] = resolve(load_profile("prod-send").bot_token_ref, secret_env)
    env.update(OBS_E2E_RUN_ID=run_id, OBS_E2E_USERBOT_ID=str(userbot_id),
               OBS_E2E_REGISTRY_DIR=str(_registry_dir()), OBS_E2E_LOCK_DIR=str(E2E_ROOT / "locks"))
    return env


def _userbot_id(secret_env: dict[str, str]) -> int:
    # The canonical holder check records the test principal; no second Telethon client is created here.
    raw = secret_env.get("OBS_TEST_TELEGRAM_PRINCIPAL_USER_ID") or secret_env.get("OBS_TEST_TELEGRAM_ALLOWED_USERS", "")
    value = next((value.strip() for value in raw.split(",") if value.strip()), None)
    if value is None:
        raise HarnessError("OBS_TEST_TELEGRAM_ALLOWED_USERS or OBS_TEST_TELEGRAM_PRINCIPAL_USER_ID is required")
    return int(value)


def _start_container(docker, run_dir: Path, name: str, image: str, **kwargs) -> None:
    """Start one container, then save its actual Docker mounts for isolation probe (vii)(a)."""
    docker.run_container(name, image, **kwargs)
    docker.record_mounts(name, kwargs["role"], run_dir / "isolation" / f"mounts-{name}.json")


def _stream_runner(docker, name: str, run_dir: Path) -> int:
    process = docker.logs(name, follow=True)
    if isinstance(process, str):
        if process:
            print(process, end="", flush=True)
    else:
        try:
            assert process.stdout is not None
            with (run_dir / "runner" / "orchestrator.log").open("a", encoding="utf-8") as stream:
                for line in process.stdout:
                    print(line, end="", flush=True)
                    stream.write(line)
                    stream.flush()
            if process.wait() != 0:
                raise HarnessError("runner log stream failed")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            if process.stdout is not None:
                process.stdout.close()
    # logs --follow ends at the container's exit. Inspect the actual exit, not SSH's status.
    state = docker.inspect(name).get("State", {})
    if state.get("Running"):
        raise HarnessError("runner log stream ended while the runner was still running")
    return int(state.get("ExitCode", 2))


def _run_once(args) -> int:
    from . import credcheck, creds, docker, profiles, provision
    from .results import compute_timing, write_summary
    from .secrets import bot_id_of, fingerprint, production_bot_tokens, read_env_file, resolve
    from .userbot import UserbotLock, UserbotLockTimeout
    import httpx

    run_id = args.run_id or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + random_secrets.token_hex(3)
    if not RUN_ID.fullmatch(run_id):
        raise HarnessError("run id must be YYYYmmddTHHMMSSZ- followed by six lowercase hexadecimal digits")
    run_dir, private = E2E_ROOT / "runs" / run_id, E2E_ROOT / "private" / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    os.chmod(run_dir, 0o700)
    owns_private = False
    manifest = {"run_id": run_id, "started_at": _now(), "harness_root": str(HARNESS_ROOT),
                "suite": args.suite, "tests": str(args.tests), "keyword": args.keyword,
                "requested_lanes": args.lanes, "repeat": args.repeat,
                "keep_lanes": args.keep_lanes, "prod_send": getattr(args, "prod_send", False),
                "caller_canary": "OBS_PROFILE_FORCED_BY_CALLER" if "OBS_PROFILE_FORCED_BY_CALLER" in os.environ else None,
                "userbot_lock_timeout": args.userbot_lock_timeout,
                "lane_ready_timeout": args.lane_ready_timeout, "lanes": [], "lanes_excluded": [], "bots_excluded": [],
                "forums_path": str(_registry_dir() / "forums.json")}
    _atomic_json(run_dir / "manifest.json", manifest)
    resync, sentinel, result = None, None, 2
    launch_lock = None
    isolation, isolation_before = None, None
    previous_handlers = {}

    def interrupted(signum, frame):
        raise KeyboardInterrupt

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[sig] = signal.signal(sig, interrupted)
        private.mkdir(mode=0o700, parents=True, exist_ok=False)
        owns_private = True
        private.chmod(0o700)
        for directory in ("runner", "isolation", "tests", "sockets", "lanes"):
            (run_dir / directory).mkdir()
        (E2E_ROOT / "fixtures").mkdir(parents=True, exist_ok=True)
        (E2E_ROOT / "locks").mkdir(parents=True, exist_ok=True)
        _registry_dir().mkdir(parents=True, exist_ok=True)
        code_dir, identity = code_identity(args.code, run_dir)
        manifest["code"] = identity
        cli_path = args.cli_path.expanduser().resolve() if args.cli_path else None
        manifest["cli_path"] = str(cli_path) if cli_path else None
        if cli_path:
            if not cli_path.is_file() or not os.access(cli_path, os.X_OK):
                raise HarnessError("--cli-path must be an executable file")
            manifest["cli"] = {"path": str(cli_path), "sha256": _sha_file(cli_path)}
        canary_cli = args.canary_cli.expanduser().resolve() if getattr(args, "canary_cli", None) else None
        manifest["canary_cli"] = str(canary_cli) if canary_cli else None
        if canary_cli:
            if not canary_cli.is_file() or not os.access(canary_cli, os.X_OK):
                raise HarnessError("--canary-cli must be an executable file")
            manifest["canary_cli_sha256"] = _sha_file(canary_cli)
        dispatch = getattr(args, "dispatch_path", None)
        if dispatch or args.suite == "dispatch-live":
            if (not dispatch or args.suite != "dispatch-live" or args.profile != "production-terra"
                    or args.lanes != 1 or args.prod_send or args.keep_lanes or not cli_path or canary_cli
                    or args.repeat != 1 or args.keyword or identity["dirty"]):
                raise HarnessError("One clean dispatch-live lane and separate SDK and dispatch executables required")
            dispatch = dispatch.resolve(strict=True)
            if (dispatch.name != "dispatch-slice" or not dispatch.is_file() or not os.access(dispatch, os.X_OK)
                    or dispatch.parent.parent != E2E_ROOT / "obs-140" or dispatch.samefile(cli_path)):
                raise HarnessError("Stage the standalone target separately under e2e/obs-140/<revision>")
            manifest["dispatch"] = {"path": str(dispatch), "sha256": _sha_file(dispatch)}
        secret_env = read_env_file()
        userbot_id = _userbot_id(secret_env)
        manifest["userbot_id"] = userbot_id
        production = production_bot_tokens(secret_env)
        lane_profiles = profiles.lane_profiles(args)
        if len(lane_profiles) != args.lanes:
            raise HarnessError("profile resolution did not return one profile per requested lane")
        pools = [profile.bot_pool_tokens(secret_env) for profile in lane_profiles]
        candidates = list(dict.fromkeys(token for pool in pools for token in pool))
        reserved_ids = set()
        for profile in lane_profiles:
            for excluded in profile.excluded_bots(secret_env):
                if excluded["bot_id"] not in reserved_ids:
                    manifest["bots_excluded"].append(excluded)
                    reserved_ids.add(excluded["bot_id"])
        manifest["candidate_bot_count"] = len(candidates)
        _atomic_json(run_dir / "manifest.json", manifest)
        # INVARIANT(credential-selection): prod-send is runner-only; a production bot token never enters a lane env. Breaking it puts a second getUpdates poller on a production bot (the 2026-03-17 freeze).
        # Doc: vault:Projects/Personal Projects/OBS Platform/E2E Harness/Components/Profiles#Secrets
        if any(token in production for token in candidates):
            raise HarnessError("a candidate lane bot resolves to a production token")
        if not candidates:
            raise HarnessError("no unreserved candidate lane bots remain")
        # INVARIANT(credential-selection): a launch lease precedes holder probes and lasts through teardown; the runner separately owns its client lock. Breaking it lets parallel probes displace each other's getUpdates before serialization.
        # Doc: vault:Projects/Personal Projects/OBS Platform/E2E Harness/Components/Runner#Single userbot client
        session_lock = UserbotLock.for_session(resolve("env:OBS_TEST_TELEGRAM_SESSION", secret_env))
        launch_lock = UserbotLock(session_lock.path.with_suffix(".launch.lock"))
        launch_lock.acquire(
            timeout=args.userbot_lock_timeout, owner={"run_id": run_id, "by": "obs-e2e launcher"},
            on_wait=lambda holder: print(f"obs-e2e {run_id}: waiting for userbot session launch lock before bot probes "
                                         f"at {_now()}, held by {holder}", flush=True),
        )
        print(f"obs-e2e {run_id}: acquired userbot session launch lock at {_now()}", flush=True)
        prepared = {}
        manifest["bot_probes_started_at"] = _now()
        print(f"obs-e2e {run_id}: checking {len(candidates)} candidate bots concurrently; "
              f"reserved={len(manifest['bots_excluded'])}", flush=True)
        with httpx.Client() as client, ThreadPoolExecutor(max_workers=1) as probes:
            checking = probes.submit(credcheck.check_bots, candidates, holder_probe=True, client=client)
            manifest["provisioning_started_at"] = _now()
            for index, profile in enumerate(lane_profiles, start=1):
                lane_dir = provision.make_lane_dirs(run_dir, f"lane{index}")
                provision.build_fixture_vault(lane_dir)
                provision.write_lane_bin(lane_dir, code_dir)
                prepared[index] = (lane_dir, creds.write_lane_credentials(lane_dir / "home"))
            image = docker.ensure_image(HARNESS_ROOT / "deploy" / "obs-e2e")
            manifest["image"] = image
            manifest["provisioning_finished_at"] = _now()
            checked_rows = checking.result()
        manifest["bot_probes_finished_at"] = _now()
        manifest["bot_probes"] = checked_rows
        checks = dict(zip(candidates, checked_rows))
        for token, checked in checks.items():
            if not checked.get("valid") or not checked.get("getUpdates_ok"):
                reason = "held:probe-conflict" if checked.get("held_by_other_poller") else "invalid:bot-check"
                manifest["bots_excluded"].append({"bot_id": bot_id_of(token), "reason": reason})
        resolved, used = [], set()
        for index, (profile, pool) in enumerate(zip(lane_profiles, pools), start=1):
            token = next((token for token in pool if token not in used and checks[token].get("valid")
                          and checks[token].get("getUpdates_ok")), None)
            if token is None:
                manifest["lanes_excluded"].append({"lane": f"lane{index}", "profile": profile.name,
                                                   "reason": "pool:insufficient-free-bots"})
                continue
            used.add(token)
            resolved.append((index, profile, token, checks[token]))
        manifest["preflight_eligible_lanes"] = len(resolved)
        _atomic_json(run_dir / "manifest.json", manifest)
        if len(resolved) != args.lanes:
            raise HarnessError(f"requested {args.lanes} lanes but only {len(resolved)} eligible bots remain after reservations and holder probes")
        homes = []
        for index, profile, token, checked in resolved:
            name = f"lane{index}"
            lane_dir, credentials = prepared[index]
            env = provision.lane_env(profile, run_dir=run_dir, lane=name, lane_index=index - 1,
                                     code_dir=code_dir, harness_root=HARNESS_ROOT,
                                     bot_token=token, userbot_id=userbot_id, cli_path=cli_path)
            env["PYTHONPATH"] = str(HARNESS_ROOT)
            provision.write_env_file(private / f"{name}.env", env)
            row = {"run_id": run_id, "lane": name, "index": index - 1, "profile": profile.name,
                   "credential_class": profile.credential_class, "route": profile.route, "model": profile.model,
                   "code_dir": str(code_dir), "harness_root": str(HARNESS_ROOT),
                   "cli_path": str(cli_path) if cli_path else None, "lane_dir": str(lane_dir),
                   "bot_id": checked["bot_id"], "bot_username": checked.get("username"),
                   "proxy_port": 29925, "needs_cliproxy": profile.needs_cliproxy,
                   "env_names": sorted(env), "container": f"obs-e2e-{run_id}-{name}", "created_at": _now()}
            provision.write_lane_json(lane_dir, row)
            manifest["lanes"].append({**row, "bot_token_fingerprint": fingerprint(token), "credentials": credentials})
            homes.append(lane_dir / "home")
        resync = creds.ResyncThread(homes, interval=600)
        resync.start()
        provision.write_env_file(private / "runner.env", _runner_env(secret_env, userbot_id, run_id,
                                                                   prod_send=getattr(args, "prod_send", False)))
        provision.write_env_file(private / "relay.env", _common_env())
        manifest["flags"] = {"cgroup_parent": "obs-e2e.slice", "memory": "14g", "memory_swap": "14g",
                             "cpus": 8, "pids_limit": 8192, "user": "1000:1000", "init": True}
        if {"isolation", "all"}.intersection(part.strip() for part in args.suite.split(",")):
            from . import isolation
            manifest["host_run_dir"] = docker.to_host_path(run_dir)  # probe (vii) lane half checks its mounts against it
            isolation_before = isolation.before_run(run_dir, with_sentinel=True)
            sentinel = isolation_before["host_sentinel"]["pid"]
            manifest["host_sentinel_pid"] = sentinel
        _atomic_json(run_dir / "manifest.json", manifest)
        common = _mounts(code_dir, run_dir, cli_path, (canary_cli,) if canary_cli else ())
        if any(row["needs_cliproxy"] for row in manifest["lanes"]):
            _start_container(docker, run_dir, f"obs-e2e-{run_id}-relay", image, role="relay", run_id=run_id,
                                 env_file=private / "relay.env", mounts=common, network="container:obs-test",
                                 add_host_gateway=False, workdir=str(HARNESS_ROOT),
                                 command=[PYTHON, "-m", "tests.e2e.harness.relay", "unix-to-tcp", "--unix",
                                          str(run_dir / "sockets" / "cliproxy.sock"), "--target", "127.0.0.1:8317"])
        for row in manifest["lanes"]:
            lane_dir = run_dir / "lanes" / row["lane"]
            mounts = [*common, docker.Mount(lane_dir / "state", "/workspace/runtime/state"),
                      docker.Mount(lane_dir / "logs", "/workspace/runtime/logs"),
                      docker.Mount(lane_dir / "home", "/home/agent"),
                      docker.Mount(lane_dir / "vault", "/workspace/runtime/git/obs-vault-active")]
            if dispatch:
                mounts.append(docker.Mount(dispatch, str(dispatch), ro=True))
            _start_container(docker, run_dir, row["container"], image, role="lane", run_id=run_id, lane=row["lane"],
                                 env_file=private / f"{row['lane']}.env", mounts=mounts, workdir=str(HARNESS_ROOT),
                                 command=[PYTHON, "-m", "tests.e2e.harness.lanectl", "serve", "--lane-dir", str(lane_dir)])
        runner_name = f"obs-e2e-{run_id}-runner"
        # INVARIANT(side-effects): the registry's atomic rename stays inside registry/, which never holds private env files. Breaking it exposes other runs' lane secrets to this run's containers.
        # Doc: vault:Projects/Personal Projects/OBS Platform/E2E Harness/Components/Container and Isolation
        runner_mounts = [docker.Mount(run_dir, str(run_dir)),
                         docker.Mount(_registry_dir(), str(_registry_dir())),
                         docker.Mount(E2E_ROOT / "locks", str(E2E_ROOT / "locks")),
                         docker.Mount(HARNESS_ROOT, str(HARNESS_ROOT), ro=True),
                         docker.Mount(Path("/workspace/obs/.venv"), "/workspace/obs/.venv", ro=True)]
        _start_container(docker, run_dir, runner_name, image, role="runner", run_id=run_id,
                             env_file=private / "runner.env", mounts=runner_mounts, add_host_gateway=False,
                             workdir=str(HARNESS_ROOT),
                             command=[PYTHON, "-m", "tests.e2e.harness.orchestrator", "--run-dir", str(run_dir),
                                      "--userbot-lock-timeout", str(args.userbot_lock_timeout),
                                      "--lane-ready-timeout", str(args.lane_ready_timeout)])
        result = _stream_runner(docker, runner_name, run_dir)
        if result not in (0, 1, 2, 3):
            result = 2
        if not (run_dir / "summary.json").exists():
            raise HarnessError("runner exited without summary.json")
    except KeyboardInterrupt:
        result = 2
        _atomic_json(run_dir / "manifest.json", manifest)
        write_summary(run_dir, error="launcher interrupted", exit_code=result)
    except Exception as exc:
        result = 3 if isinstance(exc, UserbotLockTimeout) else 2
        message = str(exc) if isinstance(exc, (HarnessError, UserbotLockTimeout)) else exc.__class__.__name__
        _atomic_json(run_dir / "manifest.json", manifest)
        write_summary(run_dir, error=message, exit_code=result)
        print(f"obs-e2e: {message}", file=sys.stderr, flush=True)
    finally:
        # Ignore repeated interrupts while releasing the resources owned by this exact run.
        for sig in previous_handlers:
            signal.signal(sig, signal.SIG_IGN)
        teardown_errors = []
        if not args.keep_lanes:
            try:
                docker.rm_run(run_id)
            except Exception as exc:
                teardown_errors.append(f"containers: {exc.__class__.__name__}")
        if resync is not None:
            resync.stop()
            resync.join(timeout=30)
            if resync.is_alive():
                teardown_errors.append("credential re-sync thread did not stop")
        try:
            if owns_private:
                shutil.rmtree(private)
        except FileNotFoundError:
            pass
        except OSError as exc:
            teardown_errors.append(f"private files: {exc.__class__.__name__}")
        current = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        if isolation_before is not None:
            try:
                after = isolation.after_run(run_dir, isolation_before,
                                             prod_send_exercised_required=bool(current.get("prod_send")),
                                             registry_dir=_registry_dir())
                proof = isolation.summarize(run_dir, after)
                current["isolation_all_pass"] = proof["all_pass"]
                if result == 0 and "isolation" in current.get("selected_suites", []) and not proof["all_pass"]:
                    result = 1
                    write_summary(run_dir, error="isolation probes failed; see isolation/summary.json", exit_code=result)
            except Exception as exc:
                teardown_errors.append(f"isolation checks: {exc.__class__.__name__}")
            finally:
                if sentinel is not None:
                    try:
                        isolation.stop_host_sentinel(sentinel)
                    except Exception as exc:
                        teardown_errors.append(f"sentinel: {exc.__class__.__name__}")
        # Preserve the runner's measured finish; setup failures still receive an end timestamp.
        current.setdefault("finished_at", _now())
        current["teardown_errors"] = teardown_errors
        if teardown_errors:
            result = 2
            write_summary(run_dir, error="teardown incomplete: " + "; ".join(teardown_errors), exit_code=result)
        current["launcher_exit_code"] = result
        _atomic_json(run_dir / "manifest.json", current)
        if not (run_dir / "timing.json").exists():
            compute_timing(run_dir)
        if teardown_errors:
            print("obs-e2e teardown incomplete: " + "; ".join(teardown_errors), file=sys.stderr, flush=True)
        print(f"obs-e2e run directory: {run_dir}", flush=True)
        if (run_dir / "summary.json").exists():
            summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
            print(summary["summary_line"], flush=True)
        if launch_lock is not None:
            launch_lock.release()
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)
    return result


def _dispatch_offline(args) -> int:
    """Run the standalone binary's external smoke, not an SDK or provider identity test."""
    from . import docker

    if (args.profile != "dispatch-offline" or args.lanes != 1 or args.repeat != 1 or args.keyword
            or args.prod_send or args.keep_lanes or args.canary_cli or args.dispatch_path or not args.cli_path
            or not RUN_ID.fullmatch(args.run_id or "")):
        raise HarnessError("One isolated dispatch lane and an explicit run id are required")
    program = args.cli_path.resolve(strict=True)
    tests = args.tests.resolve(strict=True)
    if (not program.is_file() or not os.access(program, os.X_OK) or not tests.is_file()
            or tests.name != "smoke.py" or tests.parent != program.parent
            or not program.is_relative_to(E2E_ROOT / "obs-140")):
        raise HarnessError("Stage only the matching executable and probe under e2e/obs-140")
    run = E2E_ROOT / "runs" / args.run_id
    run.mkdir(mode=0o700)
    (run / "isolation").mkdir()
    results = run / "evidence"
    results.mkdir()
    _, code = code_identity(args.code, run)
    if code["dirty"] or docker.ps(args.run_id):
        raise HarnessError("A clean harness commit and unused run id are required")
    image = docker._run(["image", "inspect", "--format", "{{.Id}}", "obs-e2e:f7a2726b7f8c"]).stdout.strip()
    manifest = {"run_id": args.run_id, "suite": args.suite, "code": code, "started_at": _now(),
                "prod_send": False, "network": "none", "provider": "scripted", "image": image,
                "cli": {"path": str(program), "sha256": _sha_file(program)}, "probe_sha256": _sha_file(tests)}
    _atomic_json(run / "manifest.json", manifest)
    env = run / "offline.env"
    env.write_text("PATH=/usr/bin:/bin\nLANG=C.UTF-8\n", encoding="ascii")
    name = f"obs-e2e-{args.run_id}-dispatch"
    # INVARIANT(side-effects): neither a service home nor the run root is mounted here.
    # Doc: vault:Projects/Personal Projects/OBS Platform/E2E Harness/Components/Container and Isolation
    mounts = [docker.Mount(program, "/dispatch-slice", ro=True), docker.Mount(tests, "/smoke.py", ro=True),
              docker.Mount(results, "/evidence")]
    result = 2
    try:
        _start_container(docker, run, name, image, role="dispatch", run_id=args.run_id, env_file=env,
                         mounts=mounts, network="none", add_host_gateway=False, workdir="/evidence",
                         command=["/usr/bin/timeout", "--kill-after=5", "420", "/usr/bin/python3", "-I", "-B",
                                  "/smoke.py", "--cli-path", "/dispatch-slice", "--sha256", manifest["cli"]["sha256"],
                                  "--out", "/evidence"])
        status = int(docker._run(["wait", name], timeout=450).stdout.strip())
        (run / "offline.log").write_text(docker.logs(name), encoding="utf-8")
        reports = list(results.glob("*/outcomes.jsonl"))
        if len(reports) != 1:
            raise HarnessError("Missing or ambiguous dispatch evidence")
        rows = [json.loads(line) for line in reports[0].read_text().splitlines()]
        cases = ["pure", "extract", "lineage", "enrollment", "catalogue", "wave", "failures", "crash",
                 "cancel", "controls", "burst", "host_projection", "relay", "relay_once", "relay_faults",
                 "relay_restart", "descriptor"]
        expected = [(s, k) for s in (17, 29, 41) for k in cases]
        passed = [(r["seed"], r["case"]) for r in rows if r["event"] == "case" and r["verdict"] == "pass"]
        overlap = [(r["seed"], r["round"], r["active"]) for r in rows if r["event"] == "overlap"]
        processes = [r for r in rows if r["event"] == "process"]
        ok = (status == 0 and passed == expected and rows[-1].get("event") == "summary"
              and rows[0]["expected"] == cases and rows[-1]["cases"] == len(expected)
              and rows[-1].get("verdict") == "pass" and rows[-1].get("burst_effects") == 450
              and rows[0].get("harness") == manifest["probe_sha256"] and rows[0].get("sha256") == manifest["cli"]["sha256"]
              and all(r["run_id"] == reports[0].parent.name and r["event"] != "failure" for r in rows)
              and overlap == [(s, n, 50) for s in (17, 29, 41) for n in range(3)]
              and len(processes) >= 900 and all(r["sha256"] == manifest["cli"]["sha256"] and r["ticks"] > 0 for r in processes))
        result = 0 if ok else 1
        _atomic_json(run / "summary.json", {"exit_code": result, "container_exit": status, "passed": len(passed),
                                             "expected": len(expected), "processes": len(processes), "overlaps": overlap,
                                             "probe": reports[0].parent.name, "provider": "scripted", "live": "unproved"})
    finally:
        docker.rm_run(args.run_id)
        manifest.update(finished_at=_now(), launcher_exit_code=result)
        _atomic_json(run / "manifest.json", manifest)
        print(f"obs-e2e offline dispatch: {run}, exit {result}", flush=True)
    return result


def run(args) -> int:
    if args.suite == "dispatch-offline":
        return _dispatch_offline(args)
    if {"isolation", "all"}.intersection(part.strip() for part in args.suite.split(",")):
        from . import isolation
        isolation.install_write_audit()  # probe (vii)(d): every write this launcher makes, from now on
    return _run_once(args)


def install_host() -> int:
    from . import docker
    context = HARNESS_ROOT / "deploy" / "obs-e2e"
    # Use exactly ensure_image's content-address calculation; no Docker operation on --help.
    tag = docker._context_digest(context)[:12]
    command = ["sudo", "-n", "bash", docker.to_host_path(context / "install-host.sh"),
               docker.to_host_path(context), tag]
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", "ubuntu-host", shlex.join(command)], check=False)
    return 0 if result.returncode == 0 else 2
