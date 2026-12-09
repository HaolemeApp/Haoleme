from __future__ import annotations

import argparse
import csv
import hashlib
import ipaddress
import json
import os
import select
import re
import secrets
import signal
import shutil
import shlex
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from socket import gethostname

from . import __version__
from ._compat import remove_prefix, shlex_join, unlink_missing
from .cloud import DEFAULT_CLOUD_URL, CloudClient, CloudConfig, CloudSyncer, DeviceSocket, InterruptWatcher, PairingClient, default_config_path, describe_cloud_error, generate_account_token, generate_device_id, get_or_create_machine_id, heartbeat_state_path, next_output_chunk, read_heartbeat_state, write_heartbeat_state
from .crypto import decrypt_account_key, decrypt_action_payload, generate_pair_keypair
from .server import serve
from .store import RunRecord, RunStore, default_db_path


RESERVED_COMMANDS = {
    "server",
    "status",
    "public",
    "ngrok",
    "login",
    "heartbeat",
    "autostart",
    "cloud-login",
    "cloud-logout",
    "cloud-status",
    "project",
    "doctor",
    "sync",
    "update",
}
PUBLIC_URL_RE = re.compile(r"https://[a-zA-Z0-9.-]+\.trycloudflare\.com")
HEARTBEAT_INTERVAL_SECONDS = 45
HEARTBEAT_STAGGER_SECONDS = 20
HEARTBEAT_ACTIVE_POLL_SECONDS = 3
HEARTBEAT_MAINTENANCE_BUDGET_SECONDS = 20
HEARTBEAT_SYNC_RUN_LIMIT = 25
HEARTBEAT_SYNC_MAX_CHUNKS_PER_RUN = 4
HEARTBEAT_MAINTENANCE_RETRY_MIN_SECONDS = 5
HEARTBEAT_MAINTENANCE_RETRY_MAX_SECONDS = 300
BACKGROUND_SYNC_MAX_CHUNKS_PER_RUN = 16
ACTIVE_RUN_RESYNC_SECONDS = 30
GITHUB_UPDATE_JSON_URL = "https://raw.githubusercontent.com/HaolemeApp/Haoleme/main/update.json"
UPDATE_CHECK_INTERVAL_SECONDS = 24 * 60 * 60
UPDATE_NOTICE_INTERVAL_SECONDS = 24 * 60 * 60
UPDATE_CHECK_FINISH_WAIT_SECONDS = 3.2
ORPHANED_RUN_GRACE_SECONDS = 30
INTERRUPT_NOTE = "\n[好了么] Interrupted from mobile app.\n"
OUTPUT_STORE_BATCH_CHARS = 64 * 1024
OUTPUT_STORE_FLUSH_SECONDS = 0.25
REMOTE_ACTION_WAIT_SECONDS = 25


def main(argv: Sequence[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if not raw_args:
        print_help()
        return 2

    # Extract any leading project flags so that
    # "hao --project foo status" still dispatches to status subcommand
    # (instead of treating "status" as a command to run).
    project_from_leading, args = _extract_leading_project(raw_args)

    if not args:
        print_help()
        return 2

    first = args[0]
    if first in {"-h", "--help"}:
        print_help()
        return 0
    if first in {"-v", "-V", "--version"}:
        return version_command(args[1:])
    if first == "server":
        return server_command(args[1:])
    if first == "public":
        return public_command(args[1:])
    if first == "ngrok":
        return ngrok_command(args[1:])
    if first == "status":
        return status_command(args[1:])
    if first == "login":
        return pairing_login_command(args[1:])
    if first == "heartbeat":
        return heartbeat_command(args[1:])
    if first == "autostart":
        return autostart_command(args[1:])
    if first == "cloud-login":
        return cloud_login_command(args[1:])
    if first == "cloud-logout":
        return cloud_logout_command(args[1:])
    if first == "cloud-status":
        return cloud_status_command(args[1:])
    if first == "project":
        return project_command(args[1:])
    if first == "doctor":
        return doctor_command(args[1:])
    if first == "sync":
        return sync_command(args[1:])
    if first == "update":
        return update_command(args[1:])
    if first == "devices":
        return devices_command(args[1:])
    if first == "clear":
        return clear_command(args[1:])
    if first in {"cancel", "stop"}:
        return cancel_command(args[1:])

    # Implicit run: use leading project if present, else let parse_run_args handle
    # (parse_run_args supports the old style with flags before the command too)
    if project_from_leading is not None:
        command = args[:]
        project_override = project_from_leading
    else:
        command, project_override = parse_run_args(args)
    return run_command(command, project_override=project_override)


def server_command(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="hao server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--token",
        default=None,
        help="Bearer token required by /api/* endpoints. Can also use HAOLEME_TOKEN.",
    )
    ns = parser.parse_args(argv)
    serve(ns.host, ns.port, token=ns.token)
    return 0


def public_command(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="hao public")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--token", default=None)
    parser.add_argument("--cloudflared", default="cloudflared")
    ns = parser.parse_args(argv)

    cloudflared = shutil.which(ns.cloudflared) if ns.cloudflared == "cloudflared" else ns.cloudflared
    if not cloudflared:
        print(
            "hao: cloudflared is required for public tunnels.\n"
            "Install it with: brew install cloudflared\n"
            "Linux: https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/",
            file=sys.stderr,
        )
        return 127

    token = ns.token or os.environ.get("HAOLEME_TOKEN") or secrets.token_urlsafe(24)
    local_url = f"http://{ns.host}:{ns.port}"

    print("Starting 好了么 local server...")
    print(f"Local:  {local_url}")
    print(f"Token:  {token}")
    print("Starting Cloudflare quick tunnel...")

    server_thread = threading.Thread(
        target=serve,
        args=(ns.host, ns.port),
        kwargs={"token": token},
        daemon=True,
    )
    server_thread.start()
    time.sleep(0.5)

    proc = subprocess.Popen(
        [cloudflared, "tunnel", "--url", local_url],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    public_url_seen = threading.Event()

    def stream_tunnel_output() -> None:
        if proc.stdout is None:
            return
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            match = PUBLIC_URL_RE.search(line)
            if match and not public_url_seen.is_set():
                public_url_seen.set()
                print()
                print("Use this in the Android app:")
                print(f"Server: {match.group(0)}")
                print(f"Token:  {token}")
                print()

    output_thread = threading.Thread(target=stream_tunnel_output, daemon=True)
    output_thread.start()

    try:
        return proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        return 130


def ngrok_command(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="hao ngrok")
    parser.add_argument("--domain", required=True, help="Your fixed ngrok dev domain, like abc.ngrok-free.dev.")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--token", default=None)
    parser.add_argument("--ngrok", default="ngrok")
    ns = parser.parse_args(argv)

    ngrok = shutil.which(ns.ngrok) if ns.ngrok == "ngrok" else ns.ngrok
    if not ngrok:
        print(
            "hao: ngrok is required for fixed free dev domains.\n"
            "Install it with: brew install ngrok/ngrok/ngrok\n"
            "Then run: ngrok config add-authtoken <YOUR_NGROK_AUTHTOKEN>",
            file=sys.stderr,
        )
        return 127

    token = ns.token or os.environ.get("HAOLEME_TOKEN") or secrets.token_urlsafe(24)
    local_url = f"http://{ns.host}:{ns.port}"
    public_url = f"https://{remove_prefix(remove_prefix(ns.domain, 'https://'), 'http://').rstrip('/')}"

    print("Starting 好了么 local server...")
    print(f"Local:  {local_url}")
    print(f"Server: {public_url}")
    print(f"Token:  {token}")
    print("Starting ngrok fixed dev domain tunnel...")

    server_thread = threading.Thread(
        target=serve,
        args=(ns.host, ns.port),
        kwargs={"token": token},
        daemon=True,
    )
    server_thread.start()
    time.sleep(0.5)

    proc = subprocess.Popen(
        [ngrok, "http", str(ns.port), "--url", remove_prefix(remove_prefix(ns.domain, "https://"), "http://").rstrip("/")],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    print()
    print("Use this in the Android app:")
    print(f"Server: {public_url}")
    print(f"Token:  {token}")
    print()

    try:
        if proc.stdout is not None:
            for line in proc.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()
        return proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        return 130


def project_command(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="hao project")
    subparsers = parser.add_subparsers(dest="action")

    use_parser = subparsers.add_parser("use", help="Set the default project for future hao runs.")
    use_parser.add_argument("name", help="Project name, for example: website or paper-tests")

    subparsers.add_parser("clear", help="Stop assigning future runs to a default project.")
    subparsers.add_parser("status", help="Show the current default project.")

    ns = parser.parse_args(argv)
    if ns.action == "use":
        name = normalize_project_name(ns.name)
        if not name:
            print("hao project: project name cannot be empty", file=sys.stderr)
            return 2
        save_default_project(name)
        print(f"Default project: {name}")
        print("Future hao runs will be grouped there. Use --no-project for one run outside projects.")
        return 0
    if ns.action == "clear":
        save_default_project("")
        print("Default project cleared. Future hao runs will not be grouped by project.")
        return 0

    configured_project = configured_default_project()
    project = default_project()
    if project:
        source = "configured" if configured_project else "git"
        print(f"Default project: {project} ({source})")
        print("One-off override: hao --project other <command>")
        print("One-off outside projects: hao --no-project <command>")
    else:
        print("Default project: none")
        print("Set one with: hao project use NAME")
    return 0


def parse_run_args(argv: Sequence[str]) -> tuple[list[str], str | None]:
    args = list(argv)
    project_override: str | None = None
    command: list[str] = []
    i = 0
    while i < len(args):
        item = args[i]
        if item == "--":
            command = args[i + 1 :]
            break
        if item in {"--project", "-p"}:
            if i + 1 >= len(args):
                print("hao: --project requires a name", file=sys.stderr)
                return [], None
            project_override = normalize_project_name(args[i + 1])
            i += 2
            continue
        if item.startswith("--project="):
            project_override = normalize_project_name(item.split("=", 1)[1])
            i += 1
            continue
        if item == "--no-project":
            project_override = ""
            i += 1
            continue
        command = args[i:]
        break
    return command, project_override


def _extract_leading_project(args: Sequence[str]) -> tuple[str | None, list[str]]:
    """Strip leading --project / --no-project flags (for use before subcommand dispatch).
    Returns (project_override or None, remaining_args)
    """
    args = list(args)
    project_override: str | None = None
    i = 0
    while i < len(args):
        item = args[i]
        if item in {"--project", "-p"}:
            if i + 1 >= len(args):
                print("hao: --project requires a name", file=sys.stderr)
                return None, args
            project_override = normalize_project_name(args[i + 1])
            del args[i:i+2]
            continue
        if item.startswith("--project="):
            project_override = normalize_project_name(item.split("=", 1)[1])
            del args[i]
            continue
        if item == "--no-project":
            project_override = ""
            del args[i]
            continue
        break
    return project_override, args


def normalize_project_name(value: str | None) -> str:
    return (value or "").strip()[:80]


def configured_default_project() -> str:
    config_path = default_config_path()
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    projects = data.get("projects")
    if not isinstance(projects, dict):
        return ""
    return normalize_project_name(str(projects.get("default") or ""))


def default_project(cwd: str | Path | None = None) -> str:
    configured = configured_default_project()
    if configured:
        return configured
    return auto_git_project(cwd)


def auto_git_project(cwd: str | Path | None = None) -> str:
    workdir = str(Path(cwd or os.getcwd()).expanduser())
    try:
        proc = subprocess.run(
            ["git", "-C", workdir, "rev-parse", "--show-toplevel"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    root = proc.stdout.strip()
    if not root:
        return ""
    return normalize_project_name(Path(root).name)


def save_default_project(project: str) -> None:
    config_path = default_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, object] = {}
    if config_path.exists():
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            data = {}
    projects = data.get("projects")
    if not isinstance(projects, dict):
        projects = {}
    if project:
        projects["default"] = normalize_project_name(project)
    else:
        projects.pop("default", None)
    data["projects"] = projects
    config_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        config_path.chmod(0o600)
    except OSError:
        pass


def status_command(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="hao status")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--project", default="", help="Filter by project")
    parser.add_argument("--status", default="", help="Filter by status (running|created|succeeded|failed|cancelled)")
    parser.add_argument("--active", action="store_true", help="Only show non-terminal runs")
    parser.add_argument("--json", action="store_true", help="Output as JSON")
    ns = parser.parse_args(argv)

    store = RunStore()
    runs = store.list_runs(limit=max(ns.limit, 1))

    def matches(r: RunRecord) -> bool:
        if ns.project and r.project != ns.project:
            return False
        if ns.active and r.status not in ("created", "running"):
            return False
        if ns.status:
            s = ns.status.lower()
            if s == "running":
                if r.status not in ("created", "running"):
                    return False
            elif r.status != s:
                return False
        return True

    filtered = [r for r in runs if matches(r)]

    if ns.json:
        import json as _json
        data = [r.to_dict() for r in filtered]
        print(_json.dumps({"runs": data}, indent=2, ensure_ascii=False))
        return 0

    if not filtered:
        print("No matching runs.")
        return 0

    print(f"Showing {len(filtered)} run(s):")
    for run in filtered:
        ec = "" if run.exit_code is None else f" exit={run.exit_code}"
        proj = f" [{run.project}]" if run.project else ""
        # simple duration
        dur = ""
        try:
            from datetime import datetime, timezone
            start = datetime.fromisoformat(run.started_at.replace("Z", "+00:00"))
            if run.ended_at:
                end = datetime.fromisoformat(run.ended_at.replace("Z", "+00:00"))
            else:
                end = datetime.now(timezone.utc)
            secs = max(0, int((end - start).total_seconds()))
            dur = f" {secs}s"
        except Exception:
            pass
        last_out = ""
        tail = (run.output_tail or run.stderr_tail or run.stdout_tail or "").strip()
        if tail:
            last_out = " | " + (tail.splitlines()[-1][:70] if tail else "")
        sync_mark = "" if run.cloud_synced_at else " (pending sync)"
        print(f"{run.id[:8]} {run.status:9}{dur}{proj} {run.commandText}{ec}{last_out}{sync_mark}")
    return 0


def devices_command(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="hao devices")
    subparsers = parser.add_subparsers(dest="action")
    subparsers.add_parser("list", help="List paired devices and their status.")
    rename_p = subparsers.add_parser("rename", help="Rename a device.")
    rename_p.add_argument("device_id", help="Device ID (or use current if 'self' or omitted in some flows)")
    rename_p.add_argument("name", help="New display name")
    revoke_p = subparsers.add_parser("revoke", help="Revoke (disconnect) a device. This device will stop syncing.")
    revoke_p.add_argument("device_id", help="Device ID to revoke")
    ns = parser.parse_args(argv)

    config = CloudConfig.load()
    if config is None:
        print("hao devices: cloud is not configured. Run: hao login or hao cloud-login", file=sys.stderr)
        return 1

    client = CloudClient(config, timeout=10.0)

    action = ns.action or "list"
    if action == "list":
        try:
            devices = client.list_devices()
        except Exception as exc:
            print(f"hao devices list failed: {describe_cloud_error(exc)}", file=sys.stderr)
            return 1
        if not devices:
            print("No devices.")
            return 0
        print("Devices:")
        for d in devices:
            did = d.get("id", "")
            name = d.get("name", did)
            online = "online" if d.get("online") else "offline"
            last = d.get("lastSeenAt", "") or d.get("tokenLastUsedAt", "")
            gpus = d.get("gpus") or []
            gpu_info = f" GPUs={len(gpus)}" if gpus else ""
            print(f"  {did}  {name}  [{online}]{gpu_info}  last={last}")
        return 0

    if action == "rename":
        did = ns.device_id
        if did in ("self", ".", ""):
            did = config.device_id or ""
        if not did:
            print("hao devices rename: device_id required (or configure one)", file=sys.stderr)
            return 2
        name = ns.name.strip()
        if not name:
            print("hao devices rename: name required", file=sys.stderr)
            return 2
        try:
            dev = client.rename_device(did, name)
            print(f"Renamed device {did} -> {dev.get('name', name)}")
            return 0
        except Exception as exc:
            print(f"hao devices rename failed: {describe_cloud_error(exc)}", file=sys.stderr)
            return 1

    if action == "revoke":
        did = ns.device_id
        if not did:
            print("hao devices revoke: device_id required", file=sys.stderr)
            return 2
        if did == config.device_id:
            print("Warning: revoking the current device. You may need to re-login.", file=sys.stderr)
        try:
            ok = client.revoke_device(did)
            if ok:
                print(f"Revoked device {did}")
                return 0
            else:
                print(f"Revoke may have failed for {did}")
                return 1
        except Exception as exc:
            print(f"hao devices revoke failed: {describe_cloud_error(exc)}", file=sys.stderr)
            return 1

    print("Unknown devices action. Use: list | rename | revoke")
    return 2


def clear_command(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="hao clear")
    parser.add_argument("--all", action="store_true", help="Delete all local runs (including running).")
    parser.add_argument("--completed", action="store_true", help="Delete only terminal runs (succeeded/failed/cancelled).")
    parser.add_argument("--project", default="", help="Only runs in this project.")
    parser.add_argument("--older-than", type=int, default=0, help="Delete runs older than N days (based on started_at).")
    parser.add_argument("--yes", "-y", action="store_true", help="Do not prompt for confirmation.")
    parser.add_argument("--cloud", action="store_true", help="Also clear runs from the cloud server (irreversible).")
    ns = parser.parse_args(argv)

    store = RunStore()
    all_runs = store.list_runs(limit=10_000)

    def is_old(r: RunRecord) -> bool:
        if ns.older_than <= 0:
            return True
        try:
            from datetime import datetime, timezone, timedelta
            dt = datetime.fromisoformat(r.started_at.replace("Z", "+00:00"))
            cutoff = datetime.now(timezone.utc) - timedelta(days=ns.older_than)
            return dt < cutoff
        except Exception:
            return False

    to_delete = []
    for r in all_runs:
        if ns.project and r.project != ns.project:
            continue
        if not is_old(r):
            continue
        status = r.status
        if ns.all:
            to_delete.append(r)
        elif ns.completed:
            if status in ("succeeded", "failed", "cancelled"):
                to_delete.append(r)
        else:
            # default: clear completed
            if status in ("succeeded", "failed", "cancelled"):
                to_delete.append(r)

    if not to_delete:
        print("No matching local runs to clear.")
        # still allow cloud clear below
    else:
        print(f"Will delete {len(to_delete)} local run(s).")
        for r in to_delete[:5]:
            print(f"  {r.id[:8]} {r.status} {r.project or ''} {r.commandText[:60]}")
        if len(to_delete) > 5:
            print(f"  ... and {len(to_delete)-5} more")

    if not ns.yes and to_delete:
        ans = input("Proceed with local clear? [y/N] ").strip().lower()
        if ans not in ("y", "yes"):
            print("Aborted local clear.")
            # still consider cloud
            to_delete = []

    deleted_local = 0
    for r in to_delete:
        if store.delete_run(r.id):
            deleted_local += 1
    if deleted_local:
        print(f"Deleted {deleted_local} local run(s).")

    if ns.cloud:
        config = CloudConfig.load()
        if config is None:
            print("No cloud configured; skipping cloud clear. (Run hao login)", file=sys.stderr)
        else:
            if not ns.yes:
                ans = input("Also CLEAR ALL runs on the CLOUD? This is irreversible. [y/N] ").strip().lower()
                if ans not in ("y", "yes"):
                    print("Skipping cloud clear.")
                else:
                    client = CloudClient(config, timeout=15.0)
                    try:
                        cnt = client.clear_all_runs()
                        print(f"Cloud clear requested (deleted ~{cnt if cnt >= 0 else 'unknown'}).")
                    except Exception as exc:
                        print(f"Cloud clear failed: {describe_cloud_error(exc)}", file=sys.stderr)
                        return 1
    return 0


def cancel_command(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="hao stop")
    parser.add_argument("run_id", help="Run ID (full or prefix)")
    parser.add_argument("--force", action="store_true", help="Kill even if not found locally (try cloud interrupt).")
    ns = parser.parse_args(argv)

    rid = ns.run_id.strip()
    store = RunStore()
    run = None
    for r in store.list_runs(limit=500):
        if r.id == rid or r.id.startswith(rid):
            run = r
            break

    client = None
    config = CloudConfig.load()
    if config:
        client = CloudClient(config, timeout=10.0)

    if run is None:
        if ns.force and client:
            print(f"Run {rid} not in local DB; requesting interrupt on cloud...")
            try:
                client.request_interrupt(rid)
                print("Interrupt requested via cloud.")
                return 0
            except Exception as exc:
                print(f"Interrupt request failed: {describe_cloud_error(exc)}", file=sys.stderr)
                return 1
        print(f"Run not found locally: {rid}. Use --force to attempt cloud interrupt.", file=sys.stderr)
        return 2

    print(f"Cancelling: {run.id[:8]} {run.status} {run.commandText[:50]}")

    interrupted = False
    if run.pid and is_process_running(run.pid):
        print(f"Killing PID {run.pid} ...")
        kill_process_tree(run.pid)
        interrupted = True

    note = "\n[hao] Cancelled from CLI.\n"
    store.cancel_run(run.id, note)

    if client:
        try:
            # Prefer the interrupt endpoint (will be picked by heartbeat if active)
            resp = client.request_interrupt(run.id)
            print(f"Cloud interrupt requested: {resp}")
        except Exception as exc:
            # Fallback: push the cancelled state directly
            print(f"Direct interrupt failed ({exc}); pushing cancelled state...")
            try:
                updated = store.get_run(run.id)
                if updated:
                    client.upsert_run(updated, include_output=False)
            except Exception as e2:
                print(f"Cloud sync warning: {describe_cloud_error(e2)}", file=sys.stderr)

    print(f"Marked cancelled locally: {run.id[:8]}")
    return 0


def cloud_login_command(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="hao cloud-login")
    parser.add_argument("--api-url", default=os.environ.get("HAOLEME_CLOUD_URL", DEFAULT_CLOUD_URL))
    parser.add_argument("--account", default=os.environ.get("HAOLEME_ACCOUNT", "default"))
    parser.add_argument("--token", default=os.environ.get("HAOLEME_ACCOUNT_TOKEN", ""))
    parser.add_argument("--skip-check", action="store_true")
    ns = parser.parse_args(argv)

    api_url = ns.api_url.strip().rstrip("/")
    if not api_url:
        print(
            "hao: missing --api-url.\n"
            "Example: hao cloud-login --api-url https://api.haoleme.cloud --account alice",
            file=sys.stderr,
        )
        return 2

    token = ns.token.strip() or generate_account_token()
    device_name = gethostname() or "好了么 CLI"
    config = CloudConfig(
        api_url=api_url,
        account=ns.account.strip() or "default",
        token=token,
        device_id=generate_device_id(),
        device_name=device_name,
        machine_id=get_or_create_machine_id(),
    )

    if not ns.skip_check:
        try:
            CloudClient(config).health()
        except Exception as exc:
            print(f"hao: cloud health check failed: {exc}", file=sys.stderr)
            print("Use --skip-check if the cloud service is not deployed yet.", file=sys.stderr)
            return 1

    config.save()
    print("好了么 cloud login saved.")
    print(f"Config:  {default_config_path()}")
    print(f"Server:  {config.api_url}")
    print(f"Account: {config.account}")
    print(f"Device:  {config.device_name}")
    print(f"Token:   {config.token}")
    print()
    print("Use the same Server and Token in the Android app.")
    print("Future hao commands will sync to cloud automatically.")
    _started, message = restart_heartbeat_daemon()
    print(f"Heartbeat: {message}")
    return 0


def pairing_login_command(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="hao login")
    parser.add_argument(
        "relay_url",
        nargs="?",
        default="",
        help="Private relay URL, for example https://hao.example.com",
    )
    parser.add_argument("--api-url", default="", help=argparse.SUPPRESS)
    parser.add_argument("--relay", default="", help="Private relay URL (alias for the positional URL).")
    parser.add_argument("--device", default=os.environ.get("HAOLEME_DEVICE_NAME", gethostname() or "好了么 CLI"))
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--new-device", action="store_true", help="Ignore the saved device id and pair this machine as a new device.")
    parser.add_argument("--reuse-saved-device", action="store_true", help="Trust and reuse the saved device id, then bind it to this machine.")
    parser.add_argument("--yes", "-y", action="store_true", help="Skip login prompts and use the default or explicitly supplied relay.")
    ns = parser.parse_args(argv)

    supplied_urls = [value.strip().rstrip("/") for value in (ns.relay_url, ns.relay, ns.api_url) if value.strip()]
    if len(set(supplied_urls)) > 1:
        parser.error("provide the relay URL only once")
    existing_config = CloudConfig.load()

    configured_url = (
        os.environ.get("HAOLEME_RELAY_URL", "").strip().rstrip("/")
        or os.environ.get("HAOLEME_CLOUD_URL", "").strip().rstrip("/")
    )
    try:
        if supplied_urls:
            raw_api_url = supplied_urls[0]
        elif configured_url:
            raw_api_url = configured_url
        elif not ns.yes and stdin_is_interactive():
            raw_api_url = prompt_login_relay_url()
        else:
            raw_api_url = DEFAULT_CLOUD_URL
    except KeyboardInterrupt:
        print("\nhao: login cancelled.", file=sys.stderr)
        return 130
    try:
        api_url = normalize_relay_login_url(raw_api_url)
    except ValueError as exc:
        parser.error(str(exc))
    client = PairingClient(api_url)
    machine_id = get_or_create_machine_id()
    existing_device_id = reusable_login_device_id(existing_config, api_url, machine_id, ns.new_device, ns.reuse_saved_device)
    public_key, private_key = generate_pair_keypair()
    try:
        started = client.start(ns.device, existing_device_id, public_key, machine_id)
    except Exception as exc:
        print(f"hao: could not start login: {exc}", file=sys.stderr)
        parsed_login_url = urllib.parse.urlsplit(api_url)
        if parsed_login_url.scheme == "http" and is_local_relay_host(parsed_login_url.hostname or ""):
            print("Make sure the LAN Relay is running and reachable.", file=sys.stderr)
            print("Run hao login interactively to start one on this computer.", file=sys.stderr)
            if is_loopback_relay_host(parsed_login_url.hostname or ""):
                print("127.0.0.1 points to the phone itself after scanning.", file=sys.stderr)
                print("Use the LAN IP printed by hao login, for example 192.168.1.20:8000.", file=sys.stderr)
        else:
            print("For a private relay, use: hao login https://hao.example.com", file=sys.stderr)
        return 1

    code = str(started.get("code", ""))
    pair_token = str(started.get("pairToken", ""))
    if not code or not pair_token:
        print("hao: cloud did not return a pair code", file=sys.stderr)
        return 1

    print("好了么 login")
    print()
    pair_url = build_pair_url(api_url, code)

    server_label = login_server_label(api_url)
    print("Server: " + server_label)
    if server_label == "Private Relay":
        print("Address: " + api_url)
    print()

    print("Open the 好了么 Android app and enter this pair code:")
    print()
    print(f"  {code}")
    print()
    print("Or scan this QR code with the phone camera:")
    print()
    print_qr(pair_url)
    print()
    print(f"Device: {ns.device}")
    if existing_device_id:
        print("Reusing this computer's previous 好了么 device.")
    elif ns.new_device:
        print("Pairing as a new 好了么 device.")
    print("Waiting for pairing...")

    paired = False
    try:
        deadline = time.monotonic() + max(30, ns.timeout)
        while time.monotonic() < deadline:
            time.sleep(2)
            try:
                status = client.status(code, pair_token)
            except Exception:
                continue
            if status.get("status") != "confirmed":
                continue

            token = str(status.get("token", "")).strip()
            account = str(status.get("account", "default")).strip() or "default"
            device_id = str(status.get("deviceId", "")).strip()
            device_name = str(status.get("deviceName", ns.device)).strip() or ns.device
            encrypted_account_key = str(status.get("encryptedAccountKey", "")).strip()
            encryption_key = ""
            if encrypted_account_key:
                try:
                    encryption_key = decrypt_account_key(encrypted_account_key, private_key)
                except Exception as exc:
                    print(f"hao: could not decrypt 好了么 encryption key: {exc}", file=sys.stderr)
                    return 1
            if not token:
                print("hao: cloud returned an empty account token", file=sys.stderr)
                return 1

            config = CloudConfig(
                api_url=api_url,
                account=account,
                token=token,
                device_id=device_id,
                device_name=device_name,
                machine_id=machine_id,
                encryption_key=encryption_key,
            )
            config.save()
            paired = True
            print()
            print("Login success.")
            print(f"Config: {default_config_path()}")
            print(f"Server: {server_label}")
            print(f"Device: {device_name}")
            print("Encryption: enabled" if encryption_key else "Encryption: not enabled for this pairing")
            print("Future hao commands will sync to this server automatically.")
            _started, message = restart_heartbeat_daemon()
            print(f"Heartbeat: {message}")
            return 0
    except KeyboardInterrupt:
        print("\nhao: login cancelled.", file=sys.stderr)
        return 130
    finally:
        if not paired:
            try:
                client.cancel(code, pair_token)
            except Exception:
                pass

    print("hao: login timed out. Pair code cancelled. Run hao login again to get a new code.", file=sys.stderr)
    return 1


def reusable_login_device_id(
    existing_config: CloudConfig | None,
    api_url: str,
    machine_id: str,
    force_new: bool = False,
    force_reuse: bool = False,
) -> str:
    if force_new or existing_config is None:
        return ""
    if existing_config.api_url.rstrip("/") != api_url.rstrip("/"):
        return ""
    if force_reuse:
        return existing_config.device_id
    if existing_config.machine_id and existing_config.machine_id == machine_id:
        return existing_config.device_id
    return ""


def heartbeat_command(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="hao heartbeat")
    parser.add_argument("action", nargs="?", choices=["start", "stop", "status", "run"], default="status")
    ns = parser.parse_args(argv)

    if ns.action == "start":
        started, message = start_heartbeat_daemon()
        print(f"Heartbeat: {message}")
        return 0 if started else 1
    if ns.action == "stop":
        stopped, message = stop_heartbeat_daemon()
        print(f"Heartbeat: {message}")
        return 0 if stopped else 1
    if ns.action == "run":
        return heartbeat_run_foreground()

    pid = read_heartbeat_pid()
    if pid and is_heartbeat_process_running(pid):
        print(f"Heartbeat: running (pid {pid})")
        print(f"Interval:  {HEARTBEAT_INTERVAL_SECONDS}s")
        print(f"Log:       {heartbeat_log_path()}")
        state = read_heartbeat_state()
        if state:
            print(f"Last OK:   {state.get('lastOkAt') or 'never'}")
            if state.get("lastSyncAt"):
                print(f"Last sync: {state.get('lastSyncAt')} ({state.get('lastSyncedRuns', 0)} run(s))")
            if state.get("lastError"):
                print(f"Last err:  {state.get('lastError')}")
            if state.get("lastMetricsError"):
                print(f"Metrics:   {state.get('lastMetricsError')}")
            print(f"Socket:    {'websocket' if state.get('wsConnected') else 'http'}")
        return 0
    print("Heartbeat: stopped")
    state = read_heartbeat_state()
    if state:
        print(f"Last OK:   {state.get('lastOkAt') or 'never'}")
        if state.get("lastError"):
            print(f"Last err:  {state.get('lastError')}")
    print("Run: hao heartbeat start")
    return 1


def autostart_command(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="hao autostart")
    parser.add_argument("action", nargs="?", choices=["enable", "disable", "status"], default="status")
    ns = parser.parse_args(argv)
    if ns.action == "status":
        enabled = is_autostart_enabled()
        print("Autostart: enabled" if enabled else "Autostart: disabled")
        return 0 if enabled else 1
    ok, message = configure_autostart(ns.action == "enable")
    print(f"Autostart: {message}")
    return 0 if ok else 1


def autostart_marker_path() -> Path:
    return default_config_path().with_name("autostart.json")


def macos_launch_agent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / "cloud.haoleme.heartbeat.plist"


def linux_systemd_unit_path() -> Path:
    return Path.home() / ".config" / "systemd" / "user" / "haoleme-heartbeat.service"


def is_autostart_enabled() -> bool:
    if os.name == "nt":
        return autostart_marker_path().exists()
    if sys.platform == "darwin":
        return macos_launch_agent_path().exists()
    return linux_systemd_unit_path().exists()


def configure_autostart(enabled: bool) -> tuple[bool, str]:
    try:
        if os.name == "nt":
            return configure_windows_autostart(enabled)
        if sys.platform == "darwin":
            return configure_macos_autostart(enabled)
        return configure_linux_autostart(enabled)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)


def configure_windows_autostart(enabled: bool) -> tuple[bool, str]:
    task_name = "Haoleme Heartbeat"
    marker = autostart_marker_path()
    if enabled:
        python = Path(sys.executable)
        pythonw = python.with_name("pythonw.exe")
        executable = pythonw if pythonw.exists() else python
        command = f'"{executable}" -m haoleme heartbeat start'
        result = subprocess.run(
            ["schtasks", "/Create", "/SC", "ONLOGON", "/TN", task_name, "/TR", command, "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            timeout=15,
            **windows_no_window_kwargs(),
        )
        if result.returncode != 0:
            return False, (result.stderr or "could not create Windows startup task").strip()
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text('{"enabled":true}\n', encoding="utf-8")
        return True, "enabled"
    subprocess.run(
        ["schtasks", "/Delete", "/TN", task_name, "/F"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=15,
        **windows_no_window_kwargs(),
    )
    unlink_missing(marker)
    return True, "disabled"


def configure_macos_autostart(enabled: bool) -> tuple[bool, str]:
    import plistlib

    path = macos_launch_agent_path()
    domain = f"gui/{os.getuid()}"
    if not enabled:
        subprocess.run(["launchctl", "bootout", domain, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        unlink_missing(path)
        return True, "disabled"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "Label": "cloud.haoleme.heartbeat",
        "ProgramArguments": [sys.executable, "-m", "haoleme", "heartbeat", "start"],
        "RunAtLoad": True,
        "StandardOutPath": str(heartbeat_log_path()),
        "StandardErrorPath": str(heartbeat_log_path()),
        "ProcessType": "Background",
    }
    with path.open("wb") as handle:
        plistlib.dump(payload, handle)
    subprocess.run(["launchctl", "bootout", domain, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    result = subprocess.run(["launchctl", "bootstrap", domain, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, check=False)
    if result.returncode != 0:
        return False, (result.stderr or "could not load LaunchAgent").strip()
    return True, "enabled"


def configure_linux_autostart(enabled: bool) -> tuple[bool, str]:
    path = linux_systemd_unit_path()
    if not enabled:
        subprocess.run(["systemctl", "--user", "disable", "--now", "haoleme-heartbeat.service"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        unlink_missing(path)
        subprocess.run(["systemctl", "--user", "daemon-reload"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        return True, "disabled"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "[Unit]\nDescription=Haoleme heartbeat startup\nAfter=network-online.target\n\n"
        "[Service]\nType=oneshot\nExecStart=" + shlex.quote(sys.executable) + " -m haoleme heartbeat start\n"
        "RemainAfterExit=yes\n\n[Install]\nWantedBy=default.target\n",
        encoding="utf-8",
    )
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["systemctl", "--user", "enable", "--now", "haoleme-heartbeat.service"], check=True, stdout=subprocess.DEVNULL)
    return True, "enabled"


def heartbeat_pid_path() -> Path:
    return default_config_path().with_name("heartbeat.pid")


def heartbeat_log_path() -> Path:
    return default_config_path().with_name("heartbeat.log")


def heartbeat_start_lock_path() -> Path:
    return default_config_path().with_name("heartbeat-start.lock")


def heartbeat_daemon_lock_path() -> Path:
    return default_config_path().with_name("heartbeat-daemon.lock")


def acquire_process_file_lock(path: Path, *, blocking: bool) -> object | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
            msvcrt.locking(lock_file.fileno(), mode, 1)
        else:
            import fcntl

            operation = fcntl.LOCK_EX
            if not blocking:
                operation |= fcntl.LOCK_NB
            fcntl.flock(lock_file.fileno(), operation)
    except (ImportError, OSError):
        lock_file.close()
        return None
    return lock_file


def read_heartbeat_pid() -> int | None:
    try:
        raw = heartbeat_pid_path().read_text(encoding="utf-8").strip()
        return int(raw) if raw else None
    except (OSError, ValueError):
        return None


def is_process_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        return is_windows_process_running(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def windows_no_window_kwargs() -> dict[str, int]:
    """Hide short-lived helper processes without hiding monitored commands."""
    if os.name != "nt":
        return {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return {"creationflags": flags} if flags else {}


def is_heartbeat_process_running(pid: int) -> bool:
    """Return true only when pid belongs to this user's heartbeat daemon."""
    if not is_process_running(pid):
        return False
    command = ""
    if os.name == "posix":
        proc_cmdline = Path("/proc") / str(pid) / "cmdline"
        try:
            command = proc_cmdline.read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            try:
                command = subprocess.check_output(
                    ["ps", "-p", str(pid), "-o", "command="],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
            except (OSError, subprocess.SubprocessError):
                return False
    else:
        try:
            command = subprocess.check_output(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"(Get-CimInstance Win32_Process -Filter \"ProcessId = {pid}\").CommandLine",
                ],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=3,
                **windows_no_window_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            return False
    normalized = " ".join(command.split()).lower()
    return re.search(r"(?:^|\s)-m\s+haoleme\s+heartbeat\s+run(?:\s|$)", normalized) is not None


def is_windows_process_running(pid: int) -> bool:
    try:
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
            check=False,
            **windows_no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False

    for row in csv.reader(result.stdout.splitlines()):
        if len(row) >= 2 and row[1].strip() == str(pid):
            return True
    return False


def terminate_windows_process(pid: int) -> bool:
    try:
        result = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
            **windows_no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 or not is_windows_process_running(pid)


def restart_heartbeat_daemon() -> tuple[bool, str]:
    """Replace any running heartbeat so login always starts sending current metrics."""
    stop_heartbeat_daemon()
    return start_heartbeat_daemon()


def start_heartbeat_daemon() -> tuple[bool, str]:
    config = CloudConfig.load()
    if config is None:
        return False, "not configured (run hao login)"

    start_lock = acquire_process_file_lock(heartbeat_start_lock_path(), blocking=True)
    if start_lock is None:
        return False, "could not acquire heartbeat startup lock"
    try:
        pid_path = heartbeat_pid_path()
        pid = read_heartbeat_pid()
        if pid and is_heartbeat_process_running(pid):
            state = read_heartbeat_state()
            if state.get("haolemeVersion") != __version__:
                stop_heartbeat_daemon()
            else:
                return True, f"already running (pid {pid})"

        pid_path.parent.mkdir(parents=True, exist_ok=True)
        unlink_missing(pid_path)
        log_path = heartbeat_log_path()
        with log_path.open("a", encoding="utf-8") as log_file:
            popen_kwargs: dict[str, object] = {
                "stdin": subprocess.DEVNULL,
                "stdout": log_file,
                "stderr": subprocess.STDOUT,
                "close_fds": True,
            }
            if os.name == "nt":
                # Keep the heartbeat alive after the PowerShell/cmd window or
                # the monitored hao process exits.
                popen_kwargs["creationflags"] = (
                    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    | getattr(subprocess, "DETACHED_PROCESS", 0)
                    | getattr(subprocess, "CREATE_NO_WINDOW", 0)
                )
            else:
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(
                [sys.executable, "-m", "haoleme", "heartbeat", "run"],
                **popen_kwargs,
            )
        pid_path.write_text(f"{proc.pid}\n", encoding="utf-8")
        time.sleep(0.2)
        if proc.poll() is not None:
            if read_heartbeat_pid() == proc.pid:
                unlink_missing(pid_path)
            return False, f"exited immediately; check {log_path}"
        return True, f"started (pid {proc.pid})"
    finally:
        start_lock.close()


def stop_heartbeat_daemon() -> tuple[bool, str]:
    pid_path = heartbeat_pid_path()
    pid = read_heartbeat_pid()
    if not pid or not is_heartbeat_process_running(pid):
        unlink_missing(pid_path)
        return False, "not running"
    if os.name == "nt":
        if not terminate_windows_process(pid):
            return False, f"could not stop pid {pid}"
        unlink_missing(pid_path)
        return True, f"stopped (pid {pid})"
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as exc:
        return False, f"could not stop pid {pid}: {exc}"
    unlink_missing(pid_path)
    return True, f"stopped (pid {pid})"


def heartbeat_initial_delay(config: CloudConfig) -> int:
    seed = config.device_id or config.machine_id or config.device_name or gethostname() or "haoleme"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % HEARTBEAT_STAGGER_SECONDS


def _parse_int(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    try:
        value = str(value).strip()
    except Exception:
        return None
    if not value:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def collect_heartbeat_metrics() -> tuple[list, dict, str]:
    """Collect best-effort metrics without ever suppressing device presence."""
    errors: list[str] = []
    try:
        gpus = collect_gpu_stats()
    except Exception as exc:
        gpus = []
        errors.append(f"GPU: {type(exc).__name__}: {exc}")
    try:
        cpu = collect_cpu_stats()
    except Exception as exc:
        cpu = {"cores": os.cpu_count() or 1}
        errors.append(f"CPU/memory: {type(exc).__name__}: {exc}")
    return gpus, cpu, "; ".join(errors)[:500]


def _collect_nvidia_gpu_stats() -> list:
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return []
    try:
        proc = subprocess.run(
            [
                nvidia_smi,
                "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            **windows_no_window_kwargs(),
        )
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    gpus = []
    for line in proc.stdout.decode("utf-8", errors="replace").strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 6:
            continue
        gpus.append({
            "index": _parse_int(parts[0]),
            "name": parts[1][:80],
            "utilization": _parse_int(parts[2]),
            "memoryUsed": _parse_int(parts[3]),
            "memoryTotal": _parse_int(parts[4]),
            "temperature": _parse_int(parts[5]),
        })
    processes_by_uuid = _collect_nvidia_compute_apps()
    if processes_by_uuid:
        uuid_by_index = _collect_nvidia_gpu_uuids()
        for gpu in gpus:
            uuid = uuid_by_index.get(gpu.get("index"))
            gpu["processes"] = list(processes_by_uuid.get(uuid, []))[:16]
    return gpus


def _parse_nvidia_compute_apps(text: str) -> dict[str, list[dict]]:
    """Map GPU UUID -> compute apps. Lines: uuid, pid, used_memory_mib, name."""
    by_uuid: dict[str, list[dict]] = {}
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4:
            continue
        uuid = parts[0]
        pid = _parse_int(parts[1])
        if not uuid or pid is None:
            continue
        name = Path(parts[3]).name[:80] if parts[3] else "process"
        by_uuid.setdefault(uuid, []).append({
            "pid": pid,
            "name": name,
            "memoryUsed": _parse_int(parts[2]),
        })
    return by_uuid


def _collect_nvidia_compute_apps() -> dict[str, list[dict]]:
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return {}
    try:
        proc = subprocess.run(
            [
                nvidia_smi,
                "--query-compute-apps=gpu_uuid,pid,used_gpu_memory,process_name",
                "--format=csv,noheader,nounits",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            **windows_no_window_kwargs(),
        )
    except Exception:
        return {}
    if proc.returncode != 0:
        return {}
    return _parse_nvidia_compute_apps(proc.stdout.decode("utf-8", errors="replace"))


def _collect_nvidia_gpu_uuids() -> dict[int | None, str]:
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return {}
    try:
        proc = subprocess.run(
            [nvidia_smi, "--query-gpu=index,uuid", "--format=csv,noheader,nounits"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            **windows_no_window_kwargs(),
        )
    except Exception:
        return {}
    if proc.returncode != 0:
        return {}
    mapping: dict[int | None, str] = {}
    for line in proc.stdout.decode("utf-8", errors="replace").strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        mapping[_parse_int(parts[0])] = parts[1]
    return mapping


def _windows_powershell() -> str | None:
    return shutil.which("powershell") or shutil.which("pwsh")


def _windows_json_command(script: str):
    powershell = _windows_powershell()
    if not powershell:
        return None
    try:
        proc = subprocess.run(
            [
                powershell,
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; " + script,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=8,
            **windows_no_window_kwargs(),
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout.decode("utf-8-sig", errors="replace"))
    except (TypeError, ValueError):
        return None


def _parse_windows_gpu_payload(payload) -> list:
    if not isinstance(payload, dict):
        return []
    adapters = payload.get("adapters") or payload.get("Adapters") or []
    engines = payload.get("engines") or payload.get("Engines") or []
    if isinstance(adapters, dict):
        adapters = [adapters]
    if isinstance(engines, dict):
        engines = [engines]

    utilization_by_physical = {}
    all_utilization = []
    for engine in engines if isinstance(engines, list) else []:
        if not isinstance(engine, dict):
            continue
        instance = str(engine.get("instance") or engine.get("Instance") or "")
        raw_value = engine.get("value") if "value" in engine else engine.get("Value")
        try:
            value = max(0.0, min(100.0, float(raw_value)))
        except (TypeError, ValueError):
            continue
        all_utilization.append(value)
        match = re.search(r"(?:^|_)phys_(\d+)(?:_|$)", instance, re.IGNORECASE)
        if match:
            physical_index = int(match.group(1))
            utilization_by_physical[physical_index] = max(
                utilization_by_physical.get(physical_index, 0.0),
                value,
            )

    gpus = []
    for index, adapter in enumerate(adapters if isinstance(adapters, list) else []):
        if not isinstance(adapter, dict):
            continue
        name = str(adapter.get("name") or adapter.get("Name") or "").strip()
        if not name or "microsoft basic display" in name.lower():
            continue
        total_bytes = adapter.get("adapterRam") if "adapterRam" in adapter else adapter.get("AdapterRAM")
        try:
            memory_total = round(int(total_bytes) / (1024 * 1024)) if total_bytes is not None else None
        except (TypeError, ValueError, OverflowError):
            memory_total = None
        utilization = utilization_by_physical.get(index)
        if utilization is None and len(adapters) == 1 and all_utilization:
            utilization = max(all_utilization)
        gpus.append({
            "index": index,
            "name": name[:80],
            "utilization": round(utilization) if utilization is not None else None,
            "memoryUsed": None,
            "memoryTotal": memory_total,
            "temperature": None,
        })
    return gpus


def _collect_windows_gpu_stats() -> list:
    payload = _windows_json_command(
        "$adapters=@(Get-CimInstance Win32_VideoController | "
        "ForEach-Object { [PSCustomObject]@{ name=$_.Name; adapterRam=$_.AdapterRAM } }); "
        "$engines=@(); try { $engines=@(Get-CimInstance "
        "Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine -ErrorAction Stop | "
        "ForEach-Object { [PSCustomObject]@{ instance=$_.Name; value=$_.UtilizationPercentage } }) "
        "} catch { try { $engines=@((Get-Counter '\\GPU Engine(*)\\Utilization Percentage' "
        "-ErrorAction Stop).CounterSamples | ForEach-Object { "
        "[PSCustomObject]@{ instance=$_.InstanceName; value=$_.CookedValue } }) } catch {} }; "
        "[PSCustomObject]@{ adapters=$adapters; engines=$engines } | ConvertTo-Json -Depth 4 -Compress"
    )
    return _parse_windows_gpu_payload(payload)


def _gpu_name_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def collect_gpu_stats() -> list:
    """Snapshot GPU metrics using vendor tools plus native Windows counters."""
    gpus = _collect_nvidia_gpu_stats()
    if os.name != "nt":
        return gpus

    known_names = {_gpu_name_key(str(gpu.get("name") or "")) for gpu in gpus}
    for gpu in _collect_windows_gpu_stats():
        key = _gpu_name_key(str(gpu.get("name") or ""))
        if key and key not in known_names:
            gpus.append(gpu)
            known_names.add(key)
    return gpus


def _linux_cpu_totals() -> tuple[int, int] | None:
    try:
        with open("/proc/stat", "r", encoding="utf-8") as fh:
            first = fh.readline().strip().split()
    except Exception:
        return None
    if not first or first[0] != "cpu":
        return None
    values = []
    for part in first[1:]:
        parsed = _parse_int(part)
        if parsed is not None:
            values.append(parsed)
    if len(values) < 4:
        return None
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    total = sum(values)
    return total, idle


def _windows_cpu_utilization():
    payload = _windows_json_command(
        "$value=(Get-CimInstance Win32_Processor | "
        "Measure-Object -Property LoadPercentage -Average).Average; "
        "[PSCustomObject]@{ utilization=$value } | ConvertTo-Json -Compress"
    )
    if not isinstance(payload, dict):
        return None
    try:
        return round(max(0.0, min(100.0, float(payload.get("utilization")))))
    except (TypeError, ValueError):
        return None


def collect_cpu_stats() -> dict:
    """Snapshot host CPU utilization. Best effort and dependency-free."""
    cores = os.cpu_count() or 1
    utilization = None
    first = _linux_cpu_totals()
    if first is not None:
        time.sleep(0.08)
        second = _linux_cpu_totals()
        if second is not None:
            total_delta = second[0] - first[0]
            idle_delta = second[1] - first[1]
            if total_delta > 0:
                utilization = round(max(0.0, min(100.0, (1.0 - idle_delta / total_delta) * 100.0)))
    if utilization is None and os.name == "nt":
        utilization = _windows_cpu_utilization()
    load1 = None
    try:
        load1 = os.getloadavg()[0]
    except (AttributeError, OSError):
        load1 = None
    if utilization is None and load1 is not None:
        utilization = round(max(0.0, min(100.0, load1 * 100.0 / max(1, cores))))
    cpu = {"cores": cores}
    if utilization is not None:
        cpu["utilization"] = int(utilization)
    if load1 is not None:
        cpu["load1"] = round(float(load1), 2)
    cpu.update(collect_memory_stats())
    processes = collect_host_processes()
    if processes:
        cpu["processes"] = processes
    return cpu


def collect_host_processes(limit: int = 8) -> list[dict]:
    """Top host processes by CPU, then fill with memory hogs. Best effort."""
    rows = _posix_process_rows()
    if not rows:
        return []
    by_cpu = sorted(rows, key=lambda item: item.get("cpu") or 0, reverse=True)
    by_mem = sorted(rows, key=lambda item: item.get("memoryUsed") or 0, reverse=True)
    picked: list[dict] = []
    seen: set[int] = set()
    for item in by_cpu[:limit] + by_mem[:limit]:
        pid = int(item.get("pid") or 0)
        if pid <= 0 or pid in seen:
            continue
        seen.add(pid)
        picked.append(item)
        if len(picked) >= limit:
            break
    return picked


def _posix_process_rows() -> list[dict]:
    if os.name == "nt":
        return []
    try:
        proc = subprocess.run(
            ["ps", "-axo", "pid=,pcpu=,pmem=,rss=,comm="],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    return _parse_posix_ps(proc.stdout.decode("utf-8", errors="replace"))


def _parse_posix_ps(text: str) -> list[dict]:
    rows: list[dict] = []
    for line in text.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        pid = _parse_int(parts[0])
        if pid is None:
            continue
        try:
            cpu = max(0.0, min(100.0, float(parts[1])))
            mem = max(0.0, min(100.0, float(parts[2])))
            rss_kb = max(0, int(float(parts[3])))
        except (TypeError, ValueError):
            continue
        name = Path(parts[4].strip()).name[:80] or "process"
        rows.append({
            "pid": pid,
            "name": name,
            "cpu": round(cpu, 1),
            "mem": round(mem, 1),
            "memoryUsed": rss_kb // 1024,
        })
    return rows


def collect_memory_stats() -> dict:
    """Snapshot host RAM utilization. Best effort and dependency-free."""
    stats = _linux_memory_stats()
    if stats is None and sys.platform == "darwin":
        stats = _darwin_memory_stats()
    if stats is None and os.name == "nt":
        stats = _windows_memory_stats()
    return stats or {}


def _parse_linux_meminfo(text: str) -> dict | None:
    values: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.strip().split()
        parsed = _parse_int(parts[0]) if parts else None
        if parsed is not None:
            values[key.strip()] = parsed
    total = values.get("MemTotal")
    if not total or total <= 0:
        return None
    available = values.get("MemAvailable")
    if available is None:
        available = values.get("MemFree", 0) + values.get("Cached", 0) + values.get("Buffers", 0)
    used = max(0, total - max(0, available))
    return {
        "memoryUsed": used // 1024,
        "memoryTotal": total // 1024,
        "memoryUtilization": int(round(min(100.0, used * 100.0 / total))),
    }


def _linux_memory_stats() -> dict | None:
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            return _parse_linux_meminfo(fh.read())
    except Exception:
        return None


def _parse_darwin_vm_stat(text: str, total_bytes: int) -> dict | None:
    if total_bytes <= 0:
        return None
    page_size = 4096
    match = re.search(r"page size of (\d+) bytes", text, re.IGNORECASE)
    if match:
        page_size = max(1, int(match.group(1)))
    pages: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parsed = _parse_int(rest.replace(".", "").strip())
        if parsed is not None:
            pages[key.strip().lower()] = parsed
    free_pages = pages.get("pages free", 0) + pages.get("pages speculative", 0)
    available_pages = free_pages + pages.get("pages inactive", 0) + pages.get("pages purgeable", 0)
    available_bytes = max(0, available_pages * page_size)
    used = max(0, total_bytes - available_bytes)
    return {
        "memoryUsed": used // (1024 * 1024),
        "memoryTotal": total_bytes // (1024 * 1024),
        "memoryUtilization": int(round(min(100.0, used * 100.0 / total_bytes))),
    }


def _darwin_memory_stats() -> dict | None:
    try:
        total_raw = subprocess.check_output(["sysctl", "-n", "hw.memsize"], timeout=2)
        total_bytes = int(total_raw.decode("utf-8", errors="replace").strip())
        vm_raw = subprocess.check_output(["vm_stat"], timeout=2)
    except Exception:
        return None
    return _parse_darwin_vm_stat(vm_raw.decode("utf-8", errors="replace"), total_bytes)


def _windows_memory_stats() -> dict | None:
    payload = _windows_json_command(
        "$os=Get-CimInstance Win32_OperatingSystem; "
        "[PSCustomObject]@{ total=$os.TotalVisibleMemorySize; free=$os.FreePhysicalMemory } "
        "| ConvertTo-Json -Compress"
    )
    if not isinstance(payload, dict):
        return None
    total = _parse_int(payload.get("total"))
    free = _parse_int(payload.get("free"))
    if not total or total <= 0 or free is None:
        return None
    used = max(0, total - max(0, free))
    return {
        "memoryUsed": used // 1024,
        "memoryTotal": total // 1024,
        "memoryUtilization": int(round(min(100.0, used * 100.0 / total))),
    }


def launch_remote_command(
    command_args: Sequence[str],
    cwd_value: str,
    project: str,
    target_run_id: str,
) -> int:
    if not command_args:
        raise RuntimeError("saved command is empty")
    cwd = Path(cwd_value).expanduser()
    if not cwd.is_dir():
        raise RuntimeError("saved working directory no longer exists")

    command = [sys.executable, "-m", "haoleme"]
    if project:
        command.extend(["--project", project])
    command.extend(command_args)
    child_env = os.environ.copy()
    if target_run_id:
        child_env["HAOLEME_REMOTE_RUN_ID"] = target_run_id
    launch_kwargs: dict[str, object] = {
        "cwd": str(cwd),
        "env": child_env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "posix":
        launch_kwargs["start_new_session"] = True
    elif os.name == "nt":
        launch_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )
    process = subprocess.Popen(command, **launch_kwargs)
    return int(process.pid)


def launch_remote_rerun(run: RunRecord, target_run_id: str = "") -> int:
    return launch_remote_command(run.command, run.cwd, run.project, target_run_id)


def remote_terminal_shell_command(command_text: str) -> list[str]:
    """Run mobile terminal input through the machine's real command shell."""
    if os.name == "nt":
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", command_text]
    shell = os.environ.get("SHELL", "").strip()
    if not shell or not Path(shell).is_file():
        shell = "/bin/sh"
    return [shell, "-lc", command_text]


def request_system_shutdown() -> None:
    if os.name == "nt":
        candidates = [["shutdown", "/s", "/t", "0"]]
    elif sys.platform == "darwin":
        candidates = [["osascript", "-e", 'tell application "System Events" to shut down']]
    else:
        candidates = [["systemctl", "poweroff"], ["shutdown", "-h", "now"]]
    errors: list[str] = []
    for command in candidates:
        try:
            completed = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(str(exc))
            continue
        if completed.returncode == 0:
            return
        errors.append((completed.stderr or f"exit {completed.returncode}").strip())
    raise RuntimeError("; ".join(item for item in errors if item) or "system shutdown was rejected")


def _apply_device_socket_controls(actions: object, interrupts: object) -> None:
    config = CloudConfig.load()
    if config is None:
        return
    client = CloudClient(config, timeout=8.0)
    store = RunStore()
    for message in apply_remote_actions(store, client, actions):
        print(message, flush=True)
    interrupted = apply_interrupt_items(store, client, interrupts)
    if interrupted:
        print(f"Applied {interrupted} remote stop request(s).", flush=True)
    for message in apply_scheduled_shutdowns(store, client):
        print(message, flush=True)


def apply_remote_actions(
    store: RunStore,
    client: CloudClient,
    actions: object,
) -> list[str]:
    if not isinstance(actions, list):
        return []
    messages: list[str] = []
    for item in actions:
        if not isinstance(item, dict):
            continue
        action = str(item.get("action") or "").strip()
        if action not in {"rerun", "terminal", "shutdown_after_run", "autostart"}:
            continue
        action_id = str(item.get("id") or "").strip()
        source_run_id = str(item.get("runId") or "").strip()
        target_run_id = str(item.get("targetRunId") or "").strip()
        cancelling = bool(item.get("cancel"))
        if not action_id or (action not in {"terminal", "autostart"} and not source_run_id):
            continue

        if action == "shutdown_after_run" and cancelling:
            store.cancel_shutdown_actions(source_run_id)
            store.finish_remote_action(action_id, "cancelled", "shutdown cancelled from mobile app")
            try:
                client.complete_remote_action(action_id, "cancelled", "shutdown cancelled from mobile app")
            except Exception as exc:
                messages.append(f"Remote shutdown cancellation acknowledgement pending: {describe_cloud_error(exc)}")
            continue

        existing = store.get_remote_action(action_id)
        if existing is not None:
            status = str(existing.get("status") or "failed")
            detail = str(existing.get("detail") or "")
            launcher_pid = existing.get("launcher_pid")
            if status == "accepted":
                status = "failed"
                detail = "previous launcher stopped before confirming the rerun"
                store.finish_remote_action(action_id, status, detail)
                launcher_pid = None
            try:
                client.complete_remote_action(action_id, status, detail, launcher_pid)
            except Exception as exc:
                messages.append(f"Remote rerun acknowledgement pending: {describe_cloud_error(exc)}")
            continue

        if not store.reserve_remote_action(action_id, source_run_id, action, target_run_id):
            # The heartbeat and the instant-action watcher can receive the same
            # leased action at nearly the same time. Only the process that won
            # the durable reservation may launch it.
            continue
        launcher_pid = None
        if action == "autostart":
            payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            enabled = bool(payload.get("enabled", True))
            ok, detail = configure_autostart(enabled)
            status = "completed" if ok else "failed"
            messages.append(
                ("Autostart enabled." if enabled else "Autostart disabled.")
                if ok else f"Autostart failed: {detail}"
            )
        elif action == "shutdown_after_run":
            run = store.get_run(source_run_id)
            if run is None:
                status = "failed"
                detail = "run is not available in this device's local history"
            else:
                status = "scheduled"
                detail = "shutdown scheduled after run finishes"
                messages.append(f"Shutdown scheduled after {source_run_id[:8]} finishes.")
        elif action == "terminal":
            try:
                encrypted = item.get("payload") if isinstance(item.get("payload"), dict) else {}
                terminal = decrypt_action_payload(action_id, encrypted, client.config.encryption_key)
                command_text = str(terminal.get("command") or "").strip()
                if not command_text or len(command_text) > 16_384:
                    raise RuntimeError("remote terminal command is empty or too long")
                cwd = str(terminal.get("cwd") or Path.home())
                project = str(terminal.get("project") or "Remote terminal")[:80]
                launcher_pid = launch_remote_command(
                    remote_terminal_shell_command(command_text),
                    cwd,
                    project,
                    target_run_id,
                )
                status = "started"
                detail = "terminal run launcher started"
                messages.append(f"Remote terminal run started (pid {launcher_pid}).")
            except Exception as exc:
                status = "failed"
                detail = str(exc)[:500]
                messages.append(f"Remote terminal run failed: {detail}")
        else:
            run = store.get_run(source_run_id)
            if run is None:
                status = "failed"
                detail = "original run is not available in this device's local history"
            else:
                try:
                    launcher_pid = launch_remote_rerun(run, target_run_id)
                    status = "started"
                    detail = "rerun launcher started"
                    messages.append(f"Remote rerun started for {source_run_id[:8]} (pid {launcher_pid}).")
                except Exception as exc:
                    status = "failed"
                    detail = str(exc)[:500]
                    messages.append(f"Remote rerun failed for {source_run_id[:8]}: {detail}")
        store.finish_remote_action(action_id, status, detail, launcher_pid)
        try:
            client.complete_remote_action(action_id, status, detail, launcher_pid)
        except Exception as exc:
            messages.append(f"Remote rerun acknowledgement pending: {describe_cloud_error(exc)}")
    return messages


def apply_scheduled_shutdowns(store: RunStore, client: CloudClient) -> list[str]:
    messages: list[str] = []
    for action in store.list_remote_actions("shutdown_after_run", "scheduled"):
        source_run_id = str(action.get("source_run_id") or "")
        run = store.get_run(source_run_id)
        if run is None:
            status = "failed"
            detail = "run disappeared before scheduled shutdown"
        elif run.status not in {"succeeded", "failed", "cancelled"}:
            continue
        else:
            try:
                request_system_shutdown()
                status = "completed"
                detail = "system shutdown requested"
            except Exception as exc:
                status = "failed"
                detail = str(exc)[:500]
        store.finish_remote_action(str(action["id"]), status, detail)
        try:
            client.complete_remote_action(str(action["id"]), status, detail)
        except Exception as exc:
            messages.append(f"Remote shutdown acknowledgement pending: {describe_cloud_error(exc)}")
        if status == "failed":
            messages.append(f"Scheduled shutdown failed: {detail}")
    return messages


def uses_private_relay(config: CloudConfig) -> bool:
    return config.api_url.rstrip("/") != DEFAULT_CLOUD_URL.rstrip("/")


class RemoteActionWatcher:
    def __init__(self, skip_when: Callable[[], bool] | None = None) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_error = ""
        self.skip_when = skip_when

    def start(self) -> None:
        config = CloudConfig.load()
        if config is None:
            return
        self._thread = threading.Thread(target=self._loop, name="haoleme-actions", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _loop(self) -> None:
        failures = 0
        while not self._stop.is_set():
            if self.skip_when is not None and self.skip_when():
                self.last_error = ""
                self._stop.wait(1.0)
                continue
            config = CloudConfig.load()
            if config is None:
                self._stop.wait(5)
                continue
            client = CloudClient(config, timeout=REMOTE_ACTION_WAIT_SECONDS + 5)
            try:
                payload = client.wait_remote_actions(REMOTE_ACTION_WAIT_SECONDS)
                store = RunStore()
                for message in apply_remote_actions(store, client, payload.get("actions")):
                    print(message, flush=True)
                interrupted = apply_interrupt_items(store, client, payload.get("interrupts"))
                if interrupted:
                    print(f"Applied {interrupted} remote stop request(s).", flush=True)
                for message in apply_scheduled_shutdowns(store, client):
                    print(message, flush=True)
                failures = 0
                self.last_error = ""
            except Exception as exc:
                self.last_error = describe_cloud_error(exc)
                failures = min(failures + 1, 6)
                self._stop.wait(min(30.0, float(2 ** (failures - 1))))


def heartbeat_run_foreground() -> int:
    config = CloudConfig.load()
    if config is None:
        print("hao: cloud is not configured. Run hao login.", file=sys.stderr)
        return 1

    daemon_lock = acquire_process_file_lock(heartbeat_daemon_lock_path(), blocking=False)
    if daemon_lock is None:
        print("好了么 heartbeat is already running; duplicate daemon stopped.", flush=True)
        return 0

    pid_path = heartbeat_pid_path()
    pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
    previous_sighup = ignore_sighup()
    device_socket = DeviceSocket(
        config,
        store_factory=RunStore,
        metrics_fn=collect_heartbeat_metrics,
        autostart_fn=is_autostart_enabled,
        on_actions=_apply_device_socket_controls,
        on_heartbeat_ok=lambda: write_heartbeat_state(
            haolemeVersion=__version__,
            lastOkAt=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            lastError="",
            wsConnected=True,
        ),
        on_error=lambda error: write_heartbeat_state(lastError=error, wsConnected=False),
    )
    action_watcher = RemoteActionWatcher(skip_when=lambda: device_socket.connected)
    action_watcher.start()
    device_socket.start()
    write_heartbeat_state(haolemeVersion=__version__)
    delay = heartbeat_initial_delay(config)
    print(f"好了么 heartbeat started. First heartbeat in {delay}s, then every {HEARTBEAT_INTERVAL_SECONDS}s.", flush=True)
    next_heartbeat_at = 0.0
    next_maintenance_at = 0.0
    last_heartbeat_ok = True
    maintenance_failures = 0
    try:
        time.sleep(delay)
        while True:
            config = CloudConfig.load()
            if config is None:
                print("好了么 heartbeat paused: cloud config removed.", flush=True)
                time.sleep(HEARTBEAT_INTERVAL_SECONDS)
                continue
            loop_started = time.monotonic()
            heartbeat_due = loop_started >= next_heartbeat_at
            ws_up = device_socket.connected
            client = CloudClient(config, timeout=8.0)
            store = RunStore()
            if heartbeat_due and not ws_up:
                try:
                    # Presence must never wait behind a large pending-output
                    # backlog. Send it first, then spend a bounded amount of
                    # time on maintenance below.
                    gpus, cpu, metrics_error = collect_heartbeat_metrics()
                    heartbeat_payload = client.heartbeat(
                        gpus=gpus,
                        cpu=cpu,
                        autostart_enabled=is_autostart_enabled(),
                    )
                    for action_message in apply_remote_actions(store, client, heartbeat_payload.get("actions")):
                        print(action_message, flush=True)
                    for shutdown_message in apply_scheduled_shutdowns(store, client):
                        print(shutdown_message, flush=True)
                    now_text = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    write_heartbeat_state(
                        haolemeVersion=__version__,
                        lastOkAt=now_text,
                        lastError="",
                        lastMetricsError=metrics_error,
                        pendingRuns=store.count_unsynced_runs(),
                        wsConnected=False,
                    )
                    print(f"Heartbeat ok: {time.strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
                    if metrics_error:
                        print(f"Heartbeat metrics warning: {metrics_error}", flush=True)
                    last_heartbeat_ok = True
                except Exception as exc:
                    last_heartbeat_ok = False
                    error = describe_cloud_error(exc)
                    write_heartbeat_state(lastError=error)
                    print(f"Heartbeat failed: {error}", flush=True)
                next_heartbeat_at = time.monotonic() + HEARTBEAT_INTERVAL_SECONDS
                if not last_heartbeat_ok:
                    next_maintenance_at = next_heartbeat_at
            elif heartbeat_due:
                next_heartbeat_at = time.monotonic() + HEARTBEAT_INTERVAL_SECONDS
                last_heartbeat_ok = True

            active = bool(store.list_active_runs(limit=1))
            pending = store.count_unsynced_runs()
            maintenance_due = (
                last_heartbeat_ok
                and (active or pending > 0)
                and time.monotonic() >= next_maintenance_at
            )
            if maintenance_due:
                maintenance_deadline = min(
                    time.monotonic() + HEARTBEAT_MAINTENANCE_BUDGET_SECONDS,
                    next_heartbeat_at - 2.0,
                )
                try:
                    # The dedicated control watcher owns stop, rerun, shutdown,
                    # and terminal delivery. Fall back to the legacy active-run
                    # poll only while that watcher cannot reach its endpoint.
                    if active:
                        if action_watcher.last_error and not ws_up:
                            control_messages, interrupted = apply_cloud_controls(
                                store,
                                client,
                                deadline=maintenance_deadline,
                            )
                            for message in control_messages:
                                print(message, flush=True)
                            if interrupted:
                                print(f"Applied {interrupted} cloud interrupt(s).", flush=True)
                        recovered = reconcile_orphaned_running_runs(
                            store,
                            None if ws_up else client,
                            deadline=maintenance_deadline,
                        )
                        if recovered:
                            print(f"Recovered {recovered} orphaned run(s).", flush=True)
                    if not ws_up:
                        synced = sync_pending_runs(
                            store,
                            client,
                            limit=HEARTBEAT_SYNC_RUN_LIMIT,
                            deadline=maintenance_deadline,
                            max_chunks_per_run=HEARTBEAT_SYNC_MAX_CHUNKS_PER_RUN,
                            include_active=False,
                        )
                        if synced:
                            print(f"Synced {synced} pending run(s).", flush=True)
                            write_heartbeat_state(
                                lastSyncAt=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                lastSyncedRuns=synced,
                            )
                    maintenance_failures = 0
                    next_maintenance_at = time.monotonic() + HEARTBEAT_ACTIVE_POLL_SECONDS
                    write_heartbeat_state(lastMaintenanceError="")
                except Exception as exc:
                    maintenance_failures = min(maintenance_failures + 1, 10)
                    retry_delay = min(
                        HEARTBEAT_MAINTENANCE_RETRY_MAX_SECONDS,
                        HEARTBEAT_MAINTENANCE_RETRY_MIN_SECONDS * (2 ** (maintenance_failures - 1)),
                    )
                    next_maintenance_at = time.monotonic() + retry_delay
                    error = describe_cloud_error(exc)
                    write_heartbeat_state(lastMaintenanceError=error)
                    print(f"Heartbeat maintenance warning: {error}; retry in {retry_delay}s", flush=True)

            active = bool(store.list_active_runs(limit=1))
            pending = store.count_unsynced_runs()
            now = time.monotonic()
            wake_at = next_heartbeat_at
            if active:
                wake_at = min(wake_at, now + HEARTBEAT_ACTIVE_POLL_SECONDS)
            if pending > 0 and not ws_up:
                wake_at = min(wake_at, max(now + 0.2, next_maintenance_at))
            time.sleep(max(0.2, wake_at - now))
    except KeyboardInterrupt:
        print("好了么 heartbeat stopped.", flush=True)
        return 130
    finally:
        device_socket.stop()
        action_watcher.stop()
        if read_heartbeat_pid() == os.getpid():
            unlink_missing(pid_path)
        restore_sighup(previous_sighup)
        daemon_lock.close()


def reconcile_orphaned_running_runs(
    store: RunStore,
    client: CloudClient | None,
    process_running: Callable[[int], bool] = is_process_running,
    now_timestamp: float | None = None,
    deadline: float | None = None,
) -> int:
    now_value = time.time() if now_timestamp is None else now_timestamp
    recovered = 0
    note = "\n[好了么] Command process is no longer running. Marked as cancelled by heartbeat.\n"
    for run in store.list_active_runs(limit=100):
        if deadline is not None and time.monotonic() >= deadline:
            break
        if run_age_seconds(run.updated_at, now_value) < ORPHANED_RUN_GRACE_SECONDS:
            continue
        if run.pid is not None and process_running(run.pid):
            continue
        store.cancel_run(run.id, note)
        recovered += 1
        updated = store.get_run(run.id)
        if client is not None and updated is not None:
            client.upsert_run(updated, include_output=False)
    return recovered


def sync_pending_runs(
    store: RunStore,
    client: CloudClient,
    limit: int = 100,
    deadline: float | None = None,
    max_chunks_per_run: int = BACKGROUND_SYNC_MAX_CHUNKS_PER_RUN,
    include_active: bool = True,
) -> int:
    synced = 0
    for run in store.list_unsynced_runs(limit=limit):
        if deadline is not None and time.monotonic() >= deadline:
            break
        if not include_active and run.status in {"created", "running"}:
            continue
        client.upsert_run(run, include_output=False)
        cursor = run.cloud_output_cursor
        for _ in range(max(1, max_chunks_per_run)):
            if deadline is not None and time.monotonic() >= deadline:
                break
            output_delta, output_start, output_end = next_output_chunk(run, cursor)
            if not output_delta:
                break
            response = client.append_run_update(
                run,
                {"output_tail": output_delta, "stdout_tail": "", "stderr_tail": ""},
                output_start,
                output_end,
            )
            remote_cursor = int(response.get("outputLength", output_end) or output_end)
            cursor = min(remote_cursor, run.output_length)
            store.mark_cloud_output_cursor(run.id, cursor)
        if cursor >= run.output_length:
            store.mark_cloud_synced(run.id)
            synced += 1
        else:
            store.mark_cloud_pending(run.id)
    return synced


def mark_stale_active_runs_pending(
    store: RunStore,
    *,
    max_age_seconds: int = ACTIVE_RUN_RESYNC_SECONDS,
    now_timestamp: float | None = None,
) -> int:
    marked = 0
    for run in store.list_active_runs(limit=100):
        if not run.cloud_synced_at:
            continue
        if run_age_seconds(run.cloud_synced_at, now_timestamp) < max_age_seconds:
            continue
        store.mark_cloud_pending(run.id)
        marked += 1
    return marked


def run_age_seconds(updated_at: str, now_timestamp: float | None = None) -> float:
    try:
        updated_timestamp = datetime_from_iso(updated_at).timestamp()
    except ValueError:
        return ORPHANED_RUN_GRACE_SECONDS
    return (time.time() if now_timestamp is None else now_timestamp) - updated_timestamp


def datetime_from_iso(value: str):
    from datetime import datetime

    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def build_pair_url(api_url: str, code: str) -> str:
    query = urllib.parse.urlencode({
        "server": api_url.rstrip("/"),
        "code": code,
        "mode": "relay",
        "v": "1",
    })
    return f"haoleme://pair?{query}"


def normalize_relay_login_url(raw: str) -> str:
    value = str(raw or "").strip().rstrip("/")
    if not value:
        raise ValueError("relay URL is empty")

    if "://" not in value:
        candidate = urllib.parse.urlsplit("//" + value)
        if not candidate.hostname:
            raise ValueError("invalid relay address")
        if not is_local_relay_host(candidate.hostname) and "." not in candidate.hostname:
            raise ValueError(
                "enter a full HTTPS hostname or a private LAN IP:port; 'LAN' is not an address"
            )
        scheme = "http" if is_local_relay_host(candidate.hostname) else "https"
        value = f"{scheme}://{value}"

    try:
        parsed = urllib.parse.urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"invalid relay address: {exc}") from exc

    if not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("invalid relay address")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError("relay address must not include a path, query, or fragment")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("relay port must be between 1 and 65535")

    scheme = parsed.scheme.lower()
    if scheme == "https":
        return value
    if scheme == "http" and is_local_relay_host(parsed.hostname):
        return value
    raise ValueError(
        "relay must use HTTPS; plain HTTP is allowed only for localhost or a private LAN IP"
    )


def login_server_label(api_url: str) -> str:
    if str(api_url or "").rstrip("/") == DEFAULT_CLOUD_URL.rstrip("/"):
        return "Haoleme Cloud"
    return "Private Relay"


def stdin_is_interactive() -> bool:
    return sys.stdin is not None and sys.stdin.isatty()


def prompt_login_relay_url() -> str:
    print("Choose where Haoleme should connect:")
    print("  1. Haoleme Cloud (recommended, no setup)")
    print("  2. Private Relay (self-hosted)")
    while True:
        try:
            choice = input("Select [1]: ").strip().lower()
        except EOFError:
            return DEFAULT_CLOUD_URL
        if choice in {"", "1", "cloud", "official"}:
            return DEFAULT_CLOUD_URL
        if choice not in {"2", "private", "relay", "self-hosted", "selfhosted"}:
            print("Please enter 1 or 2.")
            continue
        print("How should Private Relay connect?")
        print("  1. Start a LAN Relay on this computer (recommended)")
        print("  2. Connect to an existing Relay")
        while True:
            try:
                relay_choice = input("Select [1]: ").strip().lower()
            except EOFError:
                return DEFAULT_CLOUD_URL
            if relay_choice in {"", "1", "local", "start"}:
                try:
                    return start_local_relay_for_login()
                except RuntimeError as exc:
                    print(f"Could not start local Relay: {exc}")
                    print("Choose 2 to connect to an existing Relay, or try again.")
                    continue
            if relay_choice not in {"2", "existing", "remote"}:
                print("Please enter 1 or 2.")
                continue
            try:
                value = input("Private Relay address (HTTPS or LAN IP:port): ").strip()
            except EOFError:
                return DEFAULT_CLOUD_URL
            try:
                return normalize_relay_login_url(value)
            except ValueError as exc:
                print(f"Invalid Relay address: {exc}")


def start_local_relay_for_login(port: int = 8000) -> str:
    from .relay import ensure_background_lan_relay

    url, started, pid, log_path = ensure_background_lan_relay(port)
    if started:
        print(f"Local Relay started in the background (pid {pid}).")
    else:
        print("Using the local Relay already running on this computer.")
    print(f"Relay address: {url}")
    print(f"Relay log: {log_path}")
    return url


def is_local_relay_host(host: str) -> bool:
    normalized = str(host or "").strip().strip("[]").lower()
    if normalized == "localhost":
        return True
    try:
        address = ipaddress.ip_address(normalized.split("%", 1)[0])
    except ValueError:
        return False
    if address.is_loopback or address.is_link_local:
        return True
    if isinstance(address, ipaddress.IPv4Address):
        return any(address in network for network in (
            ipaddress.ip_network("10.0.0.0/8"),
            ipaddress.ip_network("172.16.0.0/12"),
            ipaddress.ip_network("192.168.0.0/16"),
        ))
    return address in ipaddress.ip_network("fc00::/7")


def is_loopback_relay_host(host: str) -> bool:
    normalized = str(host or "").strip().strip("[]").lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def print_qr(text: str) -> None:
    try:
        import qrcode
    except Exception:
        print("(QR unavailable. Use the 6-digit pair code in the Android app.)")
        return
    qr = qrcode.QRCode(border=2)
    qr.add_data(text)
    qr.make(fit=True)
    for line in qr_matrix_to_terminal_lines(qr.get_matrix()):
        print(line)


def qr_matrix_to_terminal_lines(matrix: Sequence[Sequence[bool]]) -> list[str]:
    # Each module is a background-coloured cell. Background colours fill the whole
    # character box, including the inter-line spacing terminals add, so modules tile
    # seamlessly with no scan-breaking gaps (unlike half-block glyphs such as ▀,
    # which only paint the foreground). Terminal cells are about half as wide as
    # they are tall, so two columns per module keeps the rendered code square —
    # essential for reliable scanning.
    dark = "\033[40m  \033[0m"   # black block: QR "dark" module
    light = "\033[47m  \033[0m"  # white block: QR "light" module / quiet zone
    return ["".join(dark if cell else light for cell in row) for row in matrix]


def cloud_logout_command(_argv: Sequence[str]) -> int:
    config_path = default_config_path()
    if not config_path.exists():
        print("好了么 cloud is not configured.")
        return 0
    try:
        import json

        data = json.loads(config_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "cloud" in data:
            data.pop("cloud", None)
            config_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        unlink_missing(config_path)
    stop_heartbeat_daemon()
    print("好了么 cloud login removed.")
    return 0


def cloud_status_command(_argv: Sequence[str]) -> int:
    config = CloudConfig.load()
    if config is None:
        print("Cloud: not configured")
        print("Run: hao login")
        return 1
    print("Cloud: configured")
    print("Server:  hidden")
    print(f"Account: {config.account}")
    try:
        CloudClient(config).health()
        print("Health:  ok")
        return 0
    except Exception as exc:
        print(f"Health:  failed ({describe_cloud_error(exc)})")
        return 1


def version_tuple(value: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in re.split(r"[.+-]", str(value or "").strip()):
        if piece.isdigit():
            parts.append(int(piece))
        elif parts:
            break
    return tuple(parts) if parts else (0,)


def compare_versions(left: str, right: str) -> int:
    left_parts = version_tuple(left)
    right_parts = version_tuple(right)
    width = max(len(left_parts), len(right_parts))
    for index in range(width):
        left_value = left_parts[index] if index < len(left_parts) else 0
        right_value = right_parts[index] if index < len(right_parts) else 0
        if left_value < right_value:
            return -1
        if left_value > right_value:
            return 1
    return 0


def update_json_urls() -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        candidate = (raw or "").strip()
        if not candidate or candidate in seen:
            return
        seen.add(candidate)
        urls.append(candidate)

    config = CloudConfig.load()
    if config is not None:
        add(config.api_url.rstrip("/") + "/downloads/update.json")
    add(DEFAULT_CLOUD_URL.rstrip("/") + "/downloads/update.json")
    add(os.environ.get("HAOLEME_UPDATE_URL", ""))
    add(GITHUB_UPDATE_JSON_URL)
    return urls


def fetch_update_manifest(timeout: float = 8.0) -> tuple[dict[str, object], str]:
    errors: list[str] = []
    for url in update_json_urls():
        try:
            request = urllib.request.Request(
                url,
                headers={"Accept": "application/json", "User-Agent": f"haoleme/{__version__}"},
                method="GET",
            )
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError("update manifest must be a JSON object")
            return parsed, url
        except Exception as exc:
            errors.append(f"{url}: {describe_cloud_error(exc)}")
    detail = errors[0] if errors else "no update URL configured"
    raise RuntimeError(detail)


def update_check_cache_path() -> Path:
    return default_config_path().parent / "update-check.json"


def read_update_check_cache(path: Path | None = None) -> dict[str, object]:
    cache_path = path or update_check_cache_path()
    try:
        loaded = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def write_update_check_cache(data: dict[str, object], path: Path | None = None) -> None:
    cache_path = path or update_check_cache_path()
    temporary = cache_path.with_name(
        f"{cache_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(cache_path)
    except OSError:
        unlink_missing(temporary)


def automatic_update_checks_enabled() -> bool:
    value = os.environ.get("HAOLEME_NO_UPDATE_CHECK", "").strip().lower()
    return value not in {"1", "true", "yes", "on"}


def cached_timestamp(value: object) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def check_cli_update(
    *,
    force: bool = False,
    allow_network: bool = True,
    check_pypi: bool = False,
    now: float | None = None,
) -> dict[str, object]:
    checked_at = time.time() if now is None else now
    cached = read_update_check_cache()
    last_checked = cached_timestamp(cached.get("checkedAt"))
    if not force and checked_at - last_checked < UPDATE_CHECK_INTERVAL_SECONDS:
        return cached
    if not allow_network:
        return cached
    try:
        manifest, source = fetch_update_manifest(timeout=3.0)
        release = latest_python_release(manifest, check_pypi=check_pypi)
        latest = str(release.get("version") or "").strip()
        if not latest:
            return cached
        updated = dict(cached)
        updated.update({
            "checkedAt": checked_at,
            "currentVersion": __version__,
            "latestVersion": latest,
            "source": source,
        })
        write_update_check_cache(updated)
        return updated
    except Exception:
        return cached


def start_background_update_check() -> dict[str, object]:
    state: dict[str, object] = {"status": read_update_check_cache()}
    if not automatic_update_checks_enabled():
        return state
    cached = state["status"] if isinstance(state.get("status"), dict) else {}
    checked_at = cached_timestamp(cached.get("checkedAt"))
    if time.time() - checked_at < UPDATE_CHECK_INTERVAL_SECONDS:
        return state

    def worker() -> None:
        state["status"] = check_cli_update()

    thread = threading.Thread(target=worker, name="haoleme-update-check", daemon=True)
    state["thread"] = thread
    thread.start()
    return state


def print_update_notice_after_command(state: dict[str, object]) -> bool:
    if not automatic_update_checks_enabled():
        return False
    thread = state.get("thread")
    if isinstance(thread, threading.Thread) and thread.is_alive():
        # The check starts before the command. Long tasks pay no delay, while a
        # very short task waits briefly so its first update notice is not lost
        # when the daemon thread exits with the CLI process.
        thread.join(timeout=UPDATE_CHECK_FINISH_WAIT_SECONDS)
    status = state.get("status") if isinstance(state.get("status"), dict) else read_update_check_cache()
    latest = str(status.get("latestVersion") or "").strip()
    if not latest or compare_versions(__version__, latest) >= 0:
        return False
    now = time.time()
    notified_version = str(status.get("notifiedVersion") or "")
    notified_at = cached_timestamp(status.get("notifiedAt"))
    if notified_version == latest and now - notified_at < UPDATE_NOTICE_INTERVAL_SECONDS:
        return False
    updated = dict(status)
    updated["notifiedVersion"] = latest
    updated["notifiedAt"] = now
    write_update_check_cache(updated)
    print()
    print(f"New haoleme version available: {__version__} -> {latest}")
    print("Run: hao update")
    return True


def latest_python_release(manifest: dict[str, object], *, check_pypi: bool = True) -> dict[str, str]:
    python = manifest.get("python")
    version = ""
    package_url = ""
    wheel_url = ""
    if isinstance(python, dict):
        version = str(python.get("version") or "").strip()
        package_url = str(python.get("packageUrl") or "").strip()
        wheel_url = str(python.get("wheelUrl") or "").strip()

    # Fallback / override with actual latest from PyPI to keep "hao --version" accurate
    # even if the project's update.json on server is slightly behind.
    pypi_version = _fetch_pypi_latest_version() if check_pypi else ""
    if pypi_version and (not version or compare_versions(pypi_version, version) > 0):
        version = pypi_version
        wheel_url = ""
        package_url = "haoleme"

    return {
        "version": version,
        "packageUrl": package_url or "https://pypi.org/project/haoleme/",
        "wheelUrl": wheel_url,
    }


def _fetch_pypi_latest_version() -> str:
    try:
        req = urllib.request.Request(
            "https://pypi.org/pypi/haoleme/json",
            headers={"Accept": "application/json", "User-Agent": f"haoleme/{__version__}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        info = data.get("info") or {}
        return str(info.get("version") or "").strip()
    except Exception:
        return ""


def python_wheel_candidates(release: dict[str, str], manifest_source: str) -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        candidate = (raw or "").strip()
        if not candidate or candidate in seen:
            return
        seen.add(candidate)
        candidates.append(candidate)

    version = release.get("version", "")
    if release.get("packageUrl", "") == "haoleme":
        add("haoleme")
    add(release.get("wheelUrl", ""))
    if version:
        wheel_name = f"haoleme-{version}-py3-none-any.whl"
        parsed = urllib.parse.urlparse(manifest_source)
        if parsed.scheme and parsed.netloc:
            base = f"{parsed.scheme}://{parsed.netloc}"
            add(f"{base}/downloads/{wheel_name}")
        config = CloudConfig.load()
        if config is not None:
            add(config.api_url.rstrip("/") + f"/downloads/{wheel_name}")
        add(DEFAULT_CLOUD_URL.rstrip("/") + f"/downloads/{wheel_name}")
    add(release.get("packageUrl", ""))
    add("haoleme")
    return candidates


def version_command(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="hao --version")
    parser.add_argument("--check", action="store_true", help="Exit 1 when a newer release is available.")
    ns = parser.parse_args(argv)

    print(f"haoleme {__version__}")
    print(f"Python  {sys.version.split()[0]}")
    print(f"hao     {shutil.which('hao') or sys.argv[0]}")

    status = check_cli_update(force=True, check_pypi=True)
    latest = str(status.get("latestVersion") or "").strip()
    source = str(status.get("source") or "").strip()
    if not latest:
        print("Update check: unavailable")
        return 1 if ns.check else 0

    print(f"Latest  {latest}" + (f" ({source})" if source else ""))
    if compare_versions(__version__, latest) < 0:
        print("Status  update available (run: hao update)")
        return 1 if ns.check else 0
    print("Status  up to date")
    return 0


def update_command(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="hao update")
    parser.add_argument("--check", action="store_true", help="Only report whether an update is available.")
    parser.add_argument("--yes", "-y", action="store_true", help="Install without confirmation.")
    ns = parser.parse_args(argv)

    try:
        manifest, source = fetch_update_manifest()
    except Exception as exc:
        print(f"hao update failed: {exc}", file=sys.stderr)
        return 1

    release = latest_python_release(manifest)
    latest = release.get("version", "")
    if not latest:
        print("hao update failed: manifest has no python.version", file=sys.stderr)
        return 1

    if compare_versions(__version__, latest) >= 0:
        print(f"hao is already up to date ({__version__}).")
        return 0

    print(f"Current: {__version__}")
    print(f"Latest:  {latest}")
    print(f"Source:  {source}")
    if ns.check:
        print("Update available. Run: hao update")
        return 0

    if not ns.yes:
        answer = input(f"Install haoleme {latest}? [Y/n] ").strip().lower()
        if answer in {"n", "no"}:
            print("hao update cancelled.")
            return 1

    candidates = python_wheel_candidates(release, source)
    last_error = ""
    for target in candidates:
        print(f"Trying: {target}")
        try:
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "-U", target],
                check=True,
            )
            break
        except subprocess.CalledProcessError as exc:
            last_error = f"pip exited {exc.returncode}"
    else:
        print(f"hao update failed: {last_error or 'no install target worked'}", file=sys.stderr)
        return 1

    try:
        installed = subprocess.check_output(
            [sys.executable, "-c", "import haoleme; print(haoleme.__version__)"],
            text=True,
        ).strip()
    except Exception:
        installed = latest
    print(f"Installed haoleme {installed}.")
    started, message = restart_heartbeat_daemon()
    print(f"Heartbeat: {message}" if started else f"Heartbeat not restarted: {message}")
    if compare_versions(installed, latest) < 0:
        print("hao update warning: installed version still looks older than latest.", file=sys.stderr)
        return 1
    return 0


def sync_command(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="hao sync")
    parser.add_argument("--limit", type=int, default=500, help="Maximum pending runs to upload.")
    ns = parser.parse_args(argv)

    config = CloudConfig.load()
    if config is None:
        print("hao sync: cloud is not configured. Run: hao login", file=sys.stderr)
        return 1

    store = RunStore()
    pending = store.count_unsynced_runs()
    if pending == 0:
        print("No pending runs to sync.")
        return 0

    client = CloudClient(config, timeout=10.0)
    try:
        client.health()
        synced = sync_pending_runs(store, client, limit=max(ns.limit, 1))
    except Exception as exc:
        remaining = store.count_unsynced_runs()
        uploaded = max(pending - remaining, 0)
        if uploaded:
            print(f"Synced {uploaded} run(s); {remaining} still pending.")
        print(f"hao sync failed: {describe_cloud_error(exc)}", file=sys.stderr)
        return 1

    remaining = store.count_unsynced_runs()
    print(f"Synced {synced} run(s).")
    if remaining:
        print(f"{remaining} run(s) still pending. Run `hao sync --limit {max(ns.limit, 1)}` again to continue.")
    return 0


def doctor_command(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="hao doctor")
    parser.add_argument("--no-network", action="store_true", help="Skip cloud health and pending sync checks.")
    ns = parser.parse_args(argv)

    failures = 0
    warnings = 0

    def report(label: str, status: str, detail: str = "") -> None:
        nonlocal failures, warnings
        if status == "FAIL":
            failures += 1
        elif status == "WARN":
            warnings += 1
        suffix = f" - {detail}" if detail else ""
        print(f"{status:4} {label}{suffix}")

    print("好了么 doctor")
    print(f"Version: {__version__}")
    print(f"Python:  {sys.version.split()[0]}")
    print(f"Config:  {default_config_path()}")
    print(f"DB:      {default_db_path()}")
    print()

    config_path = default_config_path()
    if config_path.exists():
        report("config file", "OK")
        mode = config_path.stat().st_mode & 0o777
        if os.name == "posix" and mode & 0o077:
            report("config permissions", "WARN", f"{oct(mode)}; run: chmod 600 {config_path}")
        else:
            report("config permissions", "OK")
    else:
        report("config file", "WARN", "not found; run: hao login")

    config = CloudConfig.load()
    if config is None:
        report("cloud login", "FAIL", "not configured; run: hao login")
    else:
        device = config.device_name or config.device_id or "unknown"
        report("cloud login", "OK", f"account={config.account or 'default'} device={device}")
        report("encryption", "OK" if config.encryption_key else "WARN", "enabled" if config.encryption_key else "not enabled; re-pair from the app to enable E2EE")

    pid = read_heartbeat_pid()
    if pid and is_heartbeat_process_running(pid):
        report("heartbeat", "OK", f"pid {pid}")
    else:
        report("heartbeat", "WARN", "stopped; run: hao heartbeat start")
    heartbeat_state = read_heartbeat_state()
    if heartbeat_state.get("lastOkAt"):
        detail = str(heartbeat_state.get("lastOkAt"))
        pending_state = heartbeat_state.get("pendingRuns")
        if pending_state is not None:
            detail += f"; pending={pending_state}"
        report("heartbeat last ok", "OK", detail)
    elif heartbeat_state.get("lastError"):
        report("heartbeat last ok", "WARN", f"never; last error={heartbeat_state.get('lastError')}")
    metrics_error = str(heartbeat_state.get("lastMetricsError") or "").strip()
    if metrics_error:
        report("heartbeat metrics", "WARN", metrics_error)
    elif heartbeat_state.get("lastOkAt"):
        report("heartbeat metrics", "OK")

    store = RunStore()
    pending = store.count_unsynced_runs()
    if pending:
        report("pending cloud sync", "WARN", f"{pending} run(s) waiting")
    else:
        report("pending cloud sync", "OK")

    all_local = store.list_runs(limit=1000)
    active_local = [r for r in all_local if r.status in ("created", "running")]
    report("local runs", "OK", f"{len(all_local)} total, {len(active_local)} active")

    configured_project = configured_default_project()
    git_project = auto_git_project()
    if configured_project:
        report("project", "OK", f"{configured_project} (configured)")
    elif git_project:
        report("project", "OK", f"{git_project} (git auto)")
    else:
        report("project", "WARN", "none; run inside a git repo or use: hao project use NAME")

    update_status = check_cli_update(
        force=not ns.no_network,
        allow_network=not ns.no_network,
        check_pypi=not ns.no_network,
    )
    latest_version = str(update_status.get("latestVersion") or "").strip()
    if latest_version and compare_versions(__version__, latest_version) < 0:
        report("cli update", "WARN", f"{__version__} -> {latest_version}; run: hao update")
    elif latest_version:
        report("cli update", "OK", f"{__version__} is latest")
    elif ns.no_network:
        report("cli update", "WARN", "not checked (--no-network)")
    else:
        report("cli update", "WARN", "check unavailable")

    if ns.no_network:
        report("cloud health", "WARN", "skipped")
    elif config is not None:
        try:
            client = CloudClient(config, timeout=8.0)
            health = client.health()
            report("cloud health", "OK", config.api_url)
            storage = health.get("storage") if isinstance(health, dict) else None
            disk = health.get("disk") if isinstance(health, dict) else None
            if isinstance(storage, dict):
                report("cloud database", "OK" if storage.get("ok") else "FAIL", str(storage.get("error") or "sqlite ok"))
            if isinstance(disk, dict):
                free = int(disk.get("freeBytes") or 0)
                detail = f"{free // (1024 * 1024)} MB free" if free else str(disk.get("error") or "")
                report("cloud disk", "OK" if disk.get("ok") else "WARN", detail)
        except Exception as exc:
            report("cloud health", "FAIL", describe_cloud_error(exc))

    print()
    if failures:
        print(f"Doctor found {failures} failure(s) and {warnings} warning(s).")
        return 1
    if warnings:
        print(f"Doctor found {warnings} warning(s).")
        return 0
    print("Everything looks good.")
    return 0


def run_command(command: Sequence[str], project_override: str | None = None) -> int:
    if not command:
        print("hao: missing command to run", file=sys.stderr)
        return 2

    shell_command = len(command) == 1 and command_needs_shell(command[0])
    env_overrides: dict[str, str] = {}
    runnable_command = list(command)
    if not shell_command:
        env_overrides, runnable_command = split_leading_env_assignments(command)
        if env_overrides and not runnable_command:
            print("hao: missing command after environment assignment", file=sys.stderr)
            return 2

    update_check_state = start_background_update_check()
    heartbeat_started, _heartbeat_message = start_heartbeat_daemon()
    store = RunStore()
    requested_run_id = os.environ.pop("HAOLEME_REMOTE_RUN_ID", "").strip()
    try:
        run_id = str(uuid.UUID(requested_run_id)) if requested_run_id else str(uuid.uuid4())
    except ValueError:
        run_id = str(uuid.uuid4())
    if store.get_run(run_id) is not None:
        run_id = str(uuid.uuid4())
    project = default_project() if project_override is None else normalize_project_name(project_override)
    store.create_run(run_id=run_id, command=list(command), cwd=os.getcwd(), project=project)
    syncer = CloudSyncer(store, run_id, configured_cloud_client())
    syncer.request_sync()

    if syncer.client is None:
        print("hao: cloud not configured; mobile interrupt will not work. Run: hao login", file=sys.stderr)

    print(f"好了么 run: {run_id}", flush=True)
    print(f"Command: {shlex_join(command)}", flush=True)
    if project:
        print(f"Project: {project}", flush=True)

    if shell_command:
        executable_command = (
            [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", command[0]]
            if os.name == "nt"
            else ["/bin/sh", "-c", command[0]]
        )
    else:
        executable_command = resolve_local_executable(runnable_command)
    if executable_command != list(runnable_command):
        print(f"Resolved: {shlex_join(display_command_with_env(executable_command, env_overrides))}", flush=True)

    env = child_environment(env_overrides)

    interrupt_event = threading.Event()
    # The heartbeat daemon polls interrupts once per device. Keep the per-run
    # watcher only as a fallback when that daemon could not be started.
    watcher = InterruptWatcher(None if heartbeat_started else syncer.client, run_id, interrupt_event.set)
    watcher.start()
    try:
        try:
            if should_use_pty():
                exit_code, interrupted = run_command_with_pty(executable_command, store, run_id, syncer, interrupt_event, env)
            else:
                exit_code, interrupted = run_command_with_pipes(executable_command, store, run_id, syncer, interrupt_event, env)
        except FileNotFoundError:
            missing_command = runnable_command[0] if runnable_command else command[0]
            store.append_output(run_id, "stderr_tail", f"command not found: {missing_command}\n")
            store.finish_run(run_id, 127)
            syncer.close()
            print(f"hao: command not found: {missing_command}", file=sys.stderr)
            print_update_notice_after_command(update_check_state)
            return 127
    finally:
        watcher.stop()

    if interrupted or watcher.triggered():
        store.interrupt_run(run_id, INTERRUPT_NOTE)
        syncer.request_sync()
        syncer.close()
        print(f"好了么 interrupted: {run_id}")
        if watcher.last_error:
            print(f"好了么 interrupt poll warning: {watcher.last_error}", file=sys.stderr)
        if syncer.last_error:
            print(f"好了么 cloud sync warning: {syncer.last_error}", file=sys.stderr)
        print_update_notice_after_command(update_check_state)
        return 130

    store.finish_run(run_id, exit_code)
    syncer.close()
    print(f"好了么 finished: {run_id} exit={exit_code}")
    if syncer.last_error:
        print(f"好了么 cloud sync warning: {syncer.last_error}", file=sys.stderr)
    print_update_notice_after_command(update_check_state)
    return exit_code


# Characters that imply the user wants shell interpretation (pipes, redirects,
# logical operators, globs, variable/command substitution, whitespace between
# words). A bare program path never contains these, so a single command token
# that does is treated as a shell command line and run via the shell.
_SHELL_METACHARACTERS = frozenset("|&;<>()$`\\\"'*?[]{}~# \t\n")
_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")


def command_needs_shell(token: str) -> bool:
    return any(ch in _SHELL_METACHARACTERS for ch in token)


def is_env_assignment(token: str) -> bool:
    return bool(_ENV_ASSIGNMENT_RE.match(token))


def split_leading_env_assignments(command: Sequence[str]) -> tuple[dict[str, str], list[str]]:
    env: dict[str, str] = {}
    index = 0
    for token in command:
        if not is_env_assignment(token):
            break
        key, value = token.split("=", 1)
        env[key] = value
        index += 1
    return env, list(command[index:])


def child_environment(overrides: dict[str, str]) -> dict[str, str] | None:
    if not overrides:
        return None
    env = os.environ.copy()
    env.update(overrides)
    return env


def display_command_with_env(command: Sequence[str], env: dict[str, str]) -> list[str]:
    if not env:
        return list(command)
    return [f"{key}={value}" for key, value in env.items()] + list(command)


def resolve_local_executable(command: Sequence[str]) -> list[str]:
    resolved = list(command)
    if not resolved:
        return resolved
    program = resolved[0]
    if os.sep in program or (os.altsep and os.altsep in program):
        return resolved
    if shutil.which(program):
        return resolved
    candidate = Path.cwd() / program
    if candidate.is_file() and os.access(candidate, os.X_OK):
        resolved[0] = str(candidate)
    return resolved


def should_use_pty() -> bool:
    return os.name == "posix" and hasattr(os, "openpty")


def subprocess_session_kwargs() -> dict[str, object]:
    if os.name == "posix":
        return {"start_new_session": True}
    return {}


def send_signal_to_pid(pid: int, signum: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        terminate_windows_process(pid)
        return
    if os.name == "posix":
        try:
            os.killpg(os.getpgid(pid), signum)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        os.kill(pid, signum)
    except (ProcessLookupError, PermissionError, OSError):
        return


def send_signal_to_process_tree(proc: subprocess.Popen, signum: int) -> None:
    if proc.poll() is not None:
        return
    send_signal_to_pid(proc.pid, signum)


def kill_process_tree(pid: int) -> None:
    if pid <= 0 or not is_process_running(pid):
        return
    send_signal_to_pid(pid, signal.SIGTERM)
    for _ in range(15):
        if not is_process_running(pid):
            return
        time.sleep(0.2)
    send_signal_to_pid(pid, signal.SIGKILL)


def apply_cloud_interrupts(store: RunStore, client: CloudClient, deadline: float | None = None) -> int:
    return apply_interrupt_items(store, client, client.list_pending_interrupts(), deadline=deadline)


def apply_cloud_controls(
    store: RunStore,
    client: CloudClient,
    deadline: float | None = None,
) -> tuple[list[str], int]:
    """Apply stop, rerun, and shutdown controls from one device poll."""
    try:
        payload = client.list_pending_controls()
    except Exception as exc:
        error = describe_cloud_error(exc)
        if not error.startswith(("HTTP 403:", "HTTP 404:")):
            raise
        # During a rolling upgrade, an older Relay does not know the unified
        # endpoint. Preserve the established Stop path until it is upgraded.
        return [], apply_cloud_interrupts(store, client, deadline=deadline)
    messages = apply_remote_actions(store, client, payload.get("actions"))
    interrupted = apply_interrupt_items(store, client, payload.get("interrupts"), deadline=deadline)
    messages.extend(apply_scheduled_shutdowns(store, client))
    return messages, interrupted


def apply_interrupt_items(
    store: RunStore,
    client: CloudClient,
    items: object,
    deadline: float | None = None,
) -> int:
    if not isinstance(items, list):
        return 0
    applied = 0
    pending_ids = {
        str(item.get("id") or "")
        for item in items
        if isinstance(item, dict) and item.get("id")
    }
    if not pending_ids:
        return 0
    for run in store.list_active_runs(limit=100):
        if deadline is not None and time.monotonic() >= deadline:
            break
        if run.id not in pending_ids:
            continue
        if run.pid is not None:
            kill_process_tree(run.pid)
        store.interrupt_run(run.id, INTERRUPT_NOTE)
        updated = store.get_run(run.id)
        if updated is not None:
            client.upsert_run(updated, include_output=False)
        applied += 1
    return applied


def terminate_process_on_interrupt(proc: subprocess.Popen, interrupt_event: threading.Event) -> bool:
    if proc.poll() is not None:
        return interrupt_event.is_set()
    if not interrupt_event.is_set():
        return False
    # Mobile interrupt must stop shell loops (bash -c 'while ... sleep 1').
    # SIGINT only cancels the current sleep and the shell keeps running.
    send_signal_to_process_tree(proc, signal.SIGTERM)
    for _ in range(15):
        if proc.poll() is not None:
            return True
        time.sleep(0.2)
    send_signal_to_process_tree(proc, signal.SIGKILL)
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
    return True


def run_command_with_pty(
    command: Sequence[str],
    store: RunStore,
    run_id: str,
    syncer: CloudSyncer,
    interrupt_event: threading.Event | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, bool]:
    previous_sighup = ignore_sighup()
    master_fd, slave_fd = os.openpty()
    set_pty_winsize(master_fd)
    proc: subprocess.Popen[bytes] | None = None
    try:
        try:
            proc = subprocess.Popen(
                list(command),
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
                env=env,
                **subprocess_session_kwargs(),
            )
        except Exception:
            restore_sighup(previous_sighup)
            raise
    finally:
        os.close(slave_fd)

    store.mark_running(run_id, proc.pid)
    syncer.request_sync()

    def forward_signal(signum: int, _frame: object) -> None:
        send_signal_to_process_tree(proc, signum)

    previous_sigint = signal.signal(signal.SIGINT, forward_signal)
    previous_sigterm = signal.signal(signal.SIGTERM, forward_signal)

    def forward_winsize(_signum: int, _frame: object) -> None:
        set_pty_winsize(master_fd)

    previous_sigwinch = None
    if hasattr(signal, "SIGWINCH"):
        try:
            previous_sigwinch = signal.signal(signal.SIGWINCH, forward_winsize)
        except (ValueError, OSError):
            previous_sigwinch = None
    stdin_fd = sys.stdin.fileno() if sys.stdin is not None and sys.stdin.isatty() else None
    output = bytearray()
    last_output_flush = 0.0

    interrupted = False
    try:
        while proc.poll() is None:
            if interrupt_event is not None and terminate_process_on_interrupt(proc, interrupt_event):
                interrupted = True
                break
            read_fds = [master_fd]
            if stdin_fd is not None:
                read_fds.append(stdin_fd)
            ready, _, _ = select.select(read_fds, [], [], 0.2)
            if master_fd in ready:
                chunk = read_pty_chunk(master_fd)
                if chunk:
                    output.extend(chunk)
                    if flush_pty_output(
                        output,
                        store,
                        run_id,
                        syncer,
                        flush_due=time.monotonic() - last_output_flush >= OUTPUT_STORE_FLUSH_SECONDS,
                    ):
                        last_output_flush = time.monotonic()
                    write_bytes(sys.stdout, chunk)
            if stdin_fd is not None and stdin_fd in ready:
                try:
                    user_input = os.read(stdin_fd, 4096)
                except OSError:
                    stdin_fd = None
                    user_input = b""
                if user_input:
                    try:
                        os.write(master_fd, user_input)
                    except OSError:
                        stdin_fd = None
                else:
                    stdin_fd = None

        while True:
            chunk = read_pty_chunk(master_fd)
            if not chunk:
                break
            output.extend(chunk)
            if flush_pty_output(
                output,
                store,
                run_id,
                syncer,
                flush_due=time.monotonic() - last_output_flush >= OUTPUT_STORE_FLUSH_SECONDS,
            ):
                last_output_flush = time.monotonic()
            write_bytes(sys.stdout, chunk)
    finally:
        signal.signal(signal.SIGINT, previous_sigint)
        signal.signal(signal.SIGTERM, previous_sigterm)
        if previous_sigwinch is not None and hasattr(signal, "SIGWINCH"):
            signal.signal(signal.SIGWINCH, previous_sigwinch)
        restore_sighup(previous_sighup)
        flush_pty_output(output, store, run_id, syncer, force=True)
        os.close(master_fd)

    exit_code = proc.wait()
    return exit_code, interrupted


def set_pty_winsize(master_fd: int) -> None:
    """Size the PTY to the real terminal so child progress bars (tqdm, etc.)
    render at the correct width. Without this the PTY defaults to 0 columns and
    progress bars either don't draw or wrap into endless new lines."""
    try:
        import fcntl
        import struct
        import termios
    except Exception:
        return
    size = None
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        try:
            if stream is not None and stream.isatty():
                size = fcntl.ioctl(stream.fileno(), termios.TIOCGWINSZ, b"\x00" * 8)
                break
        except Exception:
            continue
    if size is None:
        try:
            cols, rows = os.get_terminal_size()
        except Exception:
            cols, rows = 100, 30
        size = struct.pack("HHHH", rows, cols, 0, 0)
    try:
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, size)
    except Exception:
        pass


def read_pty_chunk(master_fd: int) -> bytes:
    try:
        return os.read(master_fd, 4096)
    except OSError:
        return b""


def write_bytes(target, data: bytes) -> None:
    try:
        buffer = getattr(target, "buffer", None)
        if buffer is not None:
            buffer.write(data)
            buffer.flush()
            return
        target.write(data.decode(errors="replace"))
        target.flush()
    except (BrokenPipeError, OSError):
        return


def write_text(target, text: str) -> None:
    try:
        target.write(text)
        target.flush()
    except (BrokenPipeError, OSError):
        return


def flush_pty_output(
    output: bytearray,
    store: RunStore,
    run_id: str,
    syncer: CloudSyncer,
    force: bool = False,
    flush_due: bool = False,
) -> bool:
    if not output:
        return False
    if not force and not flush_due and len(output) < OUTPUT_STORE_BATCH_CHARS:
        return False
    text = output.decode(errors="replace")
    output.clear()
    store.append_output(run_id, "stdout_tail", text)
    syncer.request_sync()
    return True


def run_command_with_pipes(
    command: Sequence[str],
    store: RunStore,
    run_id: str,
    syncer: CloudSyncer,
    interrupt_event: threading.Event | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, bool]:
    previous_sighup = ignore_sighup()
    try:
        proc = subprocess.Popen(
            list(command),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            # Keep the locale encoding and escape invalid bytes so readers keep draining both pipes.
            errors="backslashreplace",
            bufsize=1,
            env=env,
            **subprocess_session_kwargs(),
        )
    except Exception:
        restore_sighup(previous_sighup)
        raise

    store.mark_running(run_id, proc.pid)
    syncer.request_sync()

    stop_forwarding = threading.Event()

    def forward_signal(signum: int, _frame: object) -> None:
        send_signal_to_process_tree(proc, signum)

    previous_sigint = signal.signal(signal.SIGINT, forward_signal)
    previous_sigterm = signal.signal(signal.SIGTERM, forward_signal)
    interrupted = False

    try:
        threads = [
            threading.Thread(
                target=stream_output,
                args=(proc.stdout, sys.stdout, store, run_id, "stdout_tail", stop_forwarding, syncer.request_sync),
                daemon=True,
            ),
            threading.Thread(
                target=stream_output,
                args=(proc.stderr, sys.stderr, store, run_id, "stderr_tail", stop_forwarding, syncer.request_sync),
                daemon=True,
            ),
        ]
        for thread in threads:
            thread.start()

        while proc.poll() is None:
            if interrupt_event is not None and terminate_process_on_interrupt(proc, interrupt_event):
                interrupted = True
                break
            time.sleep(0.2)
        exit_code = proc.returncode if proc.returncode is not None else proc.wait()
        for thread in threads:
            thread.join(timeout=2)
        stop_forwarding.set()
    finally:
        signal.signal(signal.SIGINT, previous_sigint)
        signal.signal(signal.SIGTERM, previous_sigterm)
        restore_sighup(previous_sighup)

    return exit_code, interrupted


def configured_cloud_client() -> CloudClient | None:
    config = CloudConfig.load()
    if config is None:
        return None
    return CloudClient(config)


def stream_output(
    pipe,
    target,
    store: RunStore,
    run_id: str,
    stream_name: str,
    stop: threading.Event,
    on_update: Callable[[], None] | None = None,
) -> None:
    if pipe is None:
        return
    buffered: list[str] = []
    buffered_chars = 0
    last_flush = 0.0

    def flush_buffer() -> None:
        nonlocal buffered_chars, last_flush
        if not buffered:
            return
        store.append_output(run_id, stream_name, "".join(buffered))
        buffered.clear()
        buffered_chars = 0
        last_flush = time.monotonic()
        if on_update is not None:
            on_update()

    while not stop.is_set():
        chunk = pipe.readline()
        if chunk == "":
            break
        write_text(target, chunk)
        buffered.append(chunk)
        buffered_chars += len(chunk)
        if (
            last_flush == 0.0
            or buffered_chars >= OUTPUT_STORE_BATCH_CHARS
            or time.monotonic() - last_flush >= OUTPUT_STORE_FLUSH_SECONDS
        ):
            flush_buffer()
    flush_buffer()


def ignore_sighup():
    if not hasattr(signal, "SIGHUP"):
        return None
    return signal.signal(signal.SIGHUP, signal.SIG_IGN)


def restore_sighup(previous_handler) -> None:
    if previous_handler is None or not hasattr(signal, "SIGHUP"):
        return
    signal.signal(signal.SIGHUP, previous_handler)


def print_help() -> None:
    print(
        """好了么 command runner

Usage:
  hao [options] <command> [args...]

Options:
  -h, --help            Show this help message and exit.
  -V, --version         Show version and exit.

Commands:
  login                 Pair this device with the Android app
  status                Show recent command runs (local)
  doctor                Diagnose configuration, connectivity and heartbeat
  sync                  Manually sync pending runs to cloud
  update                Update hao CLI to latest version

  project use NAME      Set default project for future runs
  project clear         Clear default project
  project status        Show current default project

  cloud-login           Configure cloud token directly (for CI/scripts)
  cloud-status          Show current cloud configuration
  cloud-logout          Remove cloud configuration

  devices list          List paired devices
  devices rename <id> <name>
                        Rename a device
  devices revoke <id>   Revoke a device

  status                (with filters) List/filter runs
  clear                 Clear local (and optionally cloud) run history
  stop <run-id>         Stop a running command
  cancel <run-id>       Alias for stop

  server                Run local cloud server
  public                Run local server + Cloudflare tunnel
  ngrok                 Run local server + ngrok tunnel
  heartbeat             Manage local heartbeat daemon

Run commands (primary usage):
  hao <command> [args...]
  hao --project NAME <command> [args...]
  hao --no-project <command> [args...]
  hao 'shell | pipeline | with | metachars'

After login or cloud-login, normal hao commands sync status to cloud automatically.
Set a default project once with `hao project use NAME`; otherwise git repo names are used automatically.
Override one run with --project or --no-project.

Notes:
- Subcommand names take precedence over running commands with the same name.
  Use `hao -- <command>` or full path to bypass.
- Shell features (|, &&, redirects, etc.) must be quoted as a single argument
  to hao, e.g. `hao 'echo a | grep b'`. hao will wrap with sh -c when needed.

New: hao devices, hao clear, hao stop, improved hao status.
"""
    )
