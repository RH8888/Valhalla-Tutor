"""Mega Fake Data Generator for Valhalla Tutor stress-testing across all domains."""
from __future__ import annotations

import argparse
import random
import sys
import time
from pathlib import Path

from sqlalchemy import or_, select, text

# Ensure project root is in sys.path
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.core.database import SessionLocal
from app.core.storage import get_upload_base_path
from app.models.user import User
from scripts.demo_cleanup import cleanup_demo_data
from scripts.demo_mega_common import (
    DEFAULT_DEMO_PASSWORD,
    SCALE_PRESETS,
    MegaStats,
    check_environment_guard,
)
from scripts.demo_mega_curriculum import (
    ensure_curriculum,
    generate_books_and_courses,
    generate_students,
    resolve_or_create_tutor,
)
from scripts.demo_mega_engagement import (
    generate_conversations_and_messages,
    generate_meetings_and_scheduler,
)
from scripts.demo_mega_exams import (
    generate_external_and_historical_exams,
    generate_practice_exams_and_attempts,
)
from scripts.demo_mega_features import (
    generate_billing_and_invoices,
    generate_bug_reporting_demo,
    generate_comparison_and_ux,
    generate_exam_question_analyses,
    generate_smart_radar,
    generate_teachers_and_qa,
)
from scripts.demo_mega_org import generate_org_tree_and_teams
from scripts.demo_mega_plans import generate_plans_and_assignments


def _format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.2f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def _calc_demo_upload_usage() -> tuple[int, int]:
    upload_base = get_upload_base_path()
    if not upload_base.exists():
        return 0, 0
    total_files = 0
    total_bytes = 0
    for p in upload_base.rglob("demo_*.pdf"):
        try:
            total_bytes += p.stat().st_size
            total_files += 1
        except OSError:
            pass
    return total_files, total_bytes


def run_cleanup_only() -> dict[str, int]:
    t0 = time.perf_counter()
    db = SessionLocal()
    try:
        print("\n🧹 Cleaning up all demo / mega-demo records and files...")
        counts = cleanup_demo_data(db)
        elapsed = time.perf_counter() - t0
        print("\n✅ Cleanup completed cleanly!")
        print(f"   Elapsed time: {elapsed:.2f}s")
        print("\n   Removed rows / files:")
        print("   " + "-" * 48)
        for k, v in sorted(counts.items()):
            if k == "bytes_freed":
                print(f"   {k:<32} {_format_bytes(v):>12}")
            elif v > 0:
                print(f"   {k:<32} {v:>12,}")
        print("   " + "-" * 48)
        return counts
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def run_mega_generator(scale_name: str, seed: int, clean_first: bool) -> MegaStats:
    scale = SCALE_PRESETS[scale_name]
    rng = random.Random(seed)
    stats = MegaStats()
    t0 = time.perf_counter()

    db = SessionLocal()
    try:
        if clean_first:
            print("🧹 [--clean-first] Removing existing demo/mega records before seeding...")
            cleanup_demo_data(db)
        else:
            existing_demo = db.execute(
                select(User.id).where(
                    or_(
                        User.username.startswith("mega_", autoescape=True),
                        User.username.startswith("demo_", autoescape=True),
                    )
                ).limit(1)
            ).first()
            if existing_demo:
                raise RuntimeError(
                    "Existing demo/mega users detected in database. "
                    "Run with --clean-first to wipe prior demo data first, or --cleanup-only to remove it."
                )

        print(f"\n🚀 Generating Valhalla Tutor Mega Demo Data (scale={scale.name}, seed={seed})...")

        print("   [1/10] Resolving tutor & curriculum (tracks + subjects)...")
        tutor, created_demo_tutor = resolve_or_create_tutor(db, stats, rng)
        tracks_by_key, subjects_by_name = ensure_curriculum(db, stats)

        print(f"   [2/10] Generating {scale.books_count} books and chapters...")
        catalog = generate_books_and_courses(db, scale, rng, stats, tracks_by_key, subjects_by_name)

        print(f"   [3/10] Generating {scale.total_students} students (including 4 edge-case personas)...")
        profiles = generate_students(db, scale, rng, stats, catalog)

        print("   [4/10] Generating org tree, departments, positions, 4 advisor teams & relationships...")
        org_ctx = generate_org_tree_and_teams(
            db, rng, stats, tutor, created_demo_tutor, profiles, catalog
        )

        print("   [5/10] Generating study plans, assignments & completion audit history...")
        generate_plans_and_assignments(db, scale, rng, stats, tutor, profiles, catalog)

        print("   [6/10] Generating external exam series, sessions, results & historical exams...")
        generate_external_and_historical_exams(db, scale, rng, stats, tutor, profiles, catalog)

        print(f"   [7/10] Generating {scale.practice_exams_count} practice exams, booklets, attempts & mistake analyses...")
        generate_practice_exams_and_attempts(db, scale, rng, stats, profiles, catalog)
        generate_exam_question_analyses(db, rng, stats, profiles, catalog)

        print("   [8/10] Generating meetings, scheduler proposals & chat conversations...")
        generate_meetings_and_scheduler(db, scale, rng, stats, tutor, profiles)
        generate_conversations_and_messages(db, scale, rng, stats, tutor, profiles)

        print("   [9/10] Generating teachers, Q&A threads, Smart Radar & billing invoices/SMS...")
        generate_teachers_and_qa(db, scale, rng, stats, org_ctx, profiles, catalog)
        generate_smart_radar(db, scale, rng, stats, org_ctx, profiles)
        generate_billing_and_invoices(db, scale, rng, stats, org_ctx, profiles)

        print("   [10/10] Generating student comparison groups, command palette & developer bug reports...")
        generate_comparison_and_ux(db, rng, stats, org_ctx)
        generate_bug_reporting_demo(db, rng, stats, org_ctx, profiles)

        db.commit()

        # Update PostgreSQL planner statistics immediately after bulk inserts
        dialect_name = db.bind.dialect.name if db.bind else ""
        if dialect_name == "postgresql":
            print("   Running PostgreSQL ANALYZE; to refresh query planner statistics...")
            db.execute(text("ANALYZE"))
            db.commit()

        elapsed = time.perf_counter() - t0
        disk_files, disk_bytes = _calc_demo_upload_usage()

        print("\n" + "=" * 68)
        print(f"✅ Mega Demo Data Generation Complete ({scale.name.upper()} scale)")
        print("=" * 68)
        print(f"⏱️  Total elapsed time : {elapsed:.2f}s")
        print(f"📁 Demo uploads disk  : {_format_bytes(disk_bytes)} across {disk_files:,} PDF files")
        print("\n📊 Exact Row Counts Created Per Table:")
        print("   " + "-" * 50)
        total_rows = 0
        for table_name, cnt in sorted(stats.table_counts.items()):
            total_rows += cnt
            print(f"   {table_name:<36} {cnt:>12,}")
        print("   " + "-" * 50)
        print(f"   {'TOTAL ROWS CREATED':<36} {total_rows:>12,}")

        print("\n🔑 Login Credentials:")
        if created_demo_tutor:
            print(f"   • Tutor (created demo) : username = '{tutor.username}' | password = '{DEFAULT_DEMO_PASSWORD}'")
        else:
            print(f"   • Tutor (existing)     : username = '{tutor.username}' (existing password preserved)")
        print(f"   • Regular students     : e.g. 'mega_math_10_005' | password = '{DEFAULT_DEMO_PASSWORD}'")
        print("\n🏛️  Org Tree & Staff Accounts (password = '" + DEFAULT_DEMO_PASSWORD + "'):")
        print("   • Central / Owner-only : mega_admin | mega_finance_hq | mega_exam_mgr | mega_content_mgr")
        print("                            mega_support_hq | mega_analyst | mega_developer | mega_tch_global")
        print("                            mega_owner_asst | mega_owner_sched")
        print("   • Senior Exp Team      : mega_adv_senior (+ asst, asst2 [G12], sched, fin, tch_bio)")
        print("   • Math Team            : mega_adv_math   (+ asst, sched, fin [pending VPS], tch_math)")
        print("   • Humanities Team      : mega_adv_hum    (+ asst, sched, temp_asst [suspended], tch_hum)")
        print("   • Grade 10 Team        : mega_adv_base10 (+ asst [selected], sched)")
        print("   • Cross-Team Shared    : mega_tch_phys_shared (Owner+Exp+Math) | mega_shared_ops (Math Fin + Hum RO)")
        print("\n🧪 Edge-Case Student Personas:")
        print(f"   1. mega_top         | password = '{DEFAULT_DEMO_PASSWORD}' (top performer, 15+ exams, full plans)")
        print(f"   2. mega_heavy_chat  | password = '{DEFAULT_DEMO_PASSWORD}' (76 messages across 8 months, pagination)")
        print(f"   3. mega_empty       | password = '{DEFAULT_DEMO_PASSWORD}' (0 plans, 0 exams, 0 meetings, 0 messages)")
        print(f"   4. mega_active_exam | password = '{DEFAULT_DEMO_PASSWORD}' (active IN_PROGRESS exam + past retakes)")
        print("=" * 68 + "\n")
        return stats
    except Exception as exc:
        db.rollback()
        print(f"\n❌ Mega demo generation failed: {exc}", file=sys.stderr)
        raise
    finally:
        db.close()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Valhalla Tutor Mega Fake Data Generator & Surgical Cleanup"
    )
    parser.add_argument(
        "--scale",
        choices=list(SCALE_PRESETS.keys()),
        default="mega",
        help="Dataset scale preset: standard (100), mega (250), or extreme (500). Default: mega.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Random seed for deterministic, repeatable generation. Default: 42.",
    )
    parser.add_argument(
        "--clean-first",
        action="store_true",
        help="Clean up prior demo/mega records before generating fresh data.",
    )
    parser.add_argument(
        "--cleanup-only",
        action="store_true",
        help="Remove 100%% of generated demo/mega DB rows and generated upload files.",
    )
    parser.add_argument(
        "--force-production",
        action="store_true",
        help="Override safety guard when ENVIRONMENT=production.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        check_environment_guard(args.force_production)
        if args.cleanup_only:
            run_cleanup_only()
        else:
            run_mega_generator(
                scale_name=args.scale,
                seed=args.seed,
                clean_first=args.clean_first,
            )
        return 0
    except Exception as exc:
        print(f"\n❌ Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
