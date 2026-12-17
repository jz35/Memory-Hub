"""Cancellable local-service scheduler; no threads or database work after stop."""
import asyncio
from dataclasses import asdict
import random


class SyncWorker:
    def __init__(self, client):
        self.client = client
        self.task = None
        self.failures = 0
        self._wake = asyncio.Event()
        self._manual = set()
        self._stopping = False

    def start(self):
        if self.task is None:
            self._stopping = False
            self.task = asyncio.create_task(self._run())

    def delay(self, result):
        failed = result.error is not None
        self.failures = self.failures + 1 if failed else 0
        if not failed:
            return 1 if result.more else 20
        return min(300, random.uniform(.8, 1.2) * min(300, 20 * 2 ** min(self.failures, 5)))

    async def _run(self):
        while not self._stopping:
            self._wake.clear()
            result = await self.client.sync_once()
            if self._stopping:
                break
            delay = self.delay(result)
            try:
                await asyncio.wait_for(self._wake.wait(), delay)
            except TimeoutError:
                pass

    async def sync_now(self):
        if self._stopping:
            return {'error': 'stopped', 'uploaded': 0, 'downloaded': 0, 'pending': 0}
        task = asyncio.current_task()
        self._manual.add(task)
        try:
            result = await self.client.sync_once()
            self._wake.set()
            return asdict(result)
        finally:
            self._manual.discard(task)

    def request_stop(self):
        if self._stopping:
            return
        self._stopping = True
        self._wake.set()
        for task in self._manual:
            task.cancel()
        if self.task:
            self.task.cancel()

    async def stop(self):
        self.request_stop()
        tasks = [*self._manual, *([self.task] if self.task is not None else [])]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.task = None
