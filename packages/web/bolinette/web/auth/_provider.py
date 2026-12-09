import base64
import json
from collections.abc import Callable, Collection
from typing import Any, ClassVar, Protocol, cast, overload

from escondite import Cache
from soupape import AsyncInjector

from bolinette.core.exceptions import InitError
from bolinette.web.exceptions import UnauthorizedError


class AuthProvider(Protocol):
    @property
    def key_ids(self) -> Collection[str]: ...

    def validate(self, token: str) -> Any: ...


class AuthProviderMeta:
    KEY: ClassVar[str] = "__blnt_web_auth_provider__"


@overload
def auth_provider[T: AuthProvider](cls: type[T], /, *, cache: Cache | None = None) -> type[T]: ...
@overload
def auth_provider[T: AuthProvider](*, cache: Cache | None = None) -> Callable[[type[T]], type[T]]: ...
def auth_provider(*args: Any, cache: Cache | None = None) -> Any:
    def decorator(cls: Any) -> Any:
        Cache.with_fallback(cache).add(AuthProviderMeta.KEY, cls)
        return cls

    match args:
        case ():
            return decorator
        case (cls,):
            return decorator(cls)
        case _:
            raise TypeError(args)


def read_key_id(token: str) -> str | None:
    segment = token.split(".", 1)[0]
    try:
        header: Any = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
    except ValueError:
        return None
    if not isinstance(header, dict):
        return None
    kid = cast(dict[str, Any], header).get("kid")
    return kid if isinstance(kid, str) else None


class AuthProviders:
    def __init__(self, cache: Cache, injector: AsyncInjector) -> None:
        self._injector = injector
        self._classes: list[type[AuthProvider]] = list(
            cache.get(AuthProviderMeta.KEY, hint=type[AuthProvider], raises=False)
        )
        self._providers: dict[str, AuthProvider] | None = None

    def add_provider(self, cls: type[AuthProvider]) -> None:
        if cls not in self._classes:
            self._classes.append(cls)
        self._providers = None

    async def get_providers(self) -> dict[str, AuthProvider]:
        if self._providers is None:
            providers: dict[str, AuthProvider] = {}
            for cls in self._classes:
                provider: AuthProvider = await self._injector.require(cls)
                for kid in provider.key_ids:
                    if kid in providers:
                        raise InitError(
                            f"Auth providers {type(providers[kid]).__qualname__} and {cls.__qualname__} "
                            f"both declare the key id '{kid}'"
                        )
                    providers[kid] = provider
            self._providers = providers
        return self._providers

    async def validate(self, token: str) -> Any:
        kid = read_key_id(token)
        provider = None if kid is None else (await self.get_providers()).get(kid)
        if provider is None:
            raise UnauthorizedError("Auth token could not be verified", "auth.token.unverified")
        return provider.validate(token)
