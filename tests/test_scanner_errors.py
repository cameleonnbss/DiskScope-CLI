"""Scanner robustness: unreadable folders, unexpected errors, deep trees,
bounded collectors, progress and error stats.

The rule under test: ONE bad folder (or one surprise exception) must never
stop, hang or crash a scan - and it must be visible in the stats.
"""
from __future__ import annotations

import os
import threading

import pytest

import scanner

POSIX_PERMS = pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
NOT_ROOT = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores chmod")


@POSIX_PERMS
@NOT_ROOT
def test_unreadable_dir_is_counted_not_fatal(tmp_path):
    (tmp_path / "ok").mkdir()
    (tmp_path / "ok" / "f.txt").write_bytes(b"1234")
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "secret.txt").write_bytes(b"x" * 100)
    os.chmod(locked, 0o000)
    try:
        node, stats = scanner.scan_tree(str(tmp_path), "T:")
    finally:
        os.chmod(locked, 0o755)

    assert stats["files"] == 1
    assert stats["bytes"] == 4
    assert stats["errors"] == 1
    assert stats["access_denied"] == 1
    assert any("locked" in s["path"] for s in stats["error_samples"])
    # the unreadable folder is flagged in the tree, and the scan finished
    locked_nodes = [ch for ch in node["children"] if ch["name"] == "locked"]
    assert locked_nodes and locked_nodes[0].get("error") is True


@POSIX_PERMS
@NOT_ROOT
def test_dir_size_reports_errors(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"ab")
    locked = tmp_path / "nope"
    locked.mkdir()
    os.chmod(locked, 0o000)
    stats = scanner.new_error_stats()
    try:
        total, count = scanner.dir_size(str(tmp_path), stats=stats)
    finally:
        os.chmod(locked, 0o755)
    assert total == 2 and count == 1
    assert stats["errors"] == 1 and stats["access_denied"] == 1


@POSIX_PERMS
@NOT_ROOT
def test_top_level_sizes_reports_errors(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "x.bin").write_bytes(b"x")
    locked = tmp_path / "b"
    locked.mkdir()
    os.chmod(locked, 0o000)
    stats = scanner.new_error_stats()
    try:
        rows = scanner.top_level_sizes(str(tmp_path), stats=stats)
    finally:
        os.chmod(locked, 0o755)
    assert {r[0] for r in rows} == {"a", "b"}
    assert stats["errors"] >= 1


def test_surprise_exception_never_hangs(tmp_path, monkeypatch):
    """An unexpected error inside the walk must not leave the scan waiting."""
    for i in range(5):
        d = tmp_path / f"d{i}"
        d.mkdir()
        (d / "f.txt").write_bytes(b"x")

    def boom(_entry):
        raise RuntimeError("surprise")

    monkeypatch.setattr(scanner.safety, "is_reparse_entry", boom)
    out: dict[str, object] = {}

    def run() -> None:
        out["result"] = scanner.scan_tree(str(tmp_path), "T:")

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(20)
    assert not t.is_alive(), "scan_tree hung on an unexpected exception"
    _node, stats = out["result"]  # type: ignore[misc]
    assert stats["errors"] >= 5


def test_deep_tree_is_iterative(tmp_path):
    deep = tmp_path
    for _ in range(260):
        deep = deep / "d"
        deep.mkdir()
    (deep / "end.txt").write_bytes(b"12345")

    node, stats = scanner.scan_tree(str(tmp_path), "T:", max_depth=400)
    assert stats["files"] == 1
    assert stats["bytes"] == 5
    assert node["size"] == 5
    assert stats["dirs"] == 260


def test_scan_tree_returns_workers_and_rate(tmp_path):
    (tmp_path / "f").write_bytes(b"abc")
    _node, stats = scanner.scan_tree(str(tmp_path), "T:")
    assert 1 <= stats["workers"] <= scanner.MAX_WORKERS
    assert stats["files_per_second"] >= 0
    assert stats["cancelled"] is False


def test_progress_sees_final_totals(tmp_path):
    for i in range(20):
        (tmp_path / f"f{i}.bin").write_bytes(b"x" * (i + 1))
    calls: list[tuple[int, int, int, str]] = []
    _node, stats = scanner.scan_tree(
        str(tmp_path), "T:", progress=lambda f, b, e, p: calls.append((f, b, e, p)))
    assert calls, "progress callback was never called"
    assert calls[-1][0] == stats["files"] == 20
    assert calls[-1][1] == stats["bytes"]


def test_collectors_topk_keeps_only_biggest():
    col = scanner.Collectors(big_keep=2, old_min_size=10 ** 9)
    batch = [(f"C:\\f{i}", i, 0.0, ".bin") for i in range(1, 1001)]
    col.add_files(batch, "C:")
    big, old = col.results()
    assert [b["size"] for b in big] == [1000, 999]
    assert old == []


def test_collectors_old_heap_is_bounded():
    col = scanner.Collectors(big_keep=1, old_max=3, old_min_size=100)
    col.add_files([(f"C:\\o{i}", 100 + i, 0.0, ".bin") for i in range(50)], "C:")
    _big, old = col.results()
    assert len(old) == 3
    assert [o["size"] for o in old] == [149, 148, 147]


def test_scan_tree_root_missing(tmp_path):
    node, stats = scanner.scan_tree(str(tmp_path / "does-not-exist"), "T:")
    assert stats["files"] == 0
    assert stats["errors"] == 1
    assert node["size"] == 0
