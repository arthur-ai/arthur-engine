import threading
from functools import wraps
from typing import Callable

from custom_types import P, T

_locks: dict[str, threading.Lock] = {}


def one_caller_at_a_time(model: str) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """Run the decorated method for one caller at a time, across every thread and instance.

    The scorers share one copy of each local model. A Hugging Face tokenizer raises
    "RuntimeError: Already borrowed" when two threads use it at once, and the rule then
    comes back as unavailable. Methods that use the same model name the same lock.
    """
    lock = _locks.setdefault(model, threading.Lock())

    def decorator(func: Callable[P, T]) -> Callable[P, T]:
        @wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            with lock:
                return func(*args, **kwargs)

        return wrapper

    return decorator
