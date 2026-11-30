#!/usr/bin/env python3
"""The EmbeddingGemma service, giving its accelerator cache back while it waits.

Why (measured 2026-11-30, Apple M-series, 24 GB, torch MPS, float32): one batch of four 2048-token documents grows the
MPS driver allocation from 1.16 GB to 2.17 GB (the process footprint 1.9 -> 2.9 GB) and the caching allocator keeps it
for the next batch. The service then sat idle at 3.2 GB (vmmap physical footprint) for days, on a machine whose memory
ran out that evening. torch.mps.empty_cache() returns it: 2.17 -> 1.16 GB, the footprint back to 1.9 GB.

service.py is not changed, on purpose: its own text is part of the vector space's identity (main(): 'implementation'),
and a new space means every document embedded again. This runner computes nothing differently. It runs service.main()
with one addition: after IDLE_SECONDS without work, a release job (gc, then the accelerator's empty_cache) goes into the
same queue at the lowest priority, so it runs on the model's own worker thread and never beside an encode. It cannot be
reached over HTTP (the handler serves /v1/plan and /v1/embeddings only). The next batch allocates again as it would
after a restart.
"""
import gc
from pathlib import Path
import queue
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import service  # noqa: E402

IDLE_SECONDS = 60          # work that comes in bursts (a document batch, then the next) keeps its cache
CHECK_SECONDS = 5
RELEASE = '__release__'
PRIORITY = 98              # after every query (0), plan (1) and document batch (2); before the stop job (99)


def release_accelerator():
    """Give cached accelerator memory back to the system. Nothing to do on CPU. The torch used is the one service.main()
    loaded: only service.py imports the model libraries (brain is standard library only, .github/scripts/pr_report.py)."""
    gc.collect()
    torch = sys.modules.get('torch')
    if torch is None:
        return
    if getattr(torch.backends, 'mps', None) and torch.backends.mps.is_available():
        torch.mps.empty_cache()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


class IdleReleasingRuntime(service.Runtime):
    def __init__(self, *args, idle_seconds=IDLE_SECONDS, check_seconds=CHECK_SECONDS, release=release_accelerator,
                 **kwargs):
        self.idle_seconds, self.check_seconds, self.release = idle_seconds, check_seconds, release
        self.last_work, self.released, self.releases = None, True, 0
        super().__init__(*args, **kwargs)
        self.watcher = threading.Thread(target=self._watch, daemon=True, name='embeddinggemma-idle')
        self.watcher.start()

    def _run(self, db, route, body):
        if route == RELEASE:
            self.release()
            self.releases += 1
            return {}
        try:
            return super()._run(db, route, body)
        finally:
            self.last_work, self.released = time.monotonic(), False

    def _watch(self):
        while True:
            time.sleep(self.check_seconds)
            if (self.released or self.last_work is None or not self.jobs.empty()
                    or time.monotonic() - self.last_work < self.idle_seconds):
                continue
            self.released = True
            job = {'route': RELEASE, 'body': {}, 'done': threading.Event(), 'expires': time.monotonic() + self.timeout}
            try:
                self.jobs.put_nowait((PRIORITY, next(self.sequence), job))
            except queue.Full:
                self.released = False


def main():
    service.Runtime = IdleReleasingRuntime     # main() builds its runtime by this name; the identity stays service.py's
    service.main()


if __name__ == '__main__':
    main()
