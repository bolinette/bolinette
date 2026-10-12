from collections.abc import Callable

from escondite import Cache

from bolinette.core import meta
from bolinette.web._endpoints import ChannelProperties, EndpointBucket
from bolinette.web._endpoints._channels._objects import WebSocketTopic, WebSocketTopicMeta


def topic[TopicT: WebSocketTopic](
    path: str,
    /,
    *,
    cache: Cache | None = None,
) -> Callable[[type[TopicT]], type[TopicT]]:
    def decorator(cls: type[TopicT]) -> type[TopicT]:
        meta.set(cls, WebSocketTopicMeta.KEY, WebSocketTopicMeta(path))
        Cache.with_fallback(cache).add(WebSocketTopicMeta.KEY, cls)
        return cls

    return decorator


def channel[**FuncP, FuncT](
    path: str,
    /,
) -> Callable[[Callable[FuncP, FuncT]], Callable[FuncP, FuncT]]:
    def decorator(func: Callable[FuncP, FuncT]) -> Callable[FuncP, FuncT]:
        bucket = EndpointBucket.get_from_meta(func)
        bucket.add(ChannelProperties(path))
        return func

    return decorator
