"""DiskScope CLI - scanner.py

Real recursive disk scanner.

Design notes:
  * os.scandir() everywhere, follow_symlinks=False  -> junction/symlink safe
  * ONE bounded worker pool fed by a shared directory queue: no future per
    directory (a million-directory disk used to allocate a million futures),
    no nested submission, no recursive walk that can exhaust the stack
  * bounded-memory collectors for big files and old-file candidates
    (min-heap top-K: a file below the current threshold costs no dict)
  * every unreadable directory is counted, sampled and flagged on its node -
    the scan never stops and never hangs on an access error
  * cooperative cancellation through a threading.Event (Ctrl+C safe)
  * progress callback (files, bytes, errors, current_path) for the UI
"""
from __future__ import annotations

import errno
import heapq
import itertools
import os
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

_CPU_COUNT = max(2, min(8, (os.cpu_count() or 4)))

import safety

ProgressCb = Callable[[int, int, int, str], None]

DEFAULT_DEPTH = 32      # deep enough for virtually every real tree
QUICK_DEPTH = 2
DETAIL_DEPTH = 8
MAX_NODES = 400_000     # hard cap of directory nodes kept in memory
MAX_WORKERS = 16        # bounded: more threads mostly add contention
ERROR_SAMPLES = 40      # kept per scan, enough to explain a report


def _new_node(name: str, path: str) -> dict[str, Any]:
    return {"name": name, "path": path, "size": 0, "files": 0,
            "dirs": 0, "mtime": 0.0, "children": []}


# --------------------------------------------------------------------------- #
#  Error bookkeeping (shared shape for scan_tree / dir_size)
# --------------------------------------------------------------------------- #
def new_error_stats() -> dict[str, Any]:
    """The error counters every scan helper fills."""
    return {"errors": 0, "access_denied": 0, "error_samples": []}


def _is_permission(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    return getattr(exc, "errno", None) in (errno.EACCES, errno.EPERM)


def _err_text(exc: BaseException) -> str:
    reason = getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
    return f"{type(exc).__name__}: {reason}"


def note_error(stats: dict[str, Any], path: str, exc: BaseException) -> None:
    """Count an unreadable path; keep a bounded sample for the report."""
    stats["errors"] = stats.get("errors", 0) + 1
    if _is_permission(exc):
        stats["access_denied"] = stats.get("access_denied", 0) + 1
    samples = stats.setdefault("error_samples", [])
    if len(samples) < ERROR_SAMPLES:
        samples.append({"path": path, "error": _err_text(exc)})


def _scandir_entries(path: str) -> list[os.DirEntry]:
    """List one directory, with ONE retry for transient Windows locks.

    Defender, the indexer or Steam can make an existing folder briefly
    unlistable; a single short retry recovers those without a meaningful
    cost. Permission errors are not retried: they are permanent.
    """
    try:
        with os.scandir(path) as it:
            return list(it)
    except OSError as exc:
        if _is_permission(exc):
            raise
        time.sleep(0.02)
        with os.scandir(path) as it:
            return list(it)


# --------------------------------------------------------------------------- #
#  Bounded collectors for big / old files
# --------------------------------------------------------------------------- #
class _TopK:
    """Bounded top-K by size, as a min-heap. O(log K) per kept candidate."""

    __slots__ = ("limit", "_heap", "_seq")

    def __init__(self, limit: int):
        self.limit = max(0, limit)
        self._heap: list[tuple[int, int, dict[str, Any]]] = []
        self._seq = itertools.count()

    @property
    def threshold(self) -> int:
        """Current smallest kept size, or -1 when the heap is not full."""
        if len(self._heap) < self.limit:
            return -1
        return self._heap[0][0]

    @property
    def full(self) -> bool:
        return len(self._heap) >= self.limit

    def push(self, rec: dict[str, Any]) -> None:
        if self.limit <= 0:
            return
        size = rec.get("size", 0)
        if len(self._heap) < self.limit:
            heapq.heappush(self._heap, (size, next(self._seq), rec))
        elif size > self._heap[0][0]:
            heapq.heapreplace(self._heap, (size, next(self._seq), rec))

    def sorted_desc(self) -> list[dict[str, Any]]:
        return [rec for _s, _i, rec in sorted(self._heap,
                                              key=lambda t: (-t[0], t[1]))]


class Collectors:
    """Accumulates candidate files with bounded memory usage."""

    def __init__(self, big_keep: int = 500, old_min_size: int = 1024 * 1024,
                 old_max: int = 30_000):
        self.big_keep = big_keep
        self.old_min_size = old_min_size
        self.old_max = old_max
        self._big = _TopK(big_keep)
        self._old = _TopK(old_max)
        self.lock = threading.Lock()

    def add_files(self, batch: list[tuple[str, int, float, str]],
                  drive: str) -> None:
        """Add many (path, size, mtime, ext) files under one lock.

        Batching per directory keeps the number of lock acquisitions at
        one-per-directory instead of one-per-file. Files that cannot enter
        either top-K are dropped before any dict is built, which is what
        keeps a multi-million-file scan cheap.
        """
        if not batch:
            return
        with self.lock:
            big_floor = self._big.threshold
            have_big_room = not self._big.full
            for path, size, mtime, ext in batch:
                big_candidate = have_big_room or size > big_floor
                old_candidate = size >= self.old_min_size
                if not (big_candidate or old_candidate):
                    continue
                rec = {"path": path, "size": size, "mtime": mtime,
                       "ext": (ext or "").lower(), "drive": drive}
                if big_candidate:
                    self._big.push(rec)
                    big_floor = self._big.threshold
                    have_big_room = not self._big.full
                if old_candidate:
                    self._old.push(rec)

    def add_file(self, path: str, size: int, mtime: float, ext: str,
                 drive: str) -> None:
        self.add_files([(path, size, mtime, ext)], drive)

    def results(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        with self.lock:
            big = self._big.sorted_desc()[:self.big_keep]
            old = self._old.sorted_desc()
            return big, old


# --------------------------------------------------------------------------- #
#  Parallel tree scan
# --------------------------------------------------------------------------- #
class _Ctx:
    __slots__ = ("drive", "max_depth", "collectors", "stop", "cond", "tasks",
                 "pending", "done", "files", "bytes", "dirs", "errors",
                 "access_denied", "error_samples", "last_path", "reported",
                 "reported_at")

    def __init__(self, drive: str, max_depth: int, collectors: Collectors,
                 stop: threading.Event):
        self.drive = drive
        self.max_depth = max_depth
        self.collectors = collectors
        self.stop = stop
        self.cond = threading.Condition()
        self.tasks: deque[tuple[dict[str, Any], int]] = deque()
        self.pending = 1
        self.done = threading.Event()
        self.files = 0
        self.bytes = 0
        self.dirs = 0
        self.errors = 0
        self.access_denied = 0
        self.error_samples: list[dict[str, str]] = []
        self.last_path = ""
        self.reported = 0
        self.reported_at = 0.0

    # -- task queue ------------------------------------------------------- #
    def push_children(self, children: list[tuple[dict[str, Any], int]]) -> None:
        if not children:
            return
        with self.cond:
            self.pending += len(children)
            self.tasks.extend(children)
            self.cond.notify_all()

    def next_task(self) -> tuple[dict[str, Any], int] | None:
        with self.cond:
            while True:
                if self.stop.is_set():
                    return None
                if self.tasks:
                    return self.tasks.popleft()
                if self.pending <= 0:
                    return None
                self.cond.wait(0.05)

    def finish_task(self) -> None:
        with self.cond:
            self.pending -= 1
            if self.pending <= 0:
                self.done.set()
                self.cond.notify_all()

    def note_error(self, path: str, exc: BaseException) -> None:
        with self.cond:
            self.errors += 1
            if _is_permission(exc):
                self.access_denied += 1
            if len(self.error_samples) < ERROR_SAMPLES:
                self.error_samples.append({"path": path,
                                           "error": _err_text(exc)})

    def snapshot(self) -> dict[str, Any]:
        with self.cond:
            return {
                "files": self.files, "bytes": self.bytes, "dirs": self.dirs,
                "errors": self.errors, "access_denied": self.access_denied,
                "error_samples": list(self.error_samples),
                "path": self.last_path,
            }


def _scan_dir(ctx: _Ctx, node: dict[str, Any], depth: int) -> None:
    """Scan ONE directory: its files, then queue its subdirectories."""
    path = node["path"]
    try:
        entries = _scandir_entries(path)
    except OSError as exc:
        ctx.note_error(path, exc)
        node["error"] = True
        return
    except Exception as exc:  # noqa: BLE001 - a surprise must not kill the scan
        ctx.note_error(path, exc)
        node["error"] = True
        return

    to_submit: list[tuple[dict[str, Any], int]] = []
    batch: list[tuple[str, int, float, str]] = []
    local_bytes = 0
    local_files = 0
    local_mtime = node["mtime"]
    file_error: BaseException | None = None
    file_errors = 0
    for e in entries:
        if ctx.stop.is_set():
            break
        name = e.name
        try:
            if e.is_symlink():
                continue
            # junctions (ex: Local Settings -> AppData\Local) are NOT
            # symlinks: without this check the same file is counted twice
            if safety.is_reparse_entry(e):
                continue
            if e.is_file(follow_symlinks=False):
                st = e.stat(follow_symlinks=False)
                size = st.st_size
                mtime = st.st_mtime
                local_files += 1
                local_bytes += size
                if mtime > local_mtime:
                    local_mtime = mtime
                batch.append((e.path, size, mtime, os.path.splitext(name)[1]))
            elif e.is_dir(follow_symlinks=False):
                if safety.should_skip_dir(name):
                    continue
                to_submit.append((_new_node(name, e.path), depth + 1))
        except FileNotFoundError:
            # A file that vanished mid-scan (temp file, download in progress)
            # is normal and is not an access error: do not count it.
            continue
        except Exception as exc:  # noqa: BLE001 - one weird entry must not
            # abort the rest of the folder (broken junction, bad stat, ...).
            file_errors += 1
            if file_error is None:
                file_error = exc

    with ctx.cond:
        ctx.files += local_files
        ctx.bytes += local_bytes
        ctx.errors += file_errors
        node["size"] += local_bytes
        node["files"] += local_files
        node["mtime"] = local_mtime
        ctx.last_path = path
    if file_error is not None:
        with ctx.cond:
            if len(ctx.error_samples) < ERROR_SAMPLES:
                ctx.error_samples.append({"path": path, "error": _err_text(file_error)})
    if batch:
        ctx.collectors.add_files(batch, ctx.drive)

    if depth < ctx.max_depth and not ctx.stop.is_set():
        if to_submit:
            with ctx.cond:
                if ctx.dirs >= MAX_NODES:
                    to_submit = []
                else:
                    ctx.dirs += len(to_submit)
                    node["children"] = [ch for ch, _d in to_submit]
        ctx.push_children(to_submit)


def _work_loop(ctx: _Ctx) -> None:
    while True:
        task = ctx.next_task()
        if task is None:
            return
        node, depth = task
        try:
            _scan_dir(ctx, node, depth)
        except Exception as exc:  # noqa: BLE001 - never lose a worker silently
            ctx.note_error(node.get("path", "?"), exc)
            node["error"] = True
        finally:
            ctx.finish_task()


def _aggregate(node: dict[str, Any]) -> tuple[int, int, int, float]:
    """Post-order roll-up, iterative: deep trees cannot hit the recursion limit."""
    order: list[dict[str, Any]] = []
    stack = [node]
    while stack:
        n = stack.pop()
        order.append(n)
        stack.extend(n.get("children") or ())
    for n in reversed(order):
        size, files, dirs, mtime = n["size"], n["files"], 0, n["mtime"]
        for ch in n.get("children") or ():
            size += ch.get("size", 0)
            files += ch.get("files", 0)
            dirs += ch.get("dirs", 0) + 1
            mtime = max(mtime, ch.get("mtime", 0.0))
        n["size"], n["files"], n["dirs"], n["mtime"] = size, files, dirs, mtime
    return node["size"], node["files"], node["dirs"], node["mtime"]


def _sort_children(node: dict[str, Any]) -> None:
    stack = [node]
    while stack:
        n = stack.pop()
        kids = n.get("children")
        if kids:
            kids.sort(key=lambda c: c.get("size", 0), reverse=True)
            stack.extend(kids)


def scan_tree(root: str, drive: str, *, max_depth: int = DEFAULT_DEPTH,
              progress: ProgressCb | None = None,
              collectors: Collectors | None = None,
              stop: threading.Event | None = None,
              max_workers: int | None = None
              ) -> tuple[dict[str, Any], dict[str, Any]]:
    """Recursively scan `root`. Returns (tree_node, stats).

    Never raises for an unreadable tree: the folder is counted in
    stats["errors"], listed in stats["error_samples"], flagged with
    node["error"] = True, and the scan continues.
    """
    stop = stop or threading.Event()
    collectors = collectors or Collectors()
    workers = max(1, min(MAX_WORKERS, max_workers or MAX_WORKERS))
    root = os.path.abspath(root)
    root_node = _new_node(os.path.basename(root.rstrip("\\/")) or root, root)
    ctx = _Ctx(drive, max_depth, collectors, stop)
    ctx.tasks.append((root_node, 0))
    t0 = time.monotonic()

    threads = [threading.Thread(target=_work_loop, args=(ctx,),
                                name=f"ds-scan-{i}", daemon=True)
               for i in range(workers)]
    for t in threads:
        t.start()
    last_tick = t0
    try:
        while not ctx.done.wait(0.15):
            now = time.monotonic()
            if progress is not None and (ctx.files - ctx.reported >= 512
                                         or now - last_tick >= 0.5):
                last_tick = now
                ctx.reported = ctx.files
                try:
                    progress(ctx.files, ctx.bytes, ctx.errors, ctx.last_path)
                except Exception:  # noqa: BLE001 - a broken UI cannot stop a scan
                    pass
            if stop.is_set():
                break
    finally:
        for t in threads:
            t.join(timeout=10.0)
    duration = time.monotonic() - t0
    if progress is not None and not stop.is_set():
        try:
            progress(ctx.files, ctx.bytes, ctx.errors, ctx.last_path)
        except Exception:  # noqa: BLE001
            pass
    _aggregate(root_node)
    _sort_children(root_node)
    stats = {
        "drive": drive,
        "root": root,
        "files": ctx.files,
        "bytes": ctx.bytes,
        "dirs": ctx.dirs,
        "errors": ctx.errors,
        "access_denied": ctx.access_denied,
        "error_samples": list(ctx.error_samples),
        "duration": duration,
        "files_per_second": int(ctx.files / duration) if duration > 0 else 0,
        "max_depth": max_depth,
        "workers": workers,
        "cancelled": stop.is_set(),
    }
    return root_node, stats


# --------------------------------------------------------------------------- #
#  Simpler helpers for targeted scans (apps, games, cleanup...)
# --------------------------------------------------------------------------- #
def dir_size(path: str, *, max_files: int | None = None,
             stop: threading.Event | None = None,
             stats: dict[str, Any] | None = None) -> tuple[int, int]:
    """(total_bytes, file_count) of a folder. Skips unreadable entries.

    `stats` (optional dict) receives "errors", "access_denied" and
    "error_samples", so callers can report what could not be read.
    """
    stats = stats if stats is not None else new_error_stats()
    total = 0
    count = 0
    stack = [path]
    while stack:
        p = stack.pop()
        if stop is not None and stop.is_set():
            return total, count
        try:
            entries = _scandir_entries(p)
        except OSError as exc:
            note_error(stats, p, exc)
            continue
        for e in entries:
            if stop is not None and stop.is_set():
                return total, count
            try:
                if e.is_symlink() or safety.is_reparse_entry(e):
                    continue
                if e.is_file(follow_symlinks=False):
                    total += e.stat(follow_symlinks=False).st_size
                    count += 1
                    if max_files is not None and count >= max_files:
                        return total, count
                elif e.is_dir(follow_symlinks=False):
                    if not safety.should_skip_dir(e.name):
                        stack.append(e.path)
            except OSError as exc:
                if not isinstance(exc, FileNotFoundError):
                    note_error(stats, e.path, exc)
    return total, count


def top_level_sizes(path: str, *, stop: threading.Event | None = None,
                    on_progress: Callable[[int, int, str, int], None] | None = None,
                    stats: dict[str, Any] | None = None
                    ) -> list[tuple[str, str, int, int]]:
    """[(name, path, size, files)] for each direct child folder of `path`.

    `on_progress(done, total, name, files)` fires after each folder is
    measured, so callers can show live progress. `stats` is filled with the
    unreadable-folder counters (see dir_size).
    """
    out: list[tuple[str, str, int, int]] = []
    try:
        entries = [e for e in _scandir_entries(path)
                   if e.is_dir(follow_symlinks=False)
                   and not e.is_symlink()
                   and not safety.is_reparse_entry(e)
                   and not safety.should_skip_dir(e.name)]
    except OSError:
        return out
    total = len(entries)
    if total <= 2 or _CPU_COUNT < 2:
        # sequential: not enough parallelism to be worth it
        for i, e in enumerate(entries, 1):
            if stop is not None and stop.is_set():
                break
            child_stats = new_error_stats()
            size, files = dir_size(e.path, stop=stop, stats=child_stats)
            if stats is not None:
                _merge_stats(stats, child_stats)
            if on_progress is not None:
                try:
                    on_progress(i, total, e.name, files)
                except Exception:
                    pass
            out.append((e.name, e.path, size, files))
        out.sort(key=lambda x: x[2], reverse=True)
        return out

    # Parallel: top-level folders are independent subtrees; os.scandir is
    # I/O bound, so a small thread pool gives a real speedup on SSDs.
    lock = threading.Lock()
    done = [0]

    def _work(item: tuple[int, os.DirEntry]) -> tuple[int, str, str, int, int, dict[str, Any]]:
        i, e = item
        child_stats = new_error_stats()
        size, files = dir_size(e.path, stop=stop, stats=child_stats)
        return i, e.name, e.path, size, files, child_stats

    workers = min(_CPU_COUNT, max(1, total))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ds-top") as ex:
        futs = [ex.submit(_work, (i, e)) for i, e in enumerate(entries)]
        for fut in futs:
            try:
                _i, name, epath, size, files, child_stats = fut.result()
                out.append((name, epath, size, files))
                if stats is not None:
                    with lock:
                        _merge_stats(stats, child_stats)
            except Exception:
                continue
            with lock:
                done[0] += 1
                d = done[0]
            if on_progress is not None:
                try:
                    on_progress(d, total, name, files)
                except Exception:
                    pass
    out.sort(key=lambda x: x[2], reverse=True)
    return out


def _merge_stats(dst: dict[str, Any], src: dict[str, Any]) -> None:
    dst["errors"] = dst.get("errors", 0) + src.get("errors", 0)
    dst["access_denied"] = dst.get("access_denied", 0) + src.get("access_denied", 0)
    samples = dst.setdefault("error_samples", [])
    for s in src.get("error_samples", []):
        if len(samples) >= ERROR_SAMPLES:
            break
        samples.append(s)


def compact_tree(node: dict[str, Any], max_depth: int = 4,
                 max_children: int = 12) -> dict[str, Any]:
    """Reduce a tree for JSON cache: keep top-N children per level."""
    kids = node.get("children") or []
    if max_depth <= 0 or not kids:
        if kids:
            node["pruned"] = True
        node["children"] = []
        return node
    keep = sorted(kids, key=lambda c: c.get("size", 0), reverse=True)[:max_children]
    for k in keep:
        compact_tree(k, max_depth - 1, max_children)
    if len(keep) < len(kids):
        node["pruned"] = True
    node["children"] = keep
    return node


def newest_mtime(path: str, *, max_entries: int = 200) -> float:
    """Newest mtime among direct children (files only) of a folder."""
    best = 0.0
    try:
        n = 0
        with os.scandir(path) as it:
            for e in it:
                n += 1
                if n > max_entries:
                    break
                try:
                    if e.is_file(follow_symlinks=False):
                        m = e.stat(follow_symlinks=False).st_mtime
                        if m > best:
                            best = m
                except OSError:
                    continue
    except OSError:
        pass
    return best
