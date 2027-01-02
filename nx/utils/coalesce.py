"""This module provides a Coalescer class that prevent multiple identical,
concurrent asynchronous operations from being executed simultaneously.

If you invoke an async function (e.g., fetch_data(id=1)) through the Coalescer instance,
and another call to fetch_data(id=1) is already in progress, the Coalescer ensures
that the second (and any subsequent identical) call will simply await the result
of the first, ongoing operation, rather than initiating a new, redundant execution.

In essence: It's a smart wrapper for async functions that says:

> If I'm already doing this exact same thing,  don't start it again.
> Just wait for the one already running to finish and share its result.

Cancelling a caller only stops its own waiting. The operation runs to the end,
even when no caller is left.

## Example usage:

```
async def fetch_data(item_id: int):
    print(f"Fetching data for {item_id}...")
    await asyncio.sleep(2) # Simulate network call
    return f"Data for {item_id}"

coalescer = Coalescer()

# These calls will be coalesced if made close together

task1 = asyncio.create_task(coalescer(fetch_data, item_id=1))
task2 = asyncio.create_task(coalescer(fetch_data, item_id=1)) # Will use task1's future
task3 = asyncio.create_task(coalescer(fetch_data, item_id=2)) # New actual call

result1 = await task1
result2 = await task2
result3 = await task3
print(result1, result2, result3)
```
"""

import asyncio
import hashlib
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar


def _func_identity(func: Callable[..., Any]) -> str:
    """Identify a callable stably across repeated lookups.

    Bound methods are rebuilt on every attribute access, so `id(obj.method)`
    differs each time and identical calls would never coalesce. Key those on
    the underlying function plus the instance instead. Plain functions keep
    using id(), which distinguishes closures that share a qualname.
    """
    target = getattr(func, "__self__", None)
    if target is None:
        return str(id(func))
    return f"{id(target)}:{id(func.__func__)}"  # type: ignore[attr-defined]


def _hash_args(func: Callable[..., Any], *args: Any, **kwargs: Any) -> str:
    """Generates a hash from the function arguments and keyword arguments."""
    func_id = _func_identity(func)
    arg_str = str(args)
    kw = [(k, v) for k, v in sorted(kwargs.items()) if not k.startswith("_")]
    kwarg_str = str(kw)
    combined_str = arg_str + kwarg_str + func_id
    return hashlib.md5(combined_str.encode()).hexdigest()  # noqa: S324


T = TypeVar("T")


class Coalescer[T]:
    _instance: "Coalescer[Any] | None" = None
    current_futures: dict[str, asyncio.Task[T]]

    def __new__(cls) -> "Coalescer[Any]":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance.current_futures = {}
        return cls._instance

    async def __call__(
        self,
        func: Callable[..., Coroutine[Any, Any, T]],
        *args: Any,
        **kwargs: Any,
    ) -> T:
        key = _hash_args(func, *args, **kwargs)
        task = self.current_futures.get(key)
        if task is None:
            task = asyncio.create_task(func(*args, **kwargs))
            self.current_futures[key] = task

            # The key is built from ids: _refs keeps these objects alive, so
            # the ids can't be reused while the task runs
            def release(_: asyncio.Task[T], _refs: Any = (func, args, kwargs)) -> None:
                self.current_futures.pop(key)

            task.add_done_callback(release)
        # A cancelled caller must not cancel the others: wait() leaves the task
        # running. So does shield(), but on Python 3.14 it also reports the
        # task's error as unhandled when another caller did receive it.
        await asyncio.wait([task])
        return task.result()


coalesce = Coalescer()
