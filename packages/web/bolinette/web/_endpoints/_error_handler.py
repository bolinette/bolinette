from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar, overload

from escondite import Cache
from peritype import FWrap, TWrap, wrap_func, wrap_type

from bolinette.web.exceptions import DispatchError


@dataclass(slots=True, frozen=True)
class DispatchErrorHandlerMeta[T: DispatchError]:
    KEY: ClassVar[str] = "__blnt_web_dispatch_error_handler__"

    error_tw: TWrap[T]
    handler: FWrap[..., Any]


@overload
def dispatch_error_handler[**P, T](
    error_t: type[DispatchError],
    /,
    *,
    cache: Cache | None = None,
) -> Callable[[Callable[P, T]], Callable[P, T]]: ...
@overload
def dispatch_error_handler[**P, T](
    error_t: type[DispatchError],
    handler: Callable[P, T],
    /,
    *,
    cache: Cache | None = None,
) -> Callable[P, T]: ...
def dispatch_error_handler(
    *args: Any,
    cache: Cache | None = None,
) -> Any:
    match args:
        case (error_t,):
            _handler = None
        case (error_t, _handler):
            pass
        case _:
            raise TypeError(args)

    def decorator(handler: Callable[..., Any]) -> Callable[..., Any]:
        Cache.with_fallback(cache).add(
            DispatchErrorHandlerMeta.KEY,
            DispatchErrorHandlerMeta(wrap_type(error_t), wrap_func(handler)),
        )
        return handler

    if _handler is None:
        return decorator
    return decorator(_handler)
