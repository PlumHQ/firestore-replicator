"""
Compare document counts between two Firestore databases, skipping internal collections.

It assumes credentials are set via GOOGLE_APPLICATION_CREDENTIALS env var
or cached locally via gcloud auth application-default login.

Usage:
    python3 compare_doc_counts.py --project <PROJECT> --primary <PRIMARY_DB> --replica <REPLICA_DB>
    python3 compare_doc_counts.py --project <PROJECT> --primary <PRIMARY_DB> --replica <REPLICA_DB> --skip-collections col1,col2
"""

import argparse
import sys
from google.cloud import firestore

GREEN = "\033[92m"
RED = "\033[91m"
BOLD = "\033[1m"
DIM = "\033[2m"
RESET = "\033[0m"

META_COLLECTION = "_replicator_metadata"


def count_all(project: str, db_name: str, skip: set[str]) -> tuple[int, int]:
    """Count documents across all top-level collections, skipping excluded ones.

    Args:
        project (str): The GCP project ID.
        db_name (str): The Firestore database name.
        skip (set[str]): The collections to skip.

    Returns:
        tuple[int, int]: The total number of documents and the number of collections.
    """
    db = firestore.Client(project=project, database=db_name)
    total = 0
    col_count = 0
    for c in db.collections():
        if c.id in skip:
            continue
        result = c.count().get()
        total += result[0][0].value
        col_count += 1
    return total, col_count


def main() -> int:
    """Entrypoint."""
    parser = argparse.ArgumentParser(description="Compare document counts between two Firestore databases")
    parser.add_argument("--project", required=True, help="GCP project ID")
    parser.add_argument("--primary", required=True, help="Primary Firestore database name")
    parser.add_argument("--replica", required=True, help="Replica Firestore database name")
    parser.add_argument("--skip-collections", default="", help="Comma-separated collections to exclude from count")
    args = parser.parse_args()

    skip = {META_COLLECTION}
    if args.skip_collections:
        skip.update(c.strip() for c in args.skip_collections.split(",") if c.strip())

    print(f"\n{BOLD}Firestore Document Count Comparison{RESET}")
    print(f"{DIM}Project:  {args.project}{RESET}")
    print(f"{DIM}Primary:  {args.primary}{RESET}")
    print(f"{DIM}Replica:  {args.replica}{RESET}")
    if len(skip) > 1:
        print(f"{DIM}Skipping: {', '.join(sorted(skip))}{RESET}")
    print()

    print("  Counting primary...", end="", flush=True)
    p_total, p_cols = count_all(args.project, args.primary, skip)
    print(f" {p_cols} collections")

    print("  Counting replica...", end="", flush=True)
    r_total, r_cols = count_all(args.project, args.replica, skip)
    print(f" {r_cols} collections")

    print()
    print(f"  Primary: {BOLD}{p_total:,}{RESET} documents")
    print(f"  Replica: {BOLD}{r_total:,}{RESET} documents")
    print()

    if p_total == r_total and p_cols == r_cols:
        print(f"  {GREEN}{BOLD}✓ Counts match.{RESET}")
    else:
        diff = abs(p_total - r_total)
        print(f"  {RED}{BOLD}✗ Mismatch: {diff:,} document difference.{RESET}")
        if p_cols != r_cols:
            print(f"  {RED}  Collection count differs: primary={p_cols}, replica={r_cols}{RESET}")
        if diff <= 5:
            print(f"  {DIM}Small differences (1-5 docs) are expected due to real-time writes")
            print(f"  between counting the two databases. Try again later.{RESET}")

    print()
    return 0 if (p_total == r_total and p_cols == r_cols) else 1


if __name__ == "__main__":
    sys.exit(main())
