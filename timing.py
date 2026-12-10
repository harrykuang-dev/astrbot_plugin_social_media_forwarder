"""Collect elapsed times for one media forwarding event."""
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic


media_times: ContextVar[list[str] | None] = ContextVar('media_times', default=None)


def record_elapsed(stage: str, started: float, error: str = '') -> None:
    times = media_times.get()
    if times is not None:
        result = f'/{error}' if error else ''
        times.append(f'{stage}={monotonic() - started:.3f}s{result}')


@contextmanager
def measure(stage: str):
    started = monotonic()
    error = ''
    try:
        yield
    except BaseException as exc:
        error = type(exc).__name__
        raise
    finally:
        record_elapsed(stage, started, error)
