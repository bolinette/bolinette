from abc import ABC
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal, override

from peritype import FWrap, TWrap

from bolinette.core import meta

type HttpMethod = Literal["HEAD", "GET", "POST", "PUT", "PATCH", "DELETE"]


@dataclass(slots=True, frozen=True)
class EndpointProperties(ABC):
    path: str


@dataclass(slots=True, frozen=True)
class ChannelProperties(EndpointProperties): ...


@dataclass(slots=True)
class EndpointBucket[T: EndpointProperties]:
    KEY: ClassVar[str] = "__blnt_web_endpoint_bucket__"

    _endpoints: list[T] = field(default_factory=list[T], init=False)

    def add(self, route: T) -> None:
        self._endpoints.append(route)

    def __getitem__(self, index: int) -> T:
        return self._endpoints[index]

    @staticmethod
    def get_from_meta(obj: Any) -> "EndpointBucket[Any]":
        if meta.has(obj, EndpointBucket.KEY):
            bucket: EndpointBucket[Any] = meta.get(obj, EndpointBucket.KEY)
        else:
            bucket = EndpointBucket()
            meta.set(obj, EndpointBucket.KEY, bucket)
        return bucket


class PathParams(dict[str, str]):  # ruff: ignore[subclass-builtin]
    pass


@dataclass(slots=True, frozen=True)
class Endpoint(ABC):
    path: str

    @override
    def __repr__(self) -> str:
        return f"<Endpoint {self.path}>"


@dataclass(slots=True, frozen=True)
class Route(Endpoint):
    method: str
    controller: TWrap[Any]
    func: FWrap[..., Any]

    @property
    def owner(self) -> TWrap[Any]:
        return self.controller

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.func(*args, **kwargs)

    @override
    def __repr__(self) -> str:
        return f"<Route {self.method} {self.path} -> {self.func}>"


@dataclass(slots=True, frozen=True)
class Channel(Endpoint):
    topic: TWrap[Any]
    func: FWrap[..., Any]

    @property
    def owner(self) -> TWrap[Any]:
        return self.topic

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.func(*args, **kwargs)

    @override
    def __repr__(self) -> str:
        return f"<Channel {self.path} -> {self.func}>"
