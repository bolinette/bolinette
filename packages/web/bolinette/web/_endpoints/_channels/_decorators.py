from collections.abc import Callable
from typing import Any, overload

from escondite import Cache

from bolinette.core import meta
from bolinette.web._endpoints import ChannelProperties, EndpointBucket
from bolinette.web._endpoints._channels._objects import WebSocketTopic, WebSocketTopicMeta


@overload
def topic[TopicT: WebSocketTopic](
    cls: type[TopicT],
    path: str,
    /,
    *,
    cache: Cache | None = None,
) -> type[TopicT]: ...
@overload
def topic[TopicT: WebSocketTopic](
    path: str,
    /,
    *,
    cache: Cache | None = None,
) -> Callable[[type[TopicT]], type[TopicT]]: ...
def topic(*args: Any, cache: Cache | None = None) -> Any:
    match args:
        case (cls, str() as path):
            pass
        case (str() as path,):
            cls = None
        case _:
            raise TypeError(args)

    def decorator(cls: type[Any]) -> type[Any]:
        meta.set(cls, WebSocketTopicMeta.KEY, WebSocketTopicMeta(path))
        Cache.with_fallback(cache).add(WebSocketTopicMeta.KEY, cls)
        return cls

    if cls is not None:
        return decorator(cls)
    return decorator


@overload
def channel[**FuncP, FuncT](
    func: Callable[FuncP, FuncT],
    path: str,
    /,
) -> Callable[FuncP, FuncT]: ...
@overload
def channel[**FuncP, FuncT](
    path: str,
    /,
) -> Callable[[Callable[FuncP, FuncT]], Callable[FuncP, FuncT]]: ...
def channel(*args: Any) -> Any:
    match args:
        case (func, str() as path):
            pass
        case (str() as path,):
            func = None
        case _:
            raise TypeError(args)

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        bucket = EndpointBucket.get_from_meta(func)
        bucket.add(ChannelProperties(path))
        return func

    if func is not None:
        return decorator(func)
    return decorator
