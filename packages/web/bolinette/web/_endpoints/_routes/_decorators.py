from collections.abc import Callable

from escondite import Cache

from bolinette.core import meta
from bolinette.web._endpoints import EndpointBucket, HttpMethod
from bolinette.web._endpoints._routes._objects import Controller, ControllerMeta, RouteProperties


def controller[CtrlT: Controller](
    path: str,
    /,
    *,
    cache: Cache | None = None,
) -> Callable[[type[CtrlT]], type[CtrlT]]:
    def decorator(cls: type[CtrlT]) -> type[CtrlT]:
        meta.set(cls, ControllerMeta.KEY, ControllerMeta(path))
        Cache.with_fallback(cache).add(ControllerMeta.KEY, cls)
        return cls

    return decorator


def route[**FuncP, FuncT](
    method: HttpMethod,
    path: str,
    /,
) -> Callable[[Callable[FuncP, FuncT]], Callable[FuncP, FuncT]]:
    def decorator(func: Callable[FuncP, FuncT]) -> Callable[FuncP, FuncT]:
        bucket = EndpointBucket.get_from_meta(func)
        bucket.add(RouteProperties(path, method))
        return func

    return decorator


def get[**FuncP, FuncT](path: str, /) -> Callable[[Callable[FuncP, FuncT]], Callable[FuncP, FuncT]]:
    return route("GET", path)


def post[**FuncP, FuncT](path: str, /) -> Callable[[Callable[FuncP, FuncT]], Callable[FuncP, FuncT]]:
    return route("POST", path)


def put[**FuncP, FuncT](path: str, /) -> Callable[[Callable[FuncP, FuncT]], Callable[FuncP, FuncT]]:
    return route("PUT", path)


def patch[**FuncP, FuncT](path: str, /) -> Callable[[Callable[FuncP, FuncT]], Callable[FuncP, FuncT]]:
    return route("PATCH", path)


def delete[**FuncP, FuncT](path: str, /) -> Callable[[Callable[FuncP, FuncT]], Callable[FuncP, FuncT]]:
    return route("DELETE", path)
