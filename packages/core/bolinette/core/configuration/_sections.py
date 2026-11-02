from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar, Literal, overload

from bolinette.core import meta
from bolinette.core.mapping import BolinetteModel


class LoggingConfig(BolinetteModel):
    level: Literal["CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"]


class StreamLoggingConfig(LoggingConfig):
    type: Literal["stderr"]
    color: bool = False


class FileLoggingConfig(LoggingConfig):
    type: Literal["file"]
    path: str


class CoreConfigSection(BolinetteModel):
    debug: bool = False
    logging: list[StreamLoggingConfig | FileLoggingConfig] | None = None


@dataclass(frozen=True, slots=True)
class ConfigSectionMeta:
    META_KEY: ClassVar[str] = "__blnt_config_section_meta__"

    name: str


@dataclass(frozen=True, slots=True)
class ConfigSection[T: BolinetteModel]:
    type: type[T]
    name: str
    value: T


def _set_env_meta(cls: type[Any], name: str) -> None:
    meta.set(cls, ConfigSectionMeta.META_KEY, ConfigSectionMeta(name))


@overload
def config_section[EnvT](cls: type[EnvT], name: str, /) -> type[EnvT]: ...
@overload
def config_section[EnvT](name: str, /) -> Callable[[type[EnvT]], type[EnvT]]: ...
def config_section(*args: Any) -> Any:
    match args:
        case (str() as name,):

            def decorator(cls: type[Any]) -> type[Any]:
                _set_env_meta(cls, name)
                return cls

            return decorator
        case (cls, str() as name):
            _set_env_meta(cls, name)
            return cls
        case _:
            raise TypeError
