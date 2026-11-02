from dataclasses import dataclass
from typing import Any, Literal

type SocketContent = int | float | bool | str | list[SocketContent] | dict[str, SocketContent]

type BuiltinChannelAction = Literal["sub", "unsub", "send", "close"]


@dataclass(slots=True, frozen=True)
class PathActionPayload:
    path: str


@dataclass(slots=True, frozen=True)
class SendActionPayload:
    path: str
    data: Any | None
