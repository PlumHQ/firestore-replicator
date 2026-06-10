"""
Copy composite indexes and single-field exemptions from one Firestore database to another.

NOTE: Make sure you have an authenticated gcloud CLI on path.

Usage:
    python3 copy_indexes.py --project <PROJECT> --source-db <SOURCE_DB> --dest-db <DEST_DB>
"""

import argparse
import json
import subprocess
import sys

GREEN = "\033[92m"
RED = "\033[91m"
BOLD = "\033[1m"
DIM = "\033[2m"
RESET = "\033[0m"


def run_gcloud(args: list[str]) -> tuple[int, str, str]:
    """Run a gcloud command.

    Args:
        args (list[str]): The arguments to pass to the gcloud command.

    Returns:
        tuple[int, str, str]: The exit code, stdout, and stderr.
    """
    result = subprocess.run(["gcloud"] + args, capture_output=True, text=True)
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def copy_composite_indexes(project: str, source_db: str, dest_db: str) -> tuple[int, int, int]:
    """Copy composite indexes from source to dest.

    Args:
        project (str): The GCP project ID.
        source_db (str): The source Firestore database name.
        dest_db (str): The destination Firestore database name.

    Returns:
        tuple[int, int, int]: The number of created, skipped, and failed indexes.
    """
    code, out, err = run_gcloud([
        "firestore", "indexes", "composite", "list",
        f"--database={source_db}", f"--project={project}", "--format=json",
    ])
    if code != 0:
        print(f"  {RED}✗ Failed to list indexes: {err}{RESET}")
        return 0, 0, 1

    indexes = json.loads(out) if out else []
    if not indexes:
        print(f"  {DIM}No composite indexes found.{RESET}")
        return 0, 0, 0

    print(f"  {DIM}Found {len(indexes)} composite indexes.{RESET}\n")

    created, skipped, failed = 0, 0, 0
    for idx in indexes:
        name_parts = idx["name"].split("/")
        cg_idx = name_parts.index("collectionGroups")
        collection_group = name_parts[cg_idx + 1]
        query_scope = idx.get("queryScope", "COLLECTION")
        api_scope = idx.get("apiScope", "ANY_API")

        field_args = []
        for field in idx["fields"]:
            name = field["fieldPath"]
            if "order" in field:
                field_args.append(f"field-path={name},order={field['order']}")
            elif "arrayConfig" in field:
                field_args.append(f"field-path={name},array-config={field['arrayConfig']}")
            elif "vectorConfig" in field:
                field_args.append(f"field-path={name},vector-config={json.dumps(field['vectorConfig'])}")

        cmd = [
            "firestore", "indexes", "composite", "create",
            f"--database={dest_db}", f"--project={project}",
            f"--collection-group={collection_group}",
            f"--query-scope={query_scope}", f"--api-scope={api_scope}",
            "--async",
        ]
        for fa in field_args:
            cmd.append(f"--field-config={fa}")

        code, _, err = run_gcloud(cmd)
        if code == 0:
            print(f"  {GREEN}✓{RESET} {collection_group} ({len(field_args)} fields)")
            created += 1
        elif "already exists" in err:
            print(f"  {DIM}- {collection_group} (already exists){RESET}")
            skipped += 1
        else:
            print(f"  {RED}✗ {collection_group}: {err[:80]}{RESET}")
            failed += 1

    return created, skipped, failed


def copy_field_exemptions(project: str, source_db: str, dest_db: str) -> tuple[int, int]:
    """Copy single-field index exemptions from source to dest.

    Args:
        project (str): The GCP project ID.
        source_db (str): The source Firestore database name.
        dest_db (str): The destination Firestore database name.

    Returns:
        tuple[int, int]: The number of applied and failed field exemptions.
    """
    code, out, err = run_gcloud([
        "firestore", "indexes", "fields", "list",
        f"--database={source_db}", f"--project={project}", "--format=json",
    ])
    if code != 0:
        print(f"  {RED}✗ Failed to list field exemptions: {err}{RESET}")
        return 0, 1

    fields = json.loads(out) if out else []
    if not fields:
        print(f"  {DIM}No single-field exemptions found.{RESET}")
        return 0, 0

    print(f"  {DIM}Found {len(fields)} field exemptions.{RESET}\n")

    # Get access token for REST API calls
    token_result = subprocess.run(
        ["gcloud", "auth", "print-access-token"],
        capture_output=True, text=True,
    )
    if token_result.returncode != 0:
        print(f"  {RED}✗ Failed to get access token{RESET}")
        return 0, 1
    token = token_result.stdout.strip()

    applied, failed = 0, 0
    for field in fields:
        name_parts = field["name"].split("/")
        cg_idx = name_parts.index("collectionGroups")
        collection_group = name_parts[cg_idx + 1]
        field_path = "/".join(name_parts[name_parts.index("fields") + 1:])

        if collection_group == "__default__" and field_path == "*":
            print(f"  {DIM}- __default__/* (database-level default, skipped){RESET}")
            continue

        # Build the dest field name
        dest_field_name = f"projects/{project}/databases/{dest_db}/collectionGroups/{collection_group}/fields/{field_path}"

        # Copy indexConfig, stripping state and ancestorField
        index_config = {"indexes": []}
        for ic in field.get("indexConfig", {}).get("indexes", []):
            entry = {"queryScope": ic.get("queryScope", "COLLECTION")}
            cleaned_fields = []
            for f in ic.get("fields", []):
                cf = {"fieldPath": f["fieldPath"]}
                if "order" in f:
                    cf["order"] = f["order"]
                elif "arrayConfig" in f:
                    cf["arrayConfig"] = f["arrayConfig"]
                cleaned_fields.append(cf)
            entry["fields"] = cleaned_fields
            index_config["indexes"].append(entry)

        # HACK: gcloud CLI's --index flag does not support specifying queryScope, hence using Admin REST API.
        body = json.dumps({"indexConfig": index_config})
        url = f"https://firestore.googleapis.com/v1/{dest_field_name}?updateMask=indexConfig"

        result = subprocess.run(
            ["curl", "-s", "-X", "PATCH", url,
             "-H", f"Authorization: Bearer {token}",
             "-H", "Content-Type: application/json",
             "-d", body],
            capture_output=True, text=True,
        )

        response = json.loads(result.stdout) if result.stdout else {}
        if "error" in response:
            print(f"  {RED}✗ {collection_group}/{field_path}: {response['error'].get('message', '')[:80]}{RESET}")
            failed += 1
        else:
            print(f"  {GREEN}✓{RESET} {collection_group}/{field_path}")
            applied += 1

    return applied, failed


def main() -> int:
    """Entrypoint."""
    parser = argparse.ArgumentParser(description="Copy Firestore indexes between databases")
    parser.add_argument("--project", required=True, help="GCP project ID")
    parser.add_argument("--source-db", required=True, help="Source Firestore database name")
    parser.add_argument("--dest-db", required=True, help="Destination Firestore database name")
    args = parser.parse_args()

    print(f"\n{BOLD}Copy Firestore Indexes{RESET}")
    print(f"{DIM}Project:    {args.project}{RESET}")
    print(f"{DIM}Source DB:  {args.source_db}{RESET}")
    print(f"{DIM}Dest DB:    {args.dest_db}{RESET}")
    print()

    print(f"{BOLD}[1/2] Composite indexes{RESET}")
    created, skipped, failed = copy_composite_indexes(args.project, args.source_db, args.dest_db)
    print(f"\n  {DIM}Created: {created}  Skipped: {skipped}  Failed: {failed}{RESET}")
    print()

    print(f"{BOLD}[2/2] Single-field index exemptions{RESET}")
    applied, f_failed = copy_field_exemptions(args.project, args.source_db, args.dest_db)
    print(f"\n  {DIM}Applied: {applied}  Failed: {f_failed}{RESET}")
    print()

    total_failed = failed + f_failed
    if total_failed == 0:
        print(f"{GREEN}{BOLD}Done.{RESET} {DIM}Indexes build asynchronously — monitor in GCP Console > Firestore > Indexes.{RESET}")
    else:
        print(f"{RED}{BOLD}{total_failed} operations failed.{RESET}")

    print()
    return 1 if total_failed > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
