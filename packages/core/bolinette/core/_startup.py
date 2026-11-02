from collections.abc import Callable
from typing import Any, overload

from escondite import Cache

STARTUP_CACHE_KEY = "__blnt_core_startup__"


@overload
def startup[**P, T](func: Callable[P, T], /, *, cache: Cache | None = None) -> Callable[P, T]: ...
@overload
def startup[**P, T](*, cache: Cache | None = None) -> Callable[[Callable[P, T]], Callable[P, T]]: ...
def startup(*args: Any, cache: Cache | None = None) -> Any:
    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        Cache.with_fallback(cache).add(STARTUP_CACHE_KEY, func)
        return func

    match args:
        case ():
            return decorator
        case (func,):
            return decorator(func)
        case _:
            raise TypeError(args)


def get_startup_functions(cache: Cache) -> set[Callable[..., Any]]:
    return cache.get(STARTUP_CACHE_KEY, raises=False)
