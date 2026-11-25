import logging
import queue
import threading
from concurrent.futures import Future
from concurrent.futures import Executor

logger = logging.getLogger(__name__)


class AutoScalingExecutor(Executor):
    """A small executor that grows workers when all current workers are busy."""

    def __init__(self, min_workers=4, max_workers=1024, thread_name_prefix="worker"):
        if min_workers < 1:
            raise ValueError("min_workers must be positive")
        if max_workers < min_workers:
            raise ValueError("max_workers must not be smaller than min_workers")

        self._min_workers = min_workers
        self._max_workers = max_workers
        self._thread_name_prefix = thread_name_prefix
        self._tasks = queue.Queue()
        self._lock = threading.Lock()
        self._workers = set()
        self._active_workers = 0
        self._inflight = 0
        self._thread_index = 0
        self._shutdown = False

        with self._lock:
            self._ensure_workers_locked(min_workers)

    def submit(self, fn, /, *args, **kwargs):
        with self._lock:
            if self._shutdown:
                raise RuntimeError("cannot schedule new futures after shutdown")
            future = Future()
            self._tasks.put((future, fn, args, kwargs))
            self._inflight += 1
            # Keep one worker available for every unfinished task until the
            # configured ceiling. This avoids a hidden queue during bursts.
            self._ensure_workers_locked()
            return future

    def _ensure_workers_locked(self, minimum=0):
        desired = max(minimum, self._inflight)
        desired = min(self._max_workers, max(self._min_workers, desired))
        while len(self._workers) < desired:
            self._thread_index += 1
            worker = threading.Thread(
                target=self._worker,
                name=f"{self._thread_name_prefix}-{self._thread_index}",
                daemon=True,
            )
            self._workers.add(worker)
            worker.start()

    def _worker(self):
        current = threading.current_thread()
        while True:
            item = self._tasks.get()
            if item is None:
                self._tasks.task_done()
                with self._lock:
                    self._workers.discard(current)
                return

            future, fn, args, kwargs = item
            with self._lock:
                self._active_workers += 1
            try:
                if not future.set_running_or_notify_cancel():
                    continue
                try:
                    result = fn(*args, **kwargs)
                except BaseException as exc:
                    future.set_exception(exc)
                else:
                    future.set_result(result)
            finally:
                with self._lock:
                    self._active_workers -= 1
                    self._inflight -= 1
                self._tasks.task_done()

    def shutdown(self, wait=True, *, cancel_futures=False):
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
            if cancel_futures:
                while True:
                    try:
                        future, _, _, _ = self._tasks.get_nowait()
                    except queue.Empty:
                        break
                    future.cancel()
                    self._inflight -= 1
                    self._tasks.task_done()
            workers = list(self._workers)
            for _ in workers:
                self._tasks.put(None)

        if wait:
            for worker in workers:
                worker.join()
