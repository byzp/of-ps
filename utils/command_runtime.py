"""Console command dispatch and background jobs shared by the runtimes."""

from concurrent.futures import ThreadPoolExecutor
import logging
import threading

logger = logging.getLogger(__name__)
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="command")
_stopping = False
_state_lock = threading.Lock()


def _report_failure(future, on_error):
    if future.cancelled():
        return
    error = future.exception()
    if error is None:
        return
    logger.error("Command job failed", exc_info=(type(error), error, error.__traceback__))
    on_error()


def submit(callback, on_error):
    """Queue one bounded step; native runtimes execute it on the game thread."""
    with _state_lock:
        if _stopping:
            return None
        future = _executor.submit(callback)
        future.add_done_callback(lambda completed: _report_failure(completed, on_error))
        return future


def stop():
    """Finish the active batch and discard pending batches before saving/closing."""
    global _stopping
    with _state_lock:
        _stopping = True
    _executor.shutdown(wait=True, cancel_futures=True)


def execute(command, readfunc=None):
    """Dispatch one console command; the console boundary handles SQL errors."""
    from utils import cmd_exec

    return cmd_exec.cmd_exec(command, readfunc=readfunc)
