#!/usr/bin/env python3
"""Host-only SSH CLI for independent Ed25519 VPS approval of staff administration.

Security boundary:
    - The Ed25519 private key lives exclusively on the VPS host (chmod 0600).
    - The web container only receives ``VPS_APPROVAL_PUBLIC_KEY`` and CANNOT sign approvals.
    - This script fetches display-safe request metadata from the container, prints the
      exact account/roles/permissions/scope for human confirmation, signs the canonical
      binding envelope locally on the host, and sends only the signature back.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.vps_crypto import (  # noqa: E402
    build_approval_signing_message,
    derive_ed25519_public_key,
    generate_ed25519_keypair,
    sign_ed25519,
)

DEFAULT_KEY_FILE = PROJECT_ROOT / ".vps-keys" / "vps_approval_ed25519.key"
DEFAULT_PUB_FILE = PROJECT_ROOT / ".vps-keys" / "vps_approval_ed25519.pub"
DEFAULT_ENV_FILE = PROJECT_ROOT / ".env"


def _detect_active_profile_service(compose_file: Path) -> tuple[str, str]:
    for prof, svc in (("blue", "web_blue"), ("green", "web_green"), ("legacy", "web")):
        proc = subprocess.run(
            [
                "docker", "compose",
                "--project-directory", str(PROJECT_ROOT),
                "-f", str(compose_file),
                "--profile", prof,
                "ps", "--status", "running", "--services",
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0 and svc in proc.stdout.splitlines():
            return prof, svc
    return "blue", "web_blue"


def _run_app_cli(cli_args: List[str], *, local: bool, compose_file: Path) -> subprocess.CompletedProcess:
    if local:
        cmd = [sys.executable, "-m", "app.cli", *cli_args]
    else:
        prof, svc = _detect_active_profile_service(compose_file)
        cmd = [
            "docker", "compose",
            "--project-directory", str(PROJECT_ROOT),
            "-f", str(compose_file),
            "--profile", prof,
            "exec", "-T", svc,
            "python", "-m", "app.cli", *cli_args,
        ]
    return subprocess.run(cmd, capture_output=True, text=True)


def _upsert_env_var(env_file: Path, key: str, value: str) -> None:
    lines = env_file.read_text(encoding="utf-8").splitlines() if env_file.exists() else []
    updated = False
    out = []
    for line in lines:
        if line.startswith(f"{key}="):
            out.append(f"{key}={value}")
            updated = True
        else:
            out.append(line)
    if not updated:
        out.append(f"{key}={value}")
    env_file.write_text("\n".join(out) + "\n", encoding="utf-8")


def cmd_init_key(args: argparse.Namespace) -> int:
    key_file = Path(args.key_file)
    pub_file = key_file.with_suffix(".pub")
    if key_file.exists() and not args.force:
        print(f"ERROR: Private key already exists at {key_file}. Use --force to overwrite.", file=sys.stderr)
        return 1

    priv_key, pub_key = generate_ed25519_keypair()
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text(priv_key + "\n", encoding="utf-8")
    pub_file.write_text(pub_key + "\n", encoding="utf-8")
    try:
        os.chmod(key_file.parent, 0o700)
        os.chmod(key_file, 0o600)
        os.chmod(pub_file, 0o644)
    except OSError:
        pass

    print(f"Host-only Ed25519 private key written to: {key_file} (keep this file off the web container!)")
    print(f"Public key written to: {pub_file}")
    print(f"\nVPS_APPROVAL_PUBLIC_KEY={pub_key}\n")

    if args.write_env:
        env_file = Path(args.env_file)
        _upsert_env_var(env_file, "VPS_APPROVAL_PUBLIC_KEY", pub_key)
        print(f"Updated {env_file} with VPS_APPROVAL_PUBLIC_KEY (private key was NOT written to .env).")
        print("Restart/update the web container so it loads the new public key.")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    proc = _run_app_cli(
        ["approval-list", "--status", args.status],
        local=args.local,
        compose_file=Path(args.compose_file),
    )
    if proc.stdout:
        print(proc.stdout, end="")
    if proc.stderr:
        print(proc.stderr, end="", file=sys.stderr)
    return proc.returncode


def _print_review_summary(info: dict) -> None:
    s = info.get("summary") or {}
    sep = "=" * 72
    print(sep)
    print("  VALHALLA TUTOR — INDEPENDENT VPS APPROVAL REVIEW")
    print(sep)
    print(f"  Request Code : {info['request_code']}")
    print(f"  Request UUID : {info['id']}")
    print(f"  Operation    : {info['operation_type']}")
    print(f"  Status       : {info['status'].upper()}")
    print(f"  Integrity OK : {'YES' if info.get('integrity_ok') else 'NO — TAMPERED!'}")
    print(f"  Requester    : {info.get('requester_full_name') or '?'} (@{info.get('requester_username') or '?'})")
    if info.get("requester_ip"):
        print(f"  Requester IP : {info['requester_ip']}")
    print(f"  Target       : {info['target_label']}")
    print(f"  Expires (UTC): {info['expires_at']}")
    print(f"  Payload Hash : {info['payload_sha256']}")
    print("-" * 72)

    roles = s.get("roles") or []
    if roles:
        role_str = ", ".join(f"{r.get('name')} ({r.get('slug')})" for r in roles)
        print(f"  Roles        : {role_str}")
    if s.get("added_roles"):
        print(f"  Added Roles  : {', '.join(s['added_roles'])}")
    if s.get("removed_roles"):
        print(f"  Removed Roles: {', '.join(s['removed_roles'])}")

    if s.get("scope_type") or s.get("new_scope_type"):
        sc = s.get("new_scope_type") or s.get("scope_type")
        prev_sc = s.get("previous_scope_type")
        sc_line = f"{prev_sc} -> {sc}" if prev_sc else str(sc)
        grades = s.get("new_grades") if "new_grades" in s else s.get("allowed_grades")
        if grades:
            sc_line += f" (grades: {', '.join(grades)})"
        print(f"  Student Scope: {sc_line}")

    if s.get("added_students"):
        print(f"  Added Students ({len(s['added_students'])}): {', '.join(s['added_students'][:10])}")
        if len(s["added_students"]) > 10:
            print(f"    ... and {len(s['added_students']) - 10} more")

    added_perms = s.get("added_permissions") or []
    eff_perms = s.get("effective_permissions") or []
    if added_perms:
        print(f"  Added Permissions ({len(added_perms)}):")
        for k in added_perms:
            print(f"    + {k}")
    elif eff_perms:
        print(f"  Effective Permissions ({len(eff_perms)}):")
        for k in eff_perms:
            print(f"    * {k}")
    if s.get("removed_permissions"):
        print(f"  Removed Permissions ({len(s['removed_permissions'])}):")
        for k in s["removed_permissions"]:
            print(f"    - {k}")
    if s.get("assigned_staff_count"):
        print(f"  Affected Staff Count: {s['assigned_staff_count']}")
    print(sep)


def cmd_review(args: argparse.Namespace) -> int:
    key_file = Path(args.key_file)
    if not key_file.is_file():
        print(
            f"ERROR: Host private key not found at {key_file}. Run init-key first.",
            file=sys.stderr,
        )
        return 1
    priv_key = key_file.read_text(encoding="utf-8").strip()
    pub_preview = derive_ed25519_public_key(priv_key)

    compose_file = Path(args.compose_file)
    insp = _run_app_cli(
        ["approval-inspect", "--code", args.code],
        local=args.local,
        compose_file=compose_file,
    )
    if insp.returncode != 0:
        print(insp.stderr or insp.stdout or "ERROR: Failed to inspect approval request.", file=sys.stderr)
        return 1

    info = json.loads(insp.stdout)
    _print_review_summary(info)
    print(f"  Signing Key  : {pub_preview[:24]}...{pub_preview[-8:]}")

    if not info.get("integrity_ok"):
        print("ERROR: Payload SHA-256 mismatch detected! Refusing to sign.", file=sys.stderr)
        return 2
    if info.get("status") != "pending":
        print(f"Request is already '{info.get('status')}'. No action taken.", file=sys.stderr)
        return 1

    decision: Optional[str] = None
    if args.approve and args.reject:
        print("ERROR: Choose only one of --approve or --reject.", file=sys.stderr)
        return 1
    if args.approve:
        decision = "approve"
    elif args.reject:
        decision = "reject"

    code = info["request_code"]
    if decision is None:
        raw = input(f"\nType 'APPROVE {code}' to approve or 'REJECT {code}' to reject: ").strip()
        if raw == f"APPROVE {code}":
            decision = "approve"
        elif raw == f"REJECT {code}":
            decision = "reject"
        else:
            print("Confirmation did not match. Cancelled with no changes.")
            return 1
    elif not args.yes:
        expected = f"{decision.upper()} {code}"
        raw = input(f"\nConfirm by typing '{expected}': ").strip()
        if raw != expected:
            print("Confirmation did not match. Cancelled with no changes.")
            return 1

    msg = build_approval_signing_message(
        request_id=info["id"],
        operation_type=info["operation_type"],
        payload_sha256=info["payload_sha256"],
        nonce=info["nonce"],
        expires_at_epoch=int(info["expires_at_epoch"]),
        decision=decision,
    )
    signature = sign_ed25519(priv_key, msg)
    decided_by = f"ssh:{getpass.getuser()}@{socket.gethostname()}"

    exec_args = [
        "approval-execute",
        "--code", code,
        "--decision", decision,
        "--signature", signature,
        "--decided-by", decided_by,
    ]
    if args.reason:
        exec_args.extend(["--reason", args.reason])

    res = _run_app_cli(exec_args, local=args.local, compose_file=compose_file)
    if res.stdout:
        print(res.stdout, end="")
    if res.stderr:
        print(res.stderr, end="", file=sys.stderr)
    return res.returncode


def main() -> int:
    parser = argparse.ArgumentParser(description="Valhalla Tutor Host-Side VPS Approval Tool")
    parser.add_argument("--compose-file", default=str(PROJECT_ROOT / "docker-compose.yml"))
    parser.add_argument("--local", action="store_true", help="Invoke app.cli directly instead of docker compose exec")

    sub = parser.add_subparsers(dest="command")

    p_init = sub.add_parser("init-key", help="Generate host-only Ed25519 approval keypair")
    p_init.add_argument("--key-file", default=str(DEFAULT_KEY_FILE))
    p_init.add_argument("--env-file", default=str(DEFAULT_ENV_FILE))
    p_init.add_argument("--write-env", action="store_true", help="Write VPS_APPROVAL_PUBLIC_KEY to .env")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing private key")

    p_list = sub.add_parser("list", help="List VPS approval requests")
    p_list.add_argument(
        "--status",
        default="pending",
        choices=["pending", "approved", "rejected", "expired", "cancelled", "all"],
    )

    p_rev = sub.add_parser("review", help="Inspect, confirm, sign, and execute an approval request")
    p_rev.add_argument("code", help="Request code (e.g. VHA-XXXX-XXXX) or UUID")
    p_rev.add_argument("--key-file", default=str(DEFAULT_KEY_FILE))
    p_rev.add_argument("--approve", action="store_true")
    p_rev.add_argument("--reject", action="store_true")
    p_rev.add_argument("--yes", action="store_true", help="Skip interactive confirmation prompt")
    p_rev.add_argument("--reason", default=None)

    args = parser.parse_args()
    if args.command == "init-key":
        return cmd_init_key(args)
    if args.command == "list":
        return cmd_list(args)
    if args.command == "review":
        return cmd_review(args)
    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
