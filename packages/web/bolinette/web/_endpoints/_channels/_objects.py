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


class WebSocketConnection:
    def __init__(
        self,
        path: str = "",
        headers: dict[str, str] | None = None,
        query_params: dict[str, list[str]] | None = None,
    ) -> None:
        self.path = path
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.query_params = query_params or {}

    def has_header(self, key: str, /) -> bool:
        return key.lower() in self.headers

    def get_header(self, key: str, /) -> str:
        return self.headers[key.lower()]
