from dataclasses import dataclass
from typing import ClassVar, Protocol

from bolinette.web._endpoints import EndpointProperties
from bolinette.web._endpoints._objects import HttpMethod


class Controller(Protocol):
    pass


@dataclass
class ControllerMeta:
    KEY: ClassVar[str] = "__blnt_web_controller_meta__"

    path: str


@dataclass(slots=True, frozen=True)
class RouteProperties(EndpointProperties):
    method: HttpMethod
