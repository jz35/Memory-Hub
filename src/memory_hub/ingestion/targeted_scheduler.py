"""Bounded, coalescing, round-robin priority scheduler for targeted incremental collection."""

from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock


@dataclass(frozen=True)
class ScheduledPath:
    """One coalesced file path queued for targeted incremental sync."""

    path: str
    source_key: str
    priority: str  # "live" | "backfill"
    est_bytes: int = 0


class TargetedScheduler:
    """Thread-safe bounded queue enforcing coalescing, round-robin fairness, and overflow recovery.

    Invariants:
    - Queue item count never exceeds `max_queue_items`.
    - Queued estimated bytes never exceed `max_queue_bytes`.
    - A path modified while in-flight is automatically re-queued on `complete()`.
    - At most one item per `source_key` is in-flight at once (per-source sequential commits).
    - Distinct in-flight sources never exceed `max_concurrent_sources`.
    - Within each priority lane, popping rotates source rings round-robin to prevent starvation.
    """

    def __init__(
        self,
        *,
        max_queue_items: int = 4096,
        max_queue_bytes: int = 32 * 1024 * 1024,
        max_concurrent_sources: int = 4,
        history_quota_ratio: float = 0.25,
    ) -> None:
        if max_queue_items < 1:
            raise ValueError("max_queue_items must be >= 1")
        if max_queue_bytes < 0:
            raise ValueError("max_queue_bytes must be >= 0")
        if max_concurrent_sources < 1:
            raise ValueError("max_concurrent_sources must be >= 1")
        if not 0.0 <= history_quota_ratio <= 1.0:
            raise ValueError("history_quota_ratio must be in [0.0, 1.0]")

        self.max_queue_items = max_queue_items
        self.max_queue_bytes = max_queue_bytes
        self.max_concurrent_sources = max_concurrent_sources
        self.history_quota_ratio = history_quota_ratio

        self._lock = Lock()
        self._live: OrderedDict[str, OrderedDict[str, ScheduledPath]] = OrderedDict()
        self._backfill: OrderedDict[str, OrderedDict[str, ScheduledPath]] = OrderedDict()
        self._path_index: dict[str, tuple[str, str]] = {}
        self._live_count = 0
        self._backfill_count = 0
        self._in_flight: dict[str, ScheduledPath] = {}
        self._in_flight_sources: set[str] = set()
        self._requeue_after_flight: dict[str, tuple[ScheduledPath, str]] = {}
        self._overflow_roots: set[str] = set()
        self._queued_bytes = 0
        self.overflow_events = 0
        self.coalesced_events = 0
        self.requeued_events = 0

    def _lane(self, priority: str) -> OrderedDict[str, OrderedDict[str, ScheduledPath]]:
        if priority == "live":
            return self._live
        if priority == "backfill":
            return self._backfill
        raise ValueError(f"unsupported priority: {priority!r}")

    def _adjust_count(self, lane_name: str, delta: int) -> None:
        if lane_name == "live":
            self._live_count += delta
        else:
            self._backfill_count += delta

    def _insert_locked(self, lane_name: str, item: ScheduledPath) -> None:
        lane = self._lane(lane_name)
        ring = lane.get(item.source_key)
        if ring is None:
            ring = OrderedDict()
            lane[item.source_key] = ring
        ring[item.path] = item
        self._path_index[item.path] = (lane_name, item.source_key)
        self._adjust_count(lane_name, 1)

    def _remove_locked(self, path: str, lane_name: str, source_key: str) -> ScheduledPath:
        lane = self._lane(lane_name)
        ring = lane[source_key]
        old = ring.pop(path)
        if not ring:
            del lane[source_key]
        self._path_index.pop(path, None)
        self._adjust_count(lane_name, -1)
        return old

    def _enqueue_locked(
        self,
        path: str,
        source_key: str,
        root: str,
        priority: str,
        est_bytes: int,
    ) -> bool:
        est = max(0, int(est_bytes))
        if path in self._in_flight:
            existing_req = self._requeue_after_flight.get(path)
            if existing_req is not None:
                prev_item, prev_root = existing_req
                next_prio = "live" if ("live" in (prev_item.priority, priority)) else "backfill"
                next_bytes = max(prev_item.est_bytes, est)
                self._requeue_after_flight[path] = (
                    ScheduledPath(path=path, source_key=source_key, priority=next_prio, est_bytes=next_bytes),
                    root or prev_root,
                )
            else:
                self._requeue_after_flight[path] = (
                    ScheduledPath(path=path, source_key=source_key, priority=priority, est_bytes=est),
                    root,
                )
            self.requeued_events += 1
            return True

        existing = self._path_index.get(path)
        if existing is not None:
            lane_name, old_source_key = existing
            old = self._lane(lane_name)[old_source_key][path]
            target_prio = "live" if ("live" in (lane_name, priority)) else "backfill"
            delta = max(0, est - old.est_bytes)
            if self._queued_bytes + delta > self.max_queue_bytes:
                if root:
                    self._overflow_roots.add(root)
                self.overflow_events += 1
                return False
            new_item = ScheduledPath(
                path=path,
                source_key=source_key,
                priority=target_prio,
                est_bytes=max(old.est_bytes, est),
            )
            if target_prio != lane_name or old_source_key != source_key:
                self._remove_locked(path, lane_name, old_source_key)
                self._insert_locked(target_prio, new_item)
            else:
                self._lane(lane_name)[old_source_key][path] = new_item
            self._queued_bytes += delta
            self.coalesced_events += 1
            return True

        total_items = self._live_count + self._backfill_count
        if total_items + 1 > self.max_queue_items or self._queued_bytes + est > self.max_queue_bytes:
            if root:
                self._overflow_roots.add(root)
            self.overflow_events += 1
            return False

        self._insert_locked(
            priority,
            ScheduledPath(path=path, source_key=source_key, priority=priority, est_bytes=est),
        )
        self._queued_bytes += est
        return True

    def enqueue(
        self,
        path: str,
        source_key: str,
        root: str,
        *,
        priority: str = "live",
        est_bytes: int = 0,
    ) -> bool:
        """Enqueue a path with coalescing and bounded backpressure."""
        self._lane(priority)  # validate priority eagerly
        with self._lock:
            return self._enqueue_locked(path, source_key, root, priority, est_bytes)

    def _pop_eligible_from(
        self,
        lane_name: str,
        selected: list[ScheduledPath],
        limit: int,
    ) -> int:
        lane = self._lane(lane_name)
        taken = 0
        for src_key in list(lane.keys()):
            if len(selected) >= limit or len(self._in_flight_sources) >= self.max_concurrent_sources:
                break
            if src_key in self._in_flight_sources:
                continue
            ring = lane[src_key]
            p_key, item = ring.popitem(last=False)
            self._path_index.pop(p_key, None)
            self._adjust_count(lane_name, -1)
            if ring:
                lane.move_to_end(src_key)
            else:
                del lane[src_key]
            self._queued_bytes = max(0, self._queued_bytes - item.est_bytes)
            self._in_flight[item.path] = item
            self._in_flight_sources.add(item.source_key)
            selected.append(item)
            taken += 1
        return taken

    def pop_batch(self, max_items: int = 64) -> list[ScheduledPath]:
        """Pop up to max_items honoring live priority, backfill minimum quota, and round-robin fairness."""
        if max_items < 1:
            return []
        selected: list[ScheduledPath] = []
        with self._lock:
            eff_limit = min(max_items, max(0, self.max_concurrent_sources - len(self._in_flight_sources)))
            if eff_limit == 0:
                return []
            reserve_backfill = (
                max(1, int(eff_limit * self.history_quota_ratio))
                if self._backfill_count and self.history_quota_ratio > 0
                else 0
            )
            live_cap = max(0, eff_limit - reserve_backfill)
            if self._live_count and live_cap > 0:
                self._pop_eligible_from("live", selected, live_cap)
            if self._backfill_count and len(selected) < eff_limit:
                self._pop_eligible_from("backfill", selected, eff_limit)
            if self._live_count and len(selected) < eff_limit:
                self._pop_eligible_from("live", selected, eff_limit)
        return selected

    def complete(self, path: str) -> bool:
        """Mark an in-flight path complete; returns True if it was automatically re-queued."""
        with self._lock:
            item = self._in_flight.pop(path, None)
            if item is not None:
                self._in_flight_sources.discard(item.source_key)
            requeue = self._requeue_after_flight.pop(path, None)
            if requeue is not None:
                rq_item, rq_root = requeue
                self._enqueue_locked(
                    rq_item.path,
                    rq_item.source_key,
                    rq_root,
                    rq_item.priority,
                    rq_item.est_bytes,
                )
                return True
            return False

    def drop_source(self, source_key: str) -> int:
        """Remove all queued and pending-requeue entries for a paused or revoked source."""
        removed = 0
        with self._lock:
            for lane_name in ("live", "backfill"):
                ring = self._lane(lane_name).pop(source_key, None)
                if ring is not None:
                    for p_key, item in ring.items():
                        self._path_index.pop(p_key, None)
                        self._queued_bytes = max(0, self._queued_bytes - item.est_bytes)
                        removed += 1
                    self._adjust_count(lane_name, -len(ring))
            for key in [k for k, (item, _root) in self._requeue_after_flight.items() if item.source_key == source_key]:
                self._requeue_after_flight.pop(key, None)
                removed += 1
        return removed

    def mark_root_rescan(self, root: str) -> None:
        with self._lock:
            if root:
                self._overflow_roots.add(root)

    def consume_rescan_roots(self) -> list[str]:
        with self._lock:
            roots = sorted(self._overflow_roots)
            self._overflow_roots.clear()
            return roots

    def has_pending(self) -> bool:
        with self._lock:
            return bool(self._live_count or self._backfill_count or self._overflow_roots)

    def stats(self) -> dict:
        with self._lock:
            return {
                "live_queued": self._live_count,
                "backfill_queued": self._backfill_count,
                "total_queued": self._live_count + self._backfill_count,
                "queued_bytes": self._queued_bytes,
                "in_flight": len(self._in_flight),
                "in_flight_sources": len(self._in_flight_sources),
                "overflow_events": self.overflow_events,
                "coalesced_events": self.coalesced_events,
                "requeued_events": self.requeued_events,
            }
