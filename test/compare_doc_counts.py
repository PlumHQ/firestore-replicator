"""
Compare document counts between two Firestore databases, skipping internal collections.

NOTE: Make sure credentials are set via GOOGLE_APPLICATION_CREDENTIALS env var or cached locally via `gcloud auth application-default login`.

Usage:
    python3 compare_doc_counts.py --project <PROJECT> --primary <PRIMARY_DB> --replica <REPLICA_DB>
    python3 compare_doc_counts.py --project <PROJECT> --primary <PRIMARY_DB> --replica <REPLICA_DB> --concurrency 10
    python3 compare_doc_counts.py --project <PROJECT> --primary <PRIMARY_DB> --replica <REPLICA_DB> --skip-collections col1,col2
"""

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from google.cloud import firestore

GREEN = "\033[92m"
RED = "\033[91m"
BOLD = "\033[1m"
DIM = "\033[2m"
RESET = "\033[0m"

META_COLLECTION = "_replicator_metadata"


def count_collection(client: firestore.Client, collection_id: str) -> int:
    """Count documents in a single collection."""
    result = client.collection(collection_id).count().get()
    return result[0][0].value


def main() -> int:
    """Entrypoint."""
    parser = argparse.ArgumentParser(description="Compare document counts between two Firestore databases")
    parser.add_argument("--project", required=True, help="GCP project ID")
    parser.add_argument("--primary", required=True, help="Primary Firestore database name")
    parser.add_argument("--replica", required=True, help="Replica Firestore database name")
    parser.add_argument("--skip-collections", default="", help="Comma-separated collections to exclude from count")
    parser.add_argument("--concurrency", type=int, default=20, help="Max parallel count() queries (default: 20)")
    args = parser.parse_args()

    skip = {META_COLLECTION}
    if args.skip_collections:
        skip.update(c.strip() for c in args.skip_collections.split(",") if c.strip())

    print(f"\n{BOLD}Firestore Document Count Comparison{RESET}")
    print(f"{DIM}Project:     {args.project}{RESET}")
    print(f"{DIM}Primary:     {args.primary}{RESET}")
    print(f"{DIM}Replica:     {args.replica}{RESET}")
    print(f"{DIM}Concurrency: {args.concurrency}{RESET}")
    if len(skip) > 1:
        print(f"{DIM}Skipping:    {', '.join(sorted(skip))}{RESET}")
    print()

    primary_client = firestore.Client(project=args.project, database=args.primary)
    replica_client = firestore.Client(project=args.project, database=args.replica)

    print("  Enumerating collections...", flush=True)
    primary_cols = [c.id for c in primary_client.collections() if c.id not in skip]
    replica_cols = [c.id for c in replica_client.collections() if c.id not in skip]
    all_cols = sorted(set(primary_cols) | set(replica_cols))

    # Submit all count tasks into a bounded pool
    primary_counts: dict[str, int] = {}
    replica_counts: dict[str, int] = {}
    errors: list[str] = []

    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        future_to_key = {}
        for col_id in all_cols:
            if col_id in primary_cols:
                f = pool.submit(count_collection, primary_client, col_id)
                future_to_key[f] = ("primary", col_id)
            if col_id in replica_cols:
                f = pool.submit(count_collection, replica_client, col_id)
                future_to_key[f] = ("replica", col_id)

        done = 0
        total_tasks = len(future_to_key)
        for future in as_completed(future_to_key):
            db_label, col_id = future_to_key[future]
            done += 1
            try:
                count = future.result()
                if db_label == "primary":
                    primary_counts[col_id] = count
                else:
                    replica_counts[col_id] = count
            except Exception as e:
                errors.append(f"{db_label}/{col_id}: {e}")

            if done % 10 == 0 or done == total_tasks:
                print(f"\r  Progress: {done}/{total_tasks}", end="", flush=True)

    print()

    p_total = sum(primary_counts.values())
    r_total = sum(replica_counts.values())

    print()
    print(f"  Primary: {BOLD}{p_total:,}{RESET} documents ({len(primary_cols)} collections)")
    print(f"  Replica: {BOLD}{r_total:,}{RESET} documents ({len(replica_cols)} collections)")
    print()

    if errors:
        print(f"  {RED}Errors ({len(errors)}):{RESET}")
        for err in errors[:10]:
            print(f"    {RED}{err}{RESET}")
        print()

    if p_total == r_total and set(primary_cols) == set(replica_cols):
        print(f"  {GREEN}{BOLD}✓ Counts match.{RESET}")
    else:
        diff = abs(p_total - r_total)
        print(f"  {RED}{BOLD}✗ Mismatch: {diff:,} document difference.{RESET}")

        only_primary = set(primary_cols) - set(replica_cols)
        only_replica = set(replica_cols) - set(primary_cols)
        if only_primary:
            print(f"  {RED}  Only in primary: {', '.join(sorted(only_primary))}{RESET}")
        if only_replica:
            print(f"  {RED}  Only in replica: {', '.join(sorted(only_replica))}{RESET}")

        # Show per-collection diff for mismatched collections
        mismatched = []
        for col_id in all_cols:
            pc = primary_counts.get(col_id, 0)
            rc = replica_counts.get(col_id, 0)
            if pc != rc:
                mismatched.append((col_id, pc, rc))
        if mismatched:
            print(f"\n  {BOLD}Per-collection differences:{RESET}")
            for col_id, pc, rc in sorted(mismatched, key=lambda x: abs(x[1]-x[2]), reverse=True)[:20]:
                indicator = "+" if rc > pc else "-"
                print(f"    {col_id:<40} primary={pc:<8} replica={rc:<8} ({indicator}{abs(rc-pc)})")

        if diff <= 5:
            print(f"\n  {DIM}Small differences (1-5 docs) may be due to real-time writes")
            print(f"  between counting the two databases.{RESET}")

    print()
    return 0 if (p_total == r_total and set(primary_cols) == set(replica_cols)) else 1


if __name__ == "__main__":
    sys.exit(main())
