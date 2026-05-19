"""
End-to-end replication tests.

It assumes credentials are set via GOOGLE_APPLICATION_CREDENTIALS env var
or cached locally via gcloud auth application-default login.

Usage:
    python3 scripts/test_replication.py --project <gcp-project> --primary <primary-db> --replica <replica-db>
"""

import argparse
import sys
import time
import uuid
import base64
from datetime import datetime, timezone
from typing import Callable
from google.cloud import firestore
from google.cloud.firestore_v1._helpers import GeoPoint

COLLECTION: str = "_replication_test"
POLL_INTERVAL: float = 0.5

PROJECT_ID: str = ""
PRIMARY_DB: str = ""
REPLICA_DB: str = ""
TIMEOUT_S: int = 90
primary: firestore.Client | None = None
replica: firestore.Client | None = None

def poll_until(predicate: Callable[[], bool], timeout: int = TIMEOUT_S) -> tuple[bool, float, int]:
    """Poll replica until predicate() is True.

    Args:
        predicate (Callable[[], bool]): The predicate to poll until.
        timeout (int, optional): The timeout in seconds. Defaults to TIMEOUT_S.

    Returns:
        tuple[bool, float, int]: A tuple containing a boolean indicating if the predicate is True, the elapsed time in seconds and the number of polls.
    """
    t0 = time.monotonic()
    deadline = t0 + timeout
    polls = 0
    while time.monotonic() < deadline:
        polls += 1
        result = predicate()
        if result:
            return True, time.monotonic() - t0, polls
        time.sleep(POLL_INTERVAL)
    return False, time.monotonic() - t0, polls

def replica_ref(doc_id: str) -> firestore.DocumentReference:
    """Get a reference to a document in the replica database.

    Args:
        doc_id (str): The ID of the document.
    """
    return replica.collection(COLLECTION).document(doc_id)

def primary_ref(doc_id: str) -> firestore.DocumentReference:
    """Get a reference to a document in the primary database.

    Args:
        doc_id (str): The ID of the document.
    """
    return primary.collection(COLLECTION).document(doc_id)

class TestResult:
    """Accumulates checks and latency measurements for a single test case."""

    def __init__(self, name: str) -> None:
        self.name: str = name
        self.checks: list[tuple[str, bool, str]] = []
        self.latencies: list[tuple[str, float]] = []
        self.elapsed_s: float = 0
        self.polls: int = 0

    def add(self, check_name: str, passed: bool, detail: str = "") -> None:
        """Record a pass/fail check.

        Args:
            check_name (str): The name of the check.
            passed (bool): True if the check passed, False otherwise.
            detail (str, optional): The detail of the check. Defaults to "".
        """
        self.checks.append((check_name, passed, detail))

    def record_latency(self, label: str, seconds: float) -> None:
        """Record a propagation latency measurement.

        Args:
            label (str): The label of the latency source.
            seconds (float): Measurement.
        """
        self.latencies.append((label, seconds))

    @property
    def passed(self) -> bool:
        """True if all checks passed."""
        return all(ok for _, ok, _ in self.checks)


def test_insert() -> tuple[TestResult, str]:
    """INSERT: create a doc with diverse field types and verify full replication."""
    res = TestResult("INSERT")
    doc_id = f"test-insert-{uuid.uuid4().hex[:8]}"

    fixed_ts = datetime(2026, 1, 15, 12, 30, 45, 123456, tzinfo=timezone.utc)
    ref_path = primary.collection(COLLECTION).document("ref-target")
    ref_path_2 = primary.collection(COLLECTION).document("ref-target-2")

    test_data = {
        "string":       "replication insert test",
        "integer":      42,
        "negative_int": -100,
        "large_int":    2**53,
        "float":        3.14,
        "float_neg":    -0.001,
        "boolean_t":    True,
        "boolean_f":    False,
        "null_field":   None,
        "timestamp_server": firestore.SERVER_TIMESTAMP,
        "timestamp_fixed":  fixed_ts,
        "geopoint":     GeoPoint(28.6139, 77.2090),
        "reference":    ref_path,
        "ref_in_map":   {"inner_ref": ref_path, "label": "nested"},
        "ref_in_array": [ref_path, ref_path_2],
        "ref_deep":     {"l1": {"l2": {"deep_ref": ref_path_2}}},
        "bytes_field":  b"\x00\x01\x02\xff\xfe\xfd",
        "array_mixed":  ["text", 123, True, None],
        "array_nested": [{"a": 1}, {"b": 2}],
        "map_simple":   {"key": "value", "num": 7},
        "map_deep":     {"l1": {"l2": {"l3": "deep"}}},
    }

    primary_ref(doc_id).set(test_data)

    def check():
        snap = replica_ref(doc_id).get()
        return snap.exists

    ok, elapsed, polls = poll_until(check)
    res.elapsed_s = elapsed
    res.polls = polls

    if not ok:
        res.add("doc_appeared", False, f"timed out after {TIMEOUT_S}s")
        return res, doc_id

    res.add("doc_appeared", True, f"{elapsed:.2f}s / {polls} polls")
    res.record_latency("insert", elapsed)

    data = replica_ref(doc_id).get().to_dict()

    field_checks = [
        ("string",          data.get("string") == "replication insert test"),
        ("integer",         data.get("integer") == 42),
        ("negative_int",    data.get("negative_int") == -100),
        ("large_int",       data.get("large_int") == 2**53),
        ("float",           data.get("float") == 3.14),
        ("float_neg",       data.get("float_neg") == -0.001),
        ("boolean_true",    data.get("boolean_t") is True),
        ("boolean_false",   data.get("boolean_f") is False),
        ("null",            "null_field" in data and data["null_field"] is None),
        ("timestamp_server", data.get("timestamp_server") is not None),
        ("timestamp_fixed", data.get("timestamp_fixed") == fixed_ts),
        ("geopoint",        getattr(data.get("geopoint"), "latitude", None) == 28.6139
                            and getattr(data.get("geopoint"), "longitude", None) == 77.2090),
        ("reference",       hasattr(data.get("reference"), "path")),
        ("ref_in_map",      hasattr(data.get("ref_in_map", {}).get("inner_ref"), "path")
                            and data["ref_in_map"].get("label") == "nested"),
        ("ref_in_array",    len(data.get("ref_in_array", [])) == 2
                            and hasattr(data["ref_in_array"][0], "path")
                            and hasattr(data["ref_in_array"][1], "path")),
        ("ref_deep",        hasattr(data.get("ref_deep", {}).get("l1", {}).get("l2", {}).get("deep_ref"), "path")),
        ("bytes",           data.get("bytes_field") == b"\x00\x01\x02\xff\xfe\xfd"),
        ("array_mixed",     data.get("array_mixed") == ["text", 123, True, None]),
        ("array_nested",    data.get("array_nested") == [{"a": 1}, {"b": 2}]),
        ("map_simple",      data.get("map_simple") == {"key": "value", "num": 7}),
        ("map_deep",        data.get("map_deep", {}).get("l1", {}).get("l2", {}).get("l3") == "deep"),
    ]
    for name, ok in field_checks:
        res.add(name, ok, f"actual={data.get(name, '(missing)')}" if not ok else "")

    return res, doc_id


def test_update() -> tuple[TestResult, str]:
    """UPDATE: create a doc, then patch specific fields and verify."""
    res = TestResult("UPDATE")
    doc_id = f"test-update-{uuid.uuid4().hex[:8]}"

    primary_ref(doc_id).set({"version": 1, "status": "created", "keep_me": "unchanged"})

    def check_v1():
        snap = replica_ref(doc_id).get()
        return snap.exists and snap.to_dict().get("version") == 1

    ok, elapsed, polls = poll_until(check_v1)
    if not ok:
        res.add("v1_appeared", False, f"initial doc never replicated ({TIMEOUT_S}s)")
        return res, doc_id
    res.add("v1_appeared", True, f"{elapsed:.2f}s")
    res.record_latency("insert (setup)", elapsed)

    primary_ref(doc_id).update({"version": 2, "status": "updated", "new_field": "added"})

    def check_v2():
        snap = replica_ref(doc_id).get()
        return snap.exists and snap.to_dict().get("version") == 2

    ok, elapsed, polls = poll_until(check_v2)
    res.elapsed_s = elapsed
    res.polls = polls

    if not ok:
        res.add("v2_appeared", False, f"update never replicated ({TIMEOUT_S}s)")
        return res, doc_id
    res.add("v2_appeared", True, f"{elapsed:.2f}s")
    res.record_latency("update", elapsed)

    data = replica_ref(doc_id).get().to_dict()
    res.add("version_updated", data.get("version") == 2)
    res.add("status_updated",  data.get("status") == "updated")
    res.add("new_field_added", data.get("new_field") == "added")
    res.add("untouched_field", data.get("keep_me") == "unchanged")

    return res, doc_id


def test_delete() -> tuple[TestResult, str]:
    """DELETE: create a doc, wait for replication, delete, verify removal."""
    res = TestResult("DELETE")
    doc_id = f"test-delete-{uuid.uuid4().hex[:8]}"

    primary_ref(doc_id).set({"purpose": "to be deleted"})

    def check_exists():
        return replica_ref(doc_id).get().exists

    ok, elapsed, _ = poll_until(check_exists)
    if not ok:
        res.add("setup_replicated", False, f"doc never appeared for deletion test ({TIMEOUT_S}s)")
        return res, doc_id
    res.add("setup_replicated", True, f"{elapsed:.2f}s")
    res.record_latency("insert (setup)", elapsed)

    primary_ref(doc_id).delete()

    def check_gone():
        return not replica_ref(doc_id).get().exists

    ok, elapsed, polls = poll_until(check_gone)
    res.elapsed_s = elapsed
    res.polls = polls

    if not ok:
        res.add("doc_deleted", False, f"doc still exists after {TIMEOUT_S}s")
    else:
        res.add("doc_deleted", True, f"{elapsed:.2f}s")
        res.record_latency("delete", elapsed)

    return res, doc_id


def test_subcollection_insert() -> tuple[TestResult, str]:
    """SUBCOLLECTION INSERT: create a 3-level deep subcollection doc, verify it replicates."""
    res = TestResult("SUBCOLLECTION INSERT (3 levels)")
    parent_id = f"test-sub-parent-{uuid.uuid4().hex[:8]}"
    child_id  = f"test-sub-child-{uuid.uuid4().hex[:8]}"
    grandchild_id = f"test-sub-grandchild-{uuid.uuid4().hex[:8]}"

    primary.collection(COLLECTION).document(parent_id).set({"type": "parent"})

    child_ref_primary = (
        primary.collection(COLLECTION).document(parent_id)
        .collection("items").document(child_id)
    )
    grandchild_ref_primary = (
        child_ref_primary.collection("details").document(grandchild_id)
    )
    grandchild_ref_replica = (
        replica.collection(COLLECTION).document(parent_id)
        .collection("items").document(child_id)
        .collection("details").document(grandchild_id)
    )

    child_ref_primary.set({"type": "child", "value": 99})
    grandchild_ref_primary.set({"type": "grandchild", "depth": 3, "nested": {"flag": True}})

    def check_grandchild():
        snap = grandchild_ref_replica.get()
        return snap.exists and snap.to_dict().get("depth") == 3

    ok, elapsed, polls = poll_until(check_grandchild)
    res.elapsed_s = elapsed
    res.polls = polls

    if not ok:
        res.add("grandchild_replicated", False, f"3-level deep doc never replicated ({TIMEOUT_S}s)")
        return res, parent_id

    res.add("grandchild_replicated", True, f"{elapsed:.2f}s")
    res.record_latency("subcol insert (3 levels)", elapsed)

    data = grandchild_ref_replica.get().to_dict()
    res.add("depth_value", data.get("depth") == 3)
    res.add("type_value", data.get("type") == "grandchild")
    res.add("nested_flag", data.get("nested", {}).get("flag") is True)

    return res, parent_id


def test_subcollection_update() -> tuple[TestResult, str]:
    """SUBCOLLECTION UPDATE: create parent + child, update child, verify update replicates."""
    res = TestResult("SUBCOLLECTION UPDATE")
    parent_id = f"test-subup-parent-{uuid.uuid4().hex[:8]}"
    child_id  = f"test-subup-child-{uuid.uuid4().hex[:8]}"

    primary.collection(COLLECTION).document(parent_id).set({"type": "parent"})
    child_ref = primary.collection(COLLECTION).document(parent_id).collection("items").document(child_id)
    child_ref.set({"version": 1, "status": "created"})

    replica_child = replica.collection(COLLECTION).document(parent_id).collection("items").document(child_id)

    def check_v1():
        snap = replica_child.get()
        return snap.exists and snap.to_dict().get("version") == 1

    ok, elapsed, _ = poll_until(check_v1)
    if not ok:
        res.add("v1_replicated", False, f"initial subcol doc never replicated ({TIMEOUT_S}s)")
        return res, parent_id
    res.add("v1_replicated", True, f"{elapsed:.2f}s")
    res.record_latency("subcol insert (setup)", elapsed)

    child_ref.update({"version": 2, "status": "updated"})

    def check_v2():
        snap = replica_child.get()
        return snap.exists and snap.to_dict().get("version") == 2

    ok, elapsed, polls = poll_until(check_v2)
    res.elapsed_s = elapsed
    res.polls = polls

    if not ok:
        res.add("v2_replicated", False, f"subcol update never replicated ({TIMEOUT_S}s)")
        return res, parent_id

    res.add("v2_replicated", True, f"{elapsed:.2f}s")
    res.record_latency("subcol update", elapsed)

    data = replica_child.get().to_dict()
    res.add("version_updated", data.get("version") == 2)
    res.add("status_updated", data.get("status") == "updated")

    return res, parent_id


def test_subcollection_parent_delete() -> tuple[TestResult, str]:
    """SUBCOLLECTION PARENT DELETE: delete parent doc, verify subcollection doc survives."""
    res = TestResult("SUBCOLLECTION PARENT DELETE")
    parent_id = f"test-subdel-parent-{uuid.uuid4().hex[:8]}"
    child_id  = f"test-subdel-child-{uuid.uuid4().hex[:8]}"

    primary.collection(COLLECTION).document(parent_id).set({"type": "parent"})
    primary.collection(COLLECTION).document(parent_id).collection("items").document(child_id).set(
        {"type": "child", "must_survive": True}
    )

    replica_parent = replica.collection(COLLECTION).document(parent_id)
    replica_child  = replica.collection(COLLECTION).document(parent_id).collection("items").document(child_id)

    def check_both():
        return replica_parent.get().exists and replica_child.get().exists

    ok, elapsed, _ = poll_until(check_both)
    if not ok:
        res.add("setup_replicated", False, f"parent+child never both replicated ({TIMEOUT_S}s)")
        return res, parent_id
    res.add("setup_replicated", True, f"{elapsed:.2f}s")

    primary.collection(COLLECTION).document(parent_id).delete()

    def check_parent_gone():
        return not replica_parent.get().exists

    ok, elapsed, polls = poll_until(check_parent_gone)
    res.elapsed_s = elapsed
    res.polls = polls

    if not ok:
        res.add("parent_deleted", False, f"parent doc still exists after {TIMEOUT_S}s")
        return res, parent_id
    res.add("parent_deleted", True, f"{elapsed:.2f}s")
    res.record_latency("parent delete", elapsed)

    child_snap = replica_child.get()
    res.add("child_survives", child_snap.exists, "subcollection doc must NOT be deleted when parent is deleted")
    if child_snap.exists:
        res.add("child_data_intact", child_snap.to_dict().get("must_survive") is True)

    return res, parent_id


def test_empty_document() -> tuple[TestResult, str]:
    """EMPTY DOC: create a document with no fields and verify it replicates."""
    res = TestResult("EMPTY DOCUMENT")
    doc_id = f"test-empty-{uuid.uuid4().hex[:8]}"

    primary_ref(doc_id).set({})

    def check():
        snap = replica_ref(doc_id).get()
        return snap.exists

    ok, elapsed, polls = poll_until(check)
    res.elapsed_s = elapsed
    res.polls = polls

    if not ok:
        res.add("doc_appeared", False, f"timed out after {TIMEOUT_S}s")
        return res, doc_id

    res.add("doc_appeared", True, f"{elapsed:.2f}s")
    res.record_latency("empty doc insert", elapsed)

    data = replica_ref(doc_id).get().to_dict()
    res.add("empty_fields", data == {}, f"expected empty dict, got {data}")

    return res, doc_id


def test_field_deletion() -> tuple[TestResult, str]:
    """FIELD DELETE: create a doc, then remove a field with DELETE_FIELD sentinel, verify removal."""
    res = TestResult("FIELD DELETION")
    doc_id = f"test-fielddel-{uuid.uuid4().hex[:8]}"

    primary_ref(doc_id).set({"keep": "alive", "remove_me": "goodbye", "also_remove": [1, 2, 3]})

    def check_created():
        snap = replica_ref(doc_id).get()
        return snap.exists and snap.to_dict().get("remove_me") == "goodbye"

    ok, elapsed, _ = poll_until(check_created)
    if not ok:
        res.add("setup_replicated", False, f"initial doc never replicated ({TIMEOUT_S}s)")
        return res, doc_id
    res.add("setup_replicated", True, f"{elapsed:.2f}s")

    primary_ref(doc_id).update({
        "remove_me": firestore.DELETE_FIELD,
        "also_remove": firestore.DELETE_FIELD,
    })

    def check_removed():
        snap = replica_ref(doc_id).get()
        if not snap.exists:
            return False
        d = snap.to_dict()
        return "remove_me" not in d and "also_remove" not in d

    ok, elapsed, polls = poll_until(check_removed)
    res.elapsed_s = elapsed
    res.polls = polls

    if not ok:
        res.add("fields_removed", False, f"fields still present after {TIMEOUT_S}s")
        return res, doc_id

    res.add("fields_removed", True, f"{elapsed:.2f}s")
    res.record_latency("field deletion", elapsed)

    data = replica_ref(doc_id).get().to_dict()
    res.add("kept_field_intact", data.get("keep") == "alive")
    res.add("remove_me_gone", "remove_me" not in data)
    res.add("also_remove_gone", "also_remove" not in data)

    return res, doc_id


def test_special_chars_doc_id() -> tuple[TestResult, str]:
    """SPECIAL CHARS: create docs with unicode/special characters in IDs, verify replication."""
    res = TestResult("SPECIAL CHARS DOC ID")
    suffix = uuid.uuid4().hex[:6]

    special_ids = [
        f"dots.in.id-{suffix}",
        f"spaces in id-{suffix}",
        f"unicode-émojis-🔥-{suffix}",
        f"cjk-测试-{suffix}",
        f"parens-(test)-{suffix}",
    ]

    for doc_id in special_ids:
        primary_ref(doc_id).set({"id_test": doc_id})

    def check_all():
        for doc_id in special_ids:
            snap = replica_ref(doc_id).get()
            if not snap.exists or snap.to_dict().get("id_test") != doc_id:
                return False
        return True

    ok, elapsed, polls = poll_until(check_all)
    res.elapsed_s = elapsed
    res.polls = polls

    if not ok:
        res.add("all_appeared", False, f"not all docs replicated ({TIMEOUT_S}s)")
        for doc_id in special_ids:
            snap = replica_ref(doc_id).get()
            appeared = snap.exists and snap.to_dict().get("id_test") == doc_id
            res.add(f"  {doc_id[:30]}", appeared)
        return res, special_ids[0]

    res.add("all_appeared", True, f"{elapsed:.2f}s ({len(special_ids)} docs)")
    res.record_latency("special chars", elapsed)

    for doc_id in special_ids:
        data = replica_ref(doc_id).get().to_dict()
        res.add(f"{doc_id[:30]}", data.get("id_test") == doc_id)

    return res, special_ids[0]


def test_transaction_batch() -> tuple[TestResult, str]:
    """TRANSACTION: batch multiple operations in one transaction, verify all share the same commit timestamp."""
    res = TestResult("TRANSACTION BATCH")
    batch_id = uuid.uuid4().hex[:8]

    doc_create_1 = f"test-txn-create1-{batch_id}"
    doc_create_2 = f"test-txn-create2-{batch_id}"
    doc_update   = f"test-txn-update-{batch_id}"
    doc_delete   = f"test-txn-delete-{batch_id}"

    # Setup: create docs that will be updated/deleted in the transaction
    primary_ref(doc_update).set({"version": 1, "status": "pre-txn"})
    primary_ref(doc_delete).set({"purpose": "will be deleted in txn"})

    def check_setup():
        return (
            replica_ref(doc_update).get().exists
            and replica_ref(doc_delete).get().exists
        )

    ok, elapsed, _ = poll_until(check_setup)
    if not ok:
        res.add("setup_replicated", False, f"setup docs never replicated ({TIMEOUT_S}s)")
        return res, doc_create_1
    res.add("setup_replicated", True, f"{elapsed:.2f}s")

    # Execute a single transaction with mixed operations
    txn = primary.transaction()

    @firestore.transactional
    def _run_batch(txn):
        txn.set(primary.collection(COLLECTION).document(doc_create_1), {
            "type": "created_in_txn", "batch": batch_id, "index": 1
        })
        txn.set(primary.collection(COLLECTION).document(doc_create_2), {
            "type": "created_in_txn", "batch": batch_id, "index": 2
        })
        txn.update(primary.collection(COLLECTION).document(doc_update), {
            "version": 2, "status": "updated_in_txn"
        })
        txn.delete(primary.collection(COLLECTION).document(doc_delete))

    _run_batch(txn)

    # Verify all operations replicated (poll for all conditions at once)
    def check_all_replicated():
        s1 = replica_ref(doc_create_1).get()
        s2 = replica_ref(doc_create_2).get()
        s_upd = replica_ref(doc_update).get()
        s_del = replica_ref(doc_delete).get()
        return (
            s1.exists and s1.to_dict().get("index") == 1
            and s2.exists and s2.to_dict().get("index") == 2
            and s_upd.exists and s_upd.to_dict().get("version") == 2
            and not s_del.exists
        )

    ok, elapsed, polls = poll_until(check_all_replicated)
    res.elapsed_s = elapsed
    res.polls = polls
    if not ok:
        res.add("all_replicated", False, f"not all txn operations replicated ({TIMEOUT_S}s)")
        return res, doc_create_1
    res.add("all_replicated", True, f"{elapsed:.2f}s")
    res.record_latency("txn propagation", elapsed)

    # Verify all affected docs share the same latest_ts in _replicator_metadata
    meta_collection = "_replicator_metadata"
    all_doc_paths = [
        f"{COLLECTION}/{doc_create_1}",
        f"{COLLECTION}/{doc_create_2}",
        f"{COLLECTION}/{doc_update}",
        f"{COLLECTION}/{doc_delete}",
    ]

    timestamps = {}
    for doc_path in all_doc_paths:
        meta_id = base64.urlsafe_b64encode(doc_path.encode()).decode()
        meta_snap = replica.collection(meta_collection).document(meta_id).get()
        if meta_snap.exists:
            ts = meta_snap.to_dict().get("latest_ts")
            timestamps[doc_path] = ts
        else:
            timestamps[doc_path] = None

    # Check all timestamps are present
    all_present = all(ts is not None for ts in timestamps.values())
    res.add("all_metadata_present", all_present,
            f"missing: {[p for p, ts in timestamps.items() if ts is None]}" if not all_present else "")

    if all_present:
        unique_ts = set(str(ts) for ts in timestamps.values())
        all_same = len(unique_ts) == 1
        res.add("all_timestamps_match", all_same,
                f"expected 1 unique timestamp, got {len(unique_ts)}: {unique_ts}" if not all_same else
                f"all 4 docs share commit_ts={list(timestamps.values())[0]}")

    return res, doc_create_1


GREEN = "\033[92m"
RED = "\033[91m"
CYAN = "\033[96m"
BOLD = "\033[1m"
RESET = "\033[0m"
DIM = "\033[2m"

def print_summary(results: list[TestResult]) -> int:
    """Print formatted test results and latency stats.

    Args:
        results (list[TestResult]): The list of test results.

    Returns:
        int: The exit code.
    """
    total_checks = 0
    total_passed = 0

    print()
    print(f"{BOLD}{'═' * 64}{RESET}")
    print(f"{BOLD}  FIRESTORE REPLICATION TEST RESULTS{RESET}")
    print(f"{DIM}  primary: {PRIMARY_DB}  →  replica: {REPLICA_DB}{RESET}")
    print(f"{BOLD}{'═' * 64}{RESET}")

    for res in results:
        status = f"{GREEN}✓ PASS{RESET}" if res.passed else f"{RED}✗ FAIL{RESET}"
        timing = f"{DIM}{res.elapsed_s:.2f}s{RESET}" if res.elapsed_s else ""
        print(f"\n  {status}  {BOLD}{res.name}{RESET}  {timing}")
        print(f"  {'─' * 56}")
        for check_name, ok, detail in res.checks:
            total_checks += 1
            if ok:
                total_passed += 1
            icon = f"{GREEN}✓{RESET}" if ok else f"{RED}✗{RESET}"
            detail_str = f"  {DIM}{detail}{RESET}" if detail else ""
            print(f"    {icon} {check_name}{detail_str}")

    all_latencies = []
    for res in results:
        all_latencies.extend(res.latencies)

    if all_latencies:
        print(f"\n  {BOLD}PROPAGATION LATENCY{RESET}")
        print(f"  {'─' * 56}")
        for label, secs in all_latencies:
            bar_len = min(int(secs * 10), 40)
            bar = f"{CYAN}{'█' * bar_len}{RESET}"
            print(f"    {label:<20s} {bar} {secs:.2f}s")
        times = [s for _, s in all_latencies]
        avg = sum(times) / len(times)
        print(f"  {'─' * 56}")
        print(f"    {'avg':<20s}       {BOLD}{avg:.2f}s{RESET}")
        print(f"    {'min':<20s}       {DIM}{min(times):.2f}s{RESET}")
        print(f"    {'max':<20s}       {DIM}{max(times):.2f}s{RESET}")

    print(f"\n{BOLD}{'═' * 64}{RESET}")
    all_pass = total_checks == total_passed
    color = GREEN if all_pass else RED
    print(f"  {color}{BOLD}{total_passed}/{total_checks} checks passed{RESET}")
    if all_pass:
        print(f"  {color}{BOLD}ALL TESTS PASSED{RESET}")
    else:
        print(f"  {color}{BOLD}{total_checks - total_passed} FAILED{RESET}")
    print(f"{BOLD}{'═' * 64}{RESET}")
    print()

    return 0 if all_pass else 1

def main() -> int:
    """Entrypoint.

    Returns:
        int: The exit code.
    """
    global PROJECT_ID, PRIMARY_DB, REPLICA_DB, TIMEOUT_S, primary, replica

    parser = argparse.ArgumentParser(description="End-to-end Firestore replication test")
    parser.add_argument("--project", required=True, help="GCP project ID")
    parser.add_argument("--primary", required=True, help="Primary Firestore database name")
    parser.add_argument("--replica", required=True, help="Replica Firestore database name")
    parser.add_argument("--timeout", type=int, default=90, help="Timeout per operation in seconds")
    args = parser.parse_args()

    PROJECT_ID = args.project
    PRIMARY_DB = args.primary
    REPLICA_DB = args.replica
    TIMEOUT_S  = args.timeout
    primary = firestore.Client(project=PROJECT_ID, database=PRIMARY_DB)
    replica = firestore.Client(project=PROJECT_ID, database=REPLICA_DB)

    print(f"\n{BOLD}Firestore Replication Test{RESET}")
    print(f"{DIM}Project:  {PROJECT_ID}{RESET}")
    print(f"{DIM}Primary:  {PRIMARY_DB}{RESET}")
    print(f"{DIM}Replica:  {REPLICA_DB}{RESET}")
    print(f"{DIM}Timeout:  {TIMEOUT_S}s per operation{RESET}")
    print()

    print("  Preflight checks...", end="", flush=True)
    try:
        primary.collection("_preflight").document("_ping").get()
    except Exception as e:
        print(f"{RED} FAILED{RESET}")
        print(f"\n  {RED}Cannot connect to primary DB '{PRIMARY_DB}': {e}{RESET}")
        return 1
    try:
        replica.collection("_preflight").document("_ping").get()
    except Exception as e:
        print(f"{RED} FAILED{RESET}")
        print(f"\n  {RED}Cannot connect to replica DB '{REPLICA_DB}': {e}{RESET}")
        return 1
    print(f"{GREEN} ok{RESET}")
    print()

    tests = [
        ("INSERT", test_insert),
        ("UPDATE", test_update),
        ("DELETE", test_delete),
        ("EMPTY DOCUMENT", test_empty_document),
        ("FIELD DELETION", test_field_deletion),
        ("SPECIAL CHARS DOC ID", test_special_chars_doc_id),
        ("SUBCOLLECTION INSERT", test_subcollection_insert),
        ("SUBCOLLECTION UPDATE", test_subcollection_update),
        ("SUBCOLLECTION PARENT DELETE", test_subcollection_parent_delete),
        ("TRANSACTION BATCH", test_transaction_batch),
    ]

    results = []
    surviving_ids = []

    for name, fn in tests:
        print(f"  ▸ Running {name}...", end="", flush=True)
        res, doc_id = fn()
        if name not in ("DELETE", "SUBCOLLECTION PARENT DELETE"):
            surviving_ids.append(doc_id)
        results.append(res)
        status = f"{GREEN} ok{RESET}" if res.passed else f"{RED} FAILED{RESET}"
        print(status)

    exit_code = print_summary(results)

    print(f"\n{DIM}  Test documents preserved for manual inspection:{RESET}")
    for doc_id in surviving_ids:
        print(f"    {COLLECTION}/{doc_id}")
    print()

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
