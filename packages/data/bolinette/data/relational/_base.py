from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar, overload

from escondite import Cache
from sqlalchemy.orm import DeclarativeBase

from bolinette.core import meta


@dataclass(frozen=True, slots=True)
class DeclarativeMeta:
    KEY: ClassVar[str] = "__blnt_data_base_meta__"

    name: str


def get_declarative_bases(cache: Cache, name: str) -> list[type[DeclarativeBase]]:
    bases: list[type[DeclarativeBase]] = []
    for base in cache.get(DeclarativeMeta.KEY, hint=type[DeclarativeBase], raises=False):
        base_meta: DeclarativeMeta = meta.get(base, DeclarativeMeta.KEY)
        if base_meta.name == name:
            bases.append(base)
    return bases


@overload
def declarative_base[T: DeclarativeBase](cls: type[T], name: str, /, *, cache: Cache | None = None) -> type[T]: ...
@overload
def declarative_base[T: DeclarativeBase](
    name: str, /, *, cache: Cache | None = None
) -> Callable[[type[T]], type[T]]: ...
def declarative_base(*args: Any, cache: Cache | None = None) -> Any:
    match args:
        case (cls, str() as name):
            pass
        case (str() as name,):
            cls = None
        case _:
            raise TypeError(args)

    def decorator(cls: type[Any]) -> type[Any]:
        meta.set(cls, DeclarativeMeta.KEY, DeclarativeMeta(name))
        Cache.with_fallback(cache).add(DeclarativeMeta.KEY, cls)
        return cls

    if cls is not None:
        return decorator(cls)
    return decorator
