import argparse
import json
import sys
from app.core.database import SessionLocal, ensure_current_engine
from app.core.db_runtime import (
    get_effective_db_info,
    is_migration_in_progress,
    reset_runtime_db_config,
)
from app.core.schema_version import check_schema_compatibility
from app.services.captcha_service import disable_captcha
from app.services.db_migration_service import rollback_to_local_database
from app.services.system_service import disable_maintenance_mode
from app.services.tutor_provision import provision_tutor
from app.services.academic_service import seed_default_academic_data
from app.services.rbac_service import (
    AmbiguousOwnershipError,
    RbacError,
    designate_owner,
    initialize_rbac_and_ownership,
)
from app.services.vps_approval_service import (
    VpsApprovalError,
    execute_vps_approval_decision,
    inspect_approval_request_for_vps,
    list_approval_requests,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Valhalla Tutor CLI Administration")
    subparsers = parser.add_subparsers(dest="command")

    tutor_parser = subparsers.add_parser("create-tutor", help="Provision tutor account")
    tutor_parser.add_argument("--username", required=True, help="Tutor username")
    tutor_parser.add_argument("--password", required=True, help="Tutor password")
    tutor_parser.add_argument("--name", default="Valhalla Tutor", help="Full name")
    tutor_parser.add_argument("--email", default=None, help="Tutor email (optional)")
    tutor_parser.add_argument("--timezone", default="Asia/Tehran", help="User timezone")

    subparsers.add_parser("seed-academic", help="Seed default academic tracks and subjects")
    subparsers.add_parser(
        "disable-captcha",
        help="Emergency recovery: disable login captcha by setting provider to 'off'",
    )
    subparsers.add_parser(
        "show-db-config",
        help="Display active database connection details without exposing passwords",
    )
    subparsers.add_parser(
        "reset-db-config",
        help="Emergency recovery: remove runtime DB override and migration lock to revert to .env",
    )
    subparsers.add_parser(
        "rollback-local",
        help="Dump active external database, restore into local Docker PostgreSQL, and revert to local DB",
    )
    subparsers.add_parser(
        "disable-maintenance",
        help="Emergency recovery: disable Maintenance Mode immediately",
    )
    subparsers.add_parser(
        "check-schema",
        help="Verify database Alembic revision matches this application image's head(s)",
    )
    subparsers.add_parser(
        "migration-plan",
        help="Inspect pending Alembic migrations and potentially destructive operations",
    )
    init_rbac_parser = subparsers.add_parser(
        "init-rbac",
        help="Seed built-in RBAC permissions and roles and safely initialize Owner",
    )
    init_rbac_parser.add_argument(
        "--owner-username",
        default=None,
        help="Explicitly designate this tutor username as Owner",
    )
    owner_parser = subparsers.add_parser(
        "designate-owner",
        help="Explicitly designate or transfer protected Owner status to a tutor account",
    )
    owner_parser.add_argument("--username", required=True, help="Target tutor username")
    owner_parser.add_argument(
        "--force-transfer",
        action="store_true",
        help="Transfer ownership if another Owner is already designated",
    )

    approval_list_parser = subparsers.add_parser(
        "approval-list",
        help="List VPS approval requests for staff administration",
    )
    approval_list_parser.add_argument(
        "--status",
        default="pending",
        choices=["pending", "approved", "rejected", "expired", "cancelled", "all"],
        help="Filter by approval request status",
    )
    approval_list_parser.add_argument("--json", action="store_true", help="Output JSON")

    approval_inspect_parser = subparsers.add_parser(
        "approval-inspect",
        help="Output display-safe JSON details for a single VPS approval request",
    )
    approval_inspect_parser.add_argument("--code", required=True, help="Request code or UUID")

    approval_exec_parser = subparsers.add_parser(
        "approval-execute",
        help="Verify host-signed Ed25519 approval and execute or reject the bound request",
    )
    approval_exec_parser.add_argument("--code", required=True, help="Request code or UUID")
    approval_exec_parser.add_argument(
        "--decision",
        required=True,
        choices=["approve", "reject"],
        help="Signed decision",
    )
    approval_exec_parser.add_argument("--signature", required=True, help="128-char Ed25519 hex signature")
    approval_exec_parser.add_argument("--decided-by", default="ssh:vps", help="Operator identifier")
    approval_exec_parser.add_argument("--reason", default=None, help="Optional rejection/approval note")

    args = parser.parse_args()
    if args.command == "create-tutor":
        ensure_current_engine()
        db = SessionLocal()
        try:
            tutor = provision_tutor(
                db=db,
                username=args.username,
                password=args.password,
                full_name=args.name,
                email=args.email,
                timezone=args.timezone,
            )
            print(f"Tutor account '{tutor.username}' provisioned successfully (ID: {tutor.id}).")
        finally:
            db.close()
    elif args.command == "seed-academic":
        ensure_current_engine()
        db = SessionLocal()
        try:
            seed_default_academic_data(db)
            print("Default academic tracks ('ریاضی', 'تجربی') and subjects seeded successfully.")
        finally:
            db.close()
    elif args.command == "disable-captcha":
        ensure_current_engine()
        db = SessionLocal()
        try:
            rec = disable_captcha(db)
            print(f"Login captcha disabled (provider set to '{rec.provider}').")
        finally:
            db.close()
    elif args.command == "show-db-config":
        info = get_effective_db_info(include_secrets=False)
        print(f"source={info.source}")
        print(f"mode={info.mode}")
        print(f"host={info.host}")
        print(f"port={info.port}")
        print(f"dbname={info.dbname}")
        print(f"user={info.user}")
        print(f"sslmode={info.sslmode}")
        print(f"generation={info.generation}")
        print(f"migration_lock={is_migration_in_progress()}")
    elif args.command == "reset-db-config":
        removed_cfg, removed_lock = reset_runtime_db_config()
        print(
            f"Runtime DB reset complete (removed_override={removed_cfg}, removed_lock={removed_lock}). "
            "Application will use .env DATABASE_URL / POSTGRES_* settings."
        )
    elif args.command == "rollback-local":
        result = rollback_to_local_database()
        print(result.message)
    elif args.command == "disable-maintenance":
        ensure_current_engine()
        db = SessionLocal()
        try:
            disable_maintenance_mode(db)
            print("Maintenance Mode disabled successfully.")
        finally:
            db.close()
    elif args.command == "check-schema":
        eng = ensure_current_engine()
        with eng.connect() as conn:
            res = check_schema_compatibility(conn, strict=True)
        print(f"status={res.status}")
        print(f"current_revisions={','.join(res.current_revisions) or 'none'}")
        print(f"expected_heads={','.join(res.expected_heads) or 'none'}")
        if not res.compatible:
            print(f"ERROR: {res.message}", file=sys.stderr)
            sys.exit(1)
    elif args.command == "migration-plan":
        eng = ensure_current_engine()
        with eng.connect() as conn:
            res = check_schema_compatibility(conn, strict=True)
        print(f"status={res.status}")
        print(f"compatible={'true' if res.compatible else 'false'}")
        print(f"current_revisions={','.join(res.current_revisions) or 'none'}")
        print(f"expected_heads={','.join(res.expected_heads) or 'none'}")
        print(f"pending_count={len(res.pending_revisions)}")
        print(f"pending_revisions={','.join(res.pending_revisions) or 'none'}")
        print(f"has_destructive={'true' if res.destructive_revisions else 'false'}")
        print(f"destructive_revisions={','.join(res.destructive_revisions) or 'none'}")
        if res.status in ("ahead", "diverged"):
            print(f"ERROR: {res.message}", file=sys.stderr)
            sys.exit(2)
    elif args.command == "init-rbac":
        ensure_current_engine()
        db = SessionLocal()
        try:
            res = initialize_rbac_and_ownership(
                db,
                owner_username=args.owner_username,
                strict=True,
                commit=True,
            )
            print(f"status={res['status']}")
            print(f"owner_username={res['owner_username'] or 'none'}")
            print(f"permissions_created={res['permissions_created']}")
            print(f"roles_created={res['roles_created']}")
        except (AmbiguousOwnershipError, RbacError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            sys.exit(1)
        finally:
            db.close()
    elif args.command == "designate-owner":
        ensure_current_engine()
        db = SessionLocal()
        try:
            owner = designate_owner(
                db,
                username=args.username,
                force_transfer=args.force_transfer,
                commit=True,
            )
            print(f"Owner designated successfully: '{owner.username}' (ID: {owner.id}).")
        except RbacError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            sys.exit(1)
        finally:
            db.close()
    elif args.command == "approval-list":
        ensure_current_engine()
        db = SessionLocal()
        try:
            data = list_approval_requests(db, status_filter=args.status, per_page=50)
            if args.json:
                print(
                    json.dumps(
                        [
                            {
                                "id": str(item["request"].id),
                                "request_code": item["request"].request_code,
                                "operation_type": item["request"].operation_type,
                                "status": item["request"].status,
                                "target_label": item["request"].target_label,
                                "requester": item["requester"].username if item["requester"] else None,
                                "expires_at": item["expires_at_iso"],
                            }
                            for item in data["items"]
                        ],
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            elif not data["items"]:
                print(f"No approval requests found (status={args.status}).")
            else:
                for item in data["items"]:
                    r = item["request"]
                    req_by = item["requester"].username if item["requester"] else "system"
                    print(
                        f"{r.request_code} | {r.status.upper():9s} | {r.operation_type:23s} | "
                        f"target={r.target_label} | by={req_by} | expires={item['expires_at_iso']}"
                    )
        finally:
            db.close()
    elif args.command == "approval-inspect":
        ensure_current_engine()
        db = SessionLocal()
        try:
            info = inspect_approval_request_for_vps(db, args.code)
            print(json.dumps(info, ensure_ascii=False, indent=2))
        except (RbacError, VpsApprovalError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            sys.exit(1)
        finally:
            db.close()
    elif args.command == "approval-execute":
        ensure_current_engine()
        db = SessionLocal()
        try:
            req = execute_vps_approval_decision(
                db,
                code_or_id=args.code,
                decision=args.decision,
                signature_hex=args.signature,
                decided_by=args.decided_by,
                reason=args.reason,
            )
            print(
                f"status={req.status} request_code={req.request_code} "
                f"operation={req.operation_type} decided_by={req.decided_by}"
            )
        except (RbacError, VpsApprovalError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            sys.exit(1)
        finally:
            db.close()
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()

