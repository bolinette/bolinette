from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, TypeGuard, overload, runtime_checkable

from peritype import TWrap, wrap_type

from bolinette.core import meta

if TYPE_CHECKING:
    from bolinette.web._endpoints._channels._objects import WebSocketTopic


@runtime_checkable
class ChannelGate[**GateInitP](Protocol):
    def options(self, *args: GateInitP.args, **kwargs: GateInitP.kwargs) -> None: ...

    async def handle(self, next: Callable[[], Awaitable[Any]]) -> Any: ...


@dataclass(frozen=True, slots=True)
class ChannelGateMeta:
    args: tuple[Any, ...]
    kwargs: dict[str, Any]


class ChannelGateActionBag:
    def __init__(self) -> None:
        self.added: dict[TWrap[Any], ChannelGateMeta] = {}
        self.removed: list[TWrap[Any]] = []


class ChannelGateBag:
    KEY: ClassVar[str] = "__blnt_web_gate_bag__"

    def __init__(self) -> None:
        self.actions: dict[str, ChannelGateActionBag] = {}

    def for_action(self, action: str) -> ChannelGateActionBag:
        return self.actions.setdefault(action, ChannelGateActionBag())


def _get_bag(obj: Any) -> ChannelGateBag:
    if meta.has(obj, ChannelGateBag.KEY):
        return meta.get(obj, ChannelGateBag.KEY)
    bag = ChannelGateBag()
    meta.set(obj, ChannelGateBag.KEY, bag)
    return bag


def _is_gate(obj: Any) -> TypeGuard[ChannelGate[...]]:
    return isinstance(obj, type) and issubclass(obj, ChannelGate)


def _to_actions(actions: str | Collection[str]) -> Collection[str]:
    if not isinstance(actions, str):
        return actions
    return [actions]


@overload
def with_gate[TopicT: WebSocketTopic | Callable[..., Any], **GateInitP](
    actions: str | Collection[str],
    gate: type[ChannelGate[GateInitP]],
    /,
    *args: GateInitP.args,
    **kwargs: GateInitP.kwargs,
) -> Callable[[TopicT], TopicT]: ...
@overload
def with_gate[TopicT: WebSocketTopic | Callable[..., Any], **GateInitP](
    target: TopicT,
    actions: str | Collection[str],
    gate: type[ChannelGate[GateInitP]],
    /,
    *args: GateInitP.args,
    **kwargs: GateInitP.kwargs,
) -> TopicT: ...
def with_gate(*args: Any, **kwargs: Any) -> Any:
    match args:
        case (actions, gate, *options) if _is_gate(gate):
            target = None
        case (target, actions, gate, *options) if _is_gate(gate):
            pass
        case _:
            raise TypeError(args)

    def decorator(func: Any) -> Any:
        bag = _get_bag(func)
        for action in _to_actions(actions):
            bag.for_action(action).added[wrap_type(gate)] = ChannelGateMeta(tuple(options), kwargs)
        return func

    if target is not None:
        return decorator(target)
    return decorator


@overload
def without_gate[TopicT: WebSocketTopic | Callable[..., Any]](
    actions: str | Collection[str],
    gate: type[ChannelGate[...]],
    /,
) -> Callable[[TopicT], TopicT]: ...
@overload
def without_gate[TopicT: WebSocketTopic | Callable[..., Any]](
    target: TopicT,
    actions: str | Collection[str],
    gate: type[ChannelGate[...]],
    /,
) -> TopicT: ...
def without_gate(*args: Any) -> Any:
    match args:
        case (actions, gate):
            target = None
        case (target, actions, gate):
            pass
        case _:
            raise TypeError(args)

    def decorator(func: Any) -> Any:
        bag = _get_bag(func)
        for action in _to_actions(actions):
            bag.for_action(action).removed.append(wrap_type(gate))
        return func

    if target is not None:
        return decorator(target)
    return decorator
