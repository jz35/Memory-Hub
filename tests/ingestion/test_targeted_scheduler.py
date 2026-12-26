"""Unit tests for TargetedScheduler coalescing, quota, backpressure, and in-flight re-queue."""

from memory_hub.ingestion.targeted_scheduler import TargetedScheduler


def test_coalescing_and_priority_upgrade():
    sched = TargetedScheduler(max_queue_items=10, max_queue_bytes=1024)
    assert sched.enqueue("/r/a.jsonl", "src-1", "/r", priority="backfill", est_bytes=100)
    assert sched.enqueue("/r/a.jsonl", "src-1", "/r", priority="live", est_bytes=150)
    st = sched.stats()
    assert st["total_queued"] == 1
    assert st["live_queued"] == 1
    assert st["backfill_queued"] == 0
    assert st["queued_bytes"] == 150
    assert st["coalesced_events"] == 1


def test_inflight_change_is_requeued_on_complete():
    sched = TargetedScheduler()
    assert sched.enqueue("/r/a.jsonl", "src-1", "/r", priority="live", est_bytes=50)
    batch = sched.pop_batch(4)
    assert [b.path for b in batch] == ["/r/a.jsonl"]
    # Change arrives while /r/a.jsonl is currently in-flight
    assert sched.enqueue("/r/a.jsonl", "src-1", "/r", priority="live", est_bytes=80)
    assert sched.stats()["total_queued"] == 0
    assert sched.complete("/r/a.jsonl") is True
    assert sched.stats()["total_queued"] == 1
    batch2 = sched.pop_batch(4)
    assert [b.path for b in batch2] == ["/r/a.jsonl"]
    assert sched.complete("/r/a.jsonl") is False


def test_bounded_queue_enforces_item_and_byte_limits_and_records_overflow():
    sched = TargetedScheduler(max_queue_items=3, max_queue_bytes=200)
    assert sched.enqueue("/r1/1.jsonl", "s1", "/r1", est_bytes=80)
    assert sched.enqueue("/r1/2.jsonl", "s2", "/r1", est_bytes=80)
    # Byte cap exceeded (160 + 80 > 200)
    assert sched.enqueue("/r2/3.jsonl", "s3", "/r2", est_bytes=80) is False
    assert sched.stats()["queued_bytes"] <= 200
    assert sched.stats()["total_queued"] == 2
    assert sched.enqueue("/r3/4.jsonl", "s4", "/r3", est_bytes=40) is True
    # Item cap exceeded (3 + 1 > 3)
    assert sched.enqueue("/r4/5.jsonl", "s5", "/r4", est_bytes=1) is False
    assert sched.stats()["total_queued"] <= 3
    assert sched.stats()["queued_bytes"] <= 200
    assert sched.consume_rescan_roots() == ["/r2", "/r4"]
    assert sched.stats()["overflow_events"] == 2


def test_priority_history_quota_and_per_source_sequential_order():
    sched = TargetedScheduler(max_concurrent_sources=4, history_quota_ratio=0.25)
    for i in range(4):
        sched.enqueue(f"/r/live-{i}.jsonl", f"live-{i}", "/r", priority="live")
    # Second item from same source must wait for first in-flight item to complete
    sched.enqueue("/r/live-0-second.jsonl", "live-0", "/r", priority="live")
    sched.enqueue("/r/hist-0.jsonl", "hist-0", "/r", priority="backfill")

    batch = sched.pop_batch(4)
    assert len(batch) == 4
    assert len({b.source_key for b in batch}) == 4
    assert any(b.priority == "backfill" for b in batch)
    assert sum(1 for b in batch if b.priority == "live") == 3
    assert not any(b.path == "/r/live-0-second.jsonl" for b in batch)

    # Completing live-0 releases that source slot
    sched.complete("/r/live-0.jsonl")
    sched.complete("/r/live-1.jsonl")
    next_batch = sched.pop_batch(4)
    assert any(b.path == "/r/live-0-second.jsonl" for b in next_batch)
