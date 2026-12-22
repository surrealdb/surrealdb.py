"""Regression test for GH #472.

The embedded blocking client used to hold the Python GIL across every
`runtime.block_on` in the Rust extension, so a slow query stalled every
other Python thread for its whole duration. The extension now detaches
the GIL around each blocking call; this test exercises that by running
a background ticker alongside a `sleep` query and asserting the ticker
keeps making progress, and that concurrent `execute()` from several
Python threads completes without crashing.
"""

from __future__ import annotations

import threading
import time

from surrealdb import Surreal


def test_slow_query_does_not_stall_other_threads() -> None:
    stop = threading.Event()
    ticks = 0
    tick_lock = threading.Lock()

    def ticker() -> None:
        nonlocal ticks
        while not stop.is_set():
            with tick_lock:
                ticks += 1
            time.sleep(0.005)

    with Surreal("mem://") as db:
        db.use("test", "test")
        t = threading.Thread(target=ticker, daemon=True)
        t.start()
        try:
            time.sleep(0.05)
            start = time.monotonic()
            result = db.query("RETURN sleep(500ms)").execute()
            elapsed = time.monotonic() - start
            assert result is not None
            assert elapsed >= 0.4, f"sleep query returned too fast: {elapsed:.3f}s"
        finally:
            stop.set()
            t.join(timeout=2.0)

    with tick_lock:
        observed = ticks
    assert observed >= 30, (
        f"background thread was starved by the GIL during a slow embedded query: "
        f"only {observed} ticks over ~550ms (expected >= 30 when the GIL is released)"
    )


def test_concurrent_execute_from_multiple_threads() -> None:
    with Surreal("mem://") as db:
        db.use("test", "test")

        errors: list[BaseException] = []
        error_lock = threading.Lock()

        def worker(worker_id: int) -> None:
            try:
                for i in range(10):
                    row = db.query(
                        "CREATE person SET name = $name, idx = $idx",
                        {"name": f"w{worker_id}", "idx": i},
                    ).first()
                    assert row is not None
            except BaseException as exc:
                with error_lock:
                    errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(w,), daemon=True)
            for w in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
            assert not t.is_alive(), "worker thread hung — probable GIL/lock deadlock"

        assert not errors, f"concurrent execute() produced errors: {errors!r}"

        rows = db.query("SELECT * FROM person").first()
        assert isinstance(rows, list)
        assert len(rows) == 40
