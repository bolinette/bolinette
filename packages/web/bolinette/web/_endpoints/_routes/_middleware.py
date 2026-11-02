from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, overload, runtime_checkable

from peritype import TWrap, wrap_type

from bolinette.core import meta

if TYPE_CHECKING:
    from bolinette.web._endpoints._routes import Controller


@runtime_checkable
class Middleware[**MdlwInitP](Protocol):
    def options(self, *args: MdlwInitP.args, **kwargs: MdlwInitP.kwargs) -> None: ...

    async def handle(self, next: Callable[[], Awaitable[Any]]) -> Any: ...


@dataclass(frozen=True, slots=True)
class MiddlewareMeta:
    args: tuple[Any, ...]
    kwargs: dict[str, Any]


@dataclass(frozen=True, slots=True)
class MiddlewareBag:
    KEY: ClassVar[str] = "__blnt_web_middleware_bag__"

    added: dict[TWrap[Any], MiddlewareMeta] = field(default_factory=dict[TWrap[Any], MiddlewareMeta])
    removed: list[TWrap[Any]] = field(default_factory=list[TWrap[Any]])


def _get_bag(obj: Any) -> MiddlewareBag:
    if meta.has(obj, MiddlewareBag.KEY):
        existing: MiddlewareBag = meta.get(obj, MiddlewareBag.KEY)
        return existing
    bag = MiddlewareBag()
    meta.set(obj, MiddlewareBag.KEY, bag)
    return bag


def _is_middleware(obj: Any) -> bool:
    return isinstance(obj, type) and issubclass(obj, Middleware)


@overload
def with_middleware[CtrlT: Controller | Callable[..., Any], **MdlwInitP](
    middleware: type[Middleware[MdlwInitP]],
    /,
    *args: MdlwInitP.args,
    **kwargs: MdlwInitP.kwargs,
) -> Callable[[CtrlT], CtrlT]: ...
@overload
def with_middleware[CtrlT: Controller | Callable[..., Any], **MdlwInitP](
    target: CtrlT,
    middleware: type[Middleware[MdlwInitP]],
    /,
    *args: MdlwInitP.args,
    **kwargs: MdlwInitP.kwargs,
) -> CtrlT: ...
def with_middleware(*args: Any, **kwargs: Any) -> Any:
    match args:
        case (middleware, *options) if _is_middleware(middleware):
            target = None
        case (target, middleware, *options) if _is_middleware(middleware):
            pass
        case _:
            raise TypeError(args)

    def decorator(func: Any) -> Any:
        bag = _get_bag(func)
        bag.added[wrap_type(middleware)] = MiddlewareMeta(tuple(options), kwargs)
        return func

    if target is not None:
        return decorator(target)
    return decorator


@overload
def without_middleware[CtrlT: Controller | Callable[..., Any]](
    middleware: type[Middleware[...]],
    /,
) -> Callable[[CtrlT], CtrlT]: ...
@overload
def without_middleware[CtrlT: Controller | Callable[..., Any]](
    target: CtrlT,
    middleware: type[Middleware[...]],
    /,
) -> CtrlT: ...
def without_middleware(*args: Any) -> Any:
    match args:
        case (middleware,):
            target = None
        case (target, middleware):
            pass
        case _:
            raise TypeError(args)

    def decorator(func: Any) -> Any:
        bag = _get_bag(func)
        bag.removed.append(wrap_type(middleware))
        return func

    if target is not None:
        return decorator(target)
    return decorator
