from typing import Any, Literal, TypedDict

type SocketContent = int | float | bool | str | list[SocketContent] | dict[str, SocketContent]


class ChannelSubscribeRequest(TypedDict):
    action: Literal["sub"]
    path: str


class ChannelUnsubscribeRequest(TypedDict):
    action: Literal["unsub"]
    path: str


class ChannelSendRequest[D: SocketContent](TypedDict):
    action: Literal["send"]
    path: str
    data: D


class ChannelCloseRequest(TypedDict):
    action: Literal["close"]


type ChannelRequest = (
    ChannelSubscribeRequest | ChannelUnsubscribeRequest | ChannelSendRequest[Any] | ChannelCloseRequest
)
