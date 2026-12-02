import threading
import time

import pytest

from utils.model_concurrency import one_caller_at_a_time


@pytest.mark.unit_tests
def test_same_model_runs_one_caller_at_a_time():
    active = 0
    peak = 0
    counter_lock = threading.Lock()

    def use_model() -> None:
        nonlocal active, peak
        with counter_lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.01)
        with counter_lock:
            active -= 1

    # two scorers that share a model, as the rule scorers and the eval scorers do
    class Scorer:
        @one_caller_at_a_time("unit_test_shared_model")
        def score(self) -> None:
            use_model()

    class OtherScorer:
        @one_caller_at_a_time("unit_test_shared_model")
        def score(self) -> None:
            use_model()

    scorers = [Scorer(), Scorer(), OtherScorer(), OtherScorer()]
    threads = [
        threading.Thread(target=scorers[index % len(scorers)].score)
        for index in range(12)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert peak == 1


@pytest.mark.unit_tests
def test_different_models_do_not_wait_for_each_other():
    holding = threading.Event()
    release = threading.Event()

    @one_caller_at_a_time("unit_test_model_x")
    def held() -> None:
        holding.set()
        release.wait(10)

    @one_caller_at_a_time("unit_test_model_y")
    def free() -> str:
        return "done"

    results: list[str] = []
    holder = threading.Thread(target=held)
    other = threading.Thread(target=lambda: results.append(free()))
    holder.start()
    assert holding.wait(10)
    other.start()
    other.join(5)
    finished_while_held = not other.is_alive()
    release.set()
    holder.join()
    other.join()

    assert finished_while_held
    assert results == ["done"]


@pytest.mark.unit_tests
def test_decorated_method_returns_and_raises_as_before():
    class Scorer:
        @one_caller_at_a_time("unit_test_passthrough")
        def score(self, value: int, *, fail: bool = False) -> int:
            if fail:
                raise ValueError("boom")
            return value * 2

    scorer = Scorer()

    assert scorer.score(21) == 42
    with pytest.raises(ValueError, match="boom"):
        scorer.score(1, fail=True)
    # the lock was released by the failed call
    assert scorer.score(2) == 4
