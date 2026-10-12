from dataclasses import dataclass
from typing import Any, ClassVar, Protocol


class WebSocketTopic(Protocol):
    pass


@dataclass(slots=True, frozen=True)
class WebSocketTopicMeta:
    KEY: ClassVar[str] = "__blnt_web_ws_topic_meta__"

    path: str


@dataclass(slots=True, frozen=True)
class IncomingMessage:
    path: str
    data: Any
