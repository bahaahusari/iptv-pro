r"""
Migrate local SQLite database (iptv_pro.db) to Cloud Firestore (Spark Free Tier)
using the free-tier-optimized chunked schema (~140 total docs for ~94k rows).

Usage:
    .\venv\Scripts\python.exe migrate_to_firestore.py --dry-run
    .\venv\Scripts\python.exe migrate_to_firestore.py
"""
import argparse
import json
import os
import sys

os.chdir(os.path.dirname(os.path.abspath(__file__)))
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
        sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    except Exception:
        pass

from app.core.config import settings
from app.db.firestore_sync import migrate_sqlite_to_firestore


def main():
    parser = argparse.ArgumentParser(description="Migrate iptv_pro.db SQLite data into Cloud Firestore (free tier).")
    parser.add_argument("--sqlite", default="iptv_pro.db", help="Path to SQLite database file (default: iptv_pro.db)")
    parser.add_argument("--dry-run", action="store_true", help="Pack and verify chunk sizes without writing to Firestore")
    parser.add_argument("--keep-stale", action="store_true", help="Do not delete stale chunk docs from prior runs")
    args = parser.parse_args()

    if not os.path.exists(args.sqlite):
        print(f"ERROR: SQLite file not found: {args.sqlite}")
        sys.exit(1)

    print(f"Target Firebase Project : {settings.FIREBASE_PROJECT_ID}")
    print(f"Source SQLite Database  : {args.sqlite}")
    print(f"Mode                    : {'DRY RUN (no Firestore writes)' if args.dry_run else 'LIVE UPLOAD'}")
    print("-" * 60)

    try:
        summary = migrate_sqlite_to_firestore(
            sqlite_path=args.sqlite,
            dry_run=args.dry_run,
            clear_stale_chunks=not args.keep_stale,
        )
        print(json.dumps(summary, indent=2))
        print("-" * 60)
        if args.dry_run:
            print("Dry run succeeded! Run without --dry-run to upload to Firestore.")
        else:
            print(f"Migration complete! Uploaded {summary['total_rows']} rows into {summary['total_firestore_docs']} Firestore docs ({summary['free_tier_write_pct']}% of daily 20k free-tier writes).")
    except Exception as e:
        print(f"\nMIGRATION FAILED: {e}")
        if "403" in str(e) or "PERMISSION_DENIED" in str(e) or "disabled" in str(e).lower():
            print(
                "\nACTION REQUIRED IN FIREBASE CONSOLE:\n"
                f"1. Open https://console.firebase.google.com/project/{settings.FIREBASE_PROJECT_ID}/firestore\n"
                "2. Click 'Create database' -> Standard edition -> pick a location (e.g. eur3 or nam5) -> Start in test mode (or deploy firestore.rules).\n"
                "3. Re-run: .\\venv\\Scripts\\python.exe migrate_to_firestore.py\n"
            )
        sys.exit(1)


if __name__ == "__main__":
    main()
