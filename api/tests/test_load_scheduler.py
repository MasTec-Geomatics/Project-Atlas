"""Check load completion when the scheduler cannot dispatch another worker."""

from concurrent.futures import Future

import pytest

from src.reference.load import LoadScheduler, QueuedLoad


@pytest.mark.parametrize("work_error", [None, ValueError("load failed")])
def test_completed_future_survives_dispatch_failure(
    monkeypatch: pytest.MonkeyPatch, work_error: ValueError | None
) -> None:
    scheduler = LoadScheduler()
    scheduler._running = 1
    scheduler._running_heavy = 1
    scheduler._running_on["provider"] = 1
    future: Future[None] = Future()
    future.set_running_or_notify_cancel()

    def work() -> None:
        if work_error is not None:
            raise work_error

    def dispatch() -> None:
        assert scheduler._running == 0
        assert scheduler._running_heavy == 0
        assert not scheduler._running_on
        assert not future.done()
        raise RuntimeError("can't start next thread")

    monkeypatch.setattr(scheduler, "_start_what_fits", dispatch)
    with pytest.raises(RuntimeError, match="can't start next thread"):
        scheduler._run(QueuedLoad([], ["provider"], work, future, is_heavy=True))
    assert future.exception(timeout=0) is work_error
