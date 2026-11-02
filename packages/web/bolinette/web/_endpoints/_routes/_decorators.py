from collections.abc import Callable
from typing import Any, cast, overload

from escondite import Cache

from bolinette.core import meta
from bolinette.web._endpoints import EndpointBucket, HttpMethod
from bolinette.web._endpoints._routes._objects import Controller, ControllerMeta, RouteProperties


@overload
def controller[CtrlT: Controller](
    cls: type[CtrlT],
    path: str,
    /,
    *,
    cache: Cache | None = None,
) -> type[CtrlT]: ...
@overload
def controller[CtrlT: Controller](
    path: str,
    /,
    *,
    cache: Cache | None = None,
) -> Callable[[type[CtrlT]], type[CtrlT]]: ...
def controller(*args: Any, cache: Cache | None = None) -> Any:
    match args:
        case (cls, str() as path):
            pass
        case (str() as path,):
            cls = None
        case _:
            raise TypeError(args)

    def decorator(cls: type[Any]) -> type[Any]:
        meta.set(cls, ControllerMeta.KEY, ControllerMeta(path))
        Cache.with_fallback(cache).add(ControllerMeta.KEY, cls)
        return cls

    if cls is not None:
        return decorator(cls)
    return decorator


@overload
def route[**FuncP, FuncT](
    func: Callable[FuncP, FuncT],
    method: HttpMethod,
    path: str,
    /,
) -> Callable[FuncP, FuncT]: ...
@overload
def route[**FuncP, FuncT](
    method: HttpMethod,
    path: str,
    /,
) -> Callable[[Callable[FuncP, FuncT]], Callable[FuncP, FuncT]]: ...
def route(*args: Any) -> Any:
    match args:
        case (func, str() as method, str() as path):
            pass
        case (str() as method, str() as path):
            func = None
        case _:
            raise TypeError(args)

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        bucket = EndpointBucket.get_from_meta(func)
        bucket.add(RouteProperties(path, cast(HttpMethod, method)))
        return func

    if func is not None:
        return decorator(func)
    return decorator


def _method_route(method: HttpMethod, args: tuple[Any, ...]) -> Any:
    match args:
        case (func, str() as path):
            return route(func, method, path)
        case (str() as path,):
            return route(method, path)
        case _:
            raise TypeError(args)


@overload
def get[**FuncP, FuncT](func: Callable[FuncP, FuncT], path: str, /) -> Callable[FuncP, FuncT]: ...
@overload
def get[**FuncP, FuncT](path: str, /) -> Callable[[Callable[FuncP, FuncT]], Callable[FuncP, FuncT]]: ...
def get(*args: Any) -> Any:
    return _method_route("GET", args)


@overload
def post[**FuncP, FuncT](func: Callable[FuncP, FuncT], path: str, /) -> Callable[FuncP, FuncT]: ...
@overload
def post[**FuncP, FuncT](path: str, /) -> Callable[[Callable[FuncP, FuncT]], Callable[FuncP, FuncT]]: ...
def post(*args: Any) -> Any:
    return _method_route("POST", args)


@overload
def put[**FuncP, FuncT](func: Callable[FuncP, FuncT], path: str, /) -> Callable[FuncP, FuncT]: ...
@overload
def put[**FuncP, FuncT](path: str, /) -> Callable[[Callable[FuncP, FuncT]], Callable[FuncP, FuncT]]: ...
def put(*args: Any) -> Any:
    return _method_route("PUT", args)


@overload
def patch[**FuncP, FuncT](func: Callable[FuncP, FuncT], path: str, /) -> Callable[FuncP, FuncT]: ...
@overload
def patch[**FuncP, FuncT](path: str, /) -> Callable[[Callable[FuncP, FuncT]], Callable[FuncP, FuncT]]: ...
def patch(*args: Any) -> Any:
    return _method_route("PATCH", args)


@overload
def delete[**FuncP, FuncT](func: Callable[FuncP, FuncT], path: str, /) -> Callable[FuncP, FuncT]: ...
@overload
def delete[**FuncP, FuncT](path: str, /) -> Callable[[Callable[FuncP, FuncT]], Callable[FuncP, FuncT]]: ...
def delete(*args: Any) -> Any:
    return _method_route("DELETE", args)
