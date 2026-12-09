from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar, overload, override

from escondite import Cache
from muotti import Mapper
from peritype import FWrap, TWrap, wrap_func
from soupape.extension import AnnotatedResolutionFunction, ResolutionContext

from bolinette.web._endpoints._resolution import map_payload, required_type


@dataclass(slots=True, frozen=True)
class ChannelAction:
    KEY: ClassVar[str] = "__blnt_web_channel_action__"

    name: str
    func: FWrap[..., Any]
    gated: bool = True

    @property
    def owner(self) -> TWrap[Any] | None:
        return None


@dataclass(slots=True, frozen=True)
class ActionRequest:
    action: ChannelAction
    content: dict[str, Any]


class ActionPayload(AnnotatedResolutionFunction):
    @override
    def __resolve__(self, context: ResolutionContext, request: ActionRequest, mapper: Mapper) -> Any:
        required = required_type(context, "action payload")
        return map_payload(mapper, request.content, required, request.action)


@overload
def channel_action[**P, T](
    name: str,
    /,
    *,
    gated: bool = True,
    cache: Cache | None = None,
) -> Callable[[Callable[P, T]], Callable[P, T]]: ...
@overload
def channel_action[**P, T](
    name: str,
    handler: Callable[P, T],
    /,
    *,
    gated: bool = True,
    cache: Cache | None = None,
) -> Callable[P, T]: ...
def channel_action(
    *args: Any,
    gated: bool = True,
    cache: Cache | None = None,
) -> Any:
    match args:
        case (str() as name,):
            func = None
        case (str() as name, func):
            pass
        case _:
            raise TypeError(args)

    def decorator(handler: Callable[..., Any]) -> Callable[..., Any]:
        Cache.with_fallback(cache).add(ChannelAction.KEY, ChannelAction(name, wrap_func(handler), gated))
        return handler

    if func is None:
        return decorator
    return decorator(func)
