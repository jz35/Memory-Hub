"""Bounded, coalescing, priority-aware path scheduler for targeted incremental collection."""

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
    """Thread-safe bounded queue enforcing coalescing, history quota, and overflow recovery.

    Invariants:
    - Queue item count never exceeds `max_queue_items`.
    - Queued estimated bytes never exceed `max_queue_bytes`.
    - A path modified while in-flight is automatically re-queued on `complete()`.
    - At most one item per `source_key` is in-flight at once (per-source sequential commits).
    - Distinct in-flight sources never exceed `max_concurrent_sources`.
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
        self._live: OrderedDict[str, ScheduledPath] = OrderedDict()
        self._backfill: OrderedDict[str, ScheduledPath] = OrderedDict()
        self._in_flight: dict[str, ScheduledPath] = {}
        self._in_flight_sources: set[str] = set()
        self._requeue_after_flight: dict[str, tuple[ScheduledPath, str]] = {}
        self._overflow_roots: set[str] = set()
        self._queued_bytes = 0
        self.overflow_events = 0
        self.coalesced_events = 0
        self.requeued_events = 0

    def _queue_for(self, priority: str) -> OrderedDict[str, ScheduledPath]:
        if priority == "live":
            return self._live
        if priority == "backfill":
            return self._backfill
        raise ValueError(f"unsupported priority: {priority!r}")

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

        # Coalesce if already queued in either lane
        for lane_name, lane in (("live", self._live), ("backfill", self._backfill)):
            if path in lane:
                old = lane[path]
                target_prio = "live" if ("live" in (lane_name, priority)) else "backfill"
                delta = max(0, est - old.est_bytes)
                if self._queued_bytes + delta > self.max_queue_bytes:
                    self._overflow_roots.add(root)
                    self.overflow_events += 1
                    return False
                new_item = ScheduledPath(
                    path=path,
                    source_key=source_key,
                    priority=target_prio,
                    est_bytes=max(old.est_bytes, est),
                )
                if target_prio != lane_name:
                    del lane[path]
                    self._queue_for(target_prio)[path] = new_item
                else:
                    lane[path] = new_item
                self._queued_bytes += delta
                self.coalesced_events += 1
                return True

        # Hard bounded queue check for new entry
        total_items = len(self._live) + len(self._backfill)
        if total_items + 1 > self.max_queue_items or self._queued_bytes + est > self.max_queue_bytes:
            if root:
                self._overflow_roots.add(root)
            self.overflow_events += 1
            return False

        item = ScheduledPath(path=path, source_key=source_key, priority=priority, est_bytes=est)
        self._queue_for(priority)[path] = item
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
        self._queue_for(priority)  # validate priority eagerly
        with self._lock:
            return self._enqueue_locked(path, source_key, root, priority, est_bytes)

    def _pop_eligible_from(
        self,
        lane: OrderedDict[str, ScheduledPath],
        selected: list[ScheduledPath],
        limit: int,
    ) -> int:
        taken = 0
        for key in list(lane.keys()):
            if len(selected) >= limit or len(self._in_flight_sources) >= self.max_concurrent_sources:
                break
            item = lane[key]
            if item.source_key in self._in_flight_sources:
                continue
            del lane[key]
            self._queued_bytes = max(0, self._queued_bytes - item.est_bytes)
            self._in_flight[item.path] = item
            self._in_flight_sources.add(item.source_key)
            selected.append(item)
            taken += 1
        return taken

    def pop_batch(self, max_items: int = 64) -> list[ScheduledPath]:
        """Pop up to max_items honoring live priority, backfill minimum quota, and source isolation."""
        if max_items < 1:
            return []
        selected: list[ScheduledPath] = []
        with self._lock:
            eff_limit = min(max_items, max(0, self.max_concurrent_sources - len(self._in_flight_sources)))
            if eff_limit == 0:
                return []
            reserve_backfill = (
                max(1, int(eff_limit * self.history_quota_ratio))
                if self._backfill and self.history_quota_ratio > 0
                else 0
            )
            live_cap = max(0, eff_limit - reserve_backfill)
            if self._live and live_cap > 0:
                self._pop_eligible_from(self._live, selected, live_cap)
            if self._backfill and len(selected) < eff_limit:
                self._pop_eligible_from(self._backfill, selected, eff_limit)
            # Fill any remaining slots with live items (e.g., fewer backfill items than quota)
            if self._live and len(selected) < eff_limit:
                self._pop_eligible_from(self._live, selected, eff_limit)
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
            for lane in (self._live, self._backfill):
                for key in [k for k, item in lane.items() if item.source_key == source_key]:
                    dropped = lane.pop(key)
                    self._queued_bytes = max(0, self._queued_bytes - dropped.est_bytes)
                    removed += 1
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
            return bool(self._live or self._backfill or self._overflow_roots)

    def stats(self) -> dict:
        with self._lock:
            return {
                "live_queued": len(self._live),
                "backfill_queued": len(self._backfill),
                "total_queued": len(self._live) + len(self._backfill),
                "queued_bytes": self._queued_bytes,
                "in_flight": len(self._in_flight),
                "in_flight_sources": len(self._in_flight_sources),
                "overflow_roots": len(self._overflow_roots),
                "overflow_events": self.overflow_events,
                "coalesced_events": self.coalesced_events,
                "requeued_events": self.requeued_events,
            }
