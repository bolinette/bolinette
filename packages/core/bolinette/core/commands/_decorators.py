from collections.abc import Awaitable, Callable
from typing import Any, overload

from escondite import Cache
from saihai import command as _command

from bolinette.core.commands._meta import RUN_STARTUP_EXTRA


@overload
def command[**P](
    func: Callable[P, Awaitable[int | None]],
    name: str,
    summary: str,
    /,
    *,
    cache: Cache | None = None,
    run_startup: bool = True,
) -> Callable[P, Awaitable[int | None]]: ...
@overload
def command[**P](
    name: str,
    summary: str,
    /,
    *,
    cache: Cache | None = None,
    run_startup: bool = True,
) -> Callable[..., Callable[P, Awaitable[int | None]]]: ...
def command(*args: Any, cache: Cache | None = None, run_startup: bool = True) -> Any:
    return _command(*args, cache=cache, **{RUN_STARTUP_EXTRA: run_startup})
