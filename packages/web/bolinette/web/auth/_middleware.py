from collections.abc import Awaitable, Callable
from typing import Any

from soupape import AsyncInjector

from bolinette.web._abstract import RequestMetadata
from bolinette.web._utils import instance_resolver
from bolinette.web.auth._provider import AuthProviders
from bolinette.web.exceptions import BadRequestError, UnauthorizedError


class Authenticated:
    def __init__(self, injector: AsyncInjector, request: RequestMetadata, providers: AuthProviders) -> None:
        self.injector = injector
        self.request = request
        self.providers = providers
        self.query_param: str | None = None

    def options(self, *, query_param: str | None = None) -> None:
        self.query_param = query_param

    async def handle(self, next: Callable[[], Awaitable[Any]]) -> Any:
        user_info: Any = await self.providers.validate(self._get_token())
        self.injector.services.add_scoped(instance_resolver(type(user_info), user_info))
        return await next()

    def _get_token(self) -> str:
        token = ""
        if self.request.has_header("authorization"):
            header = self.request.get_header("authorization")
            if not header.startswith("Bearer "):
                raise BadRequestError("Auth token has to start with 'Bearer '", "auth.token.bad_format")
            token = header[len("Bearer ") :]
        elif self.query_param is not None:
            token = self.request.query_params.get(self.query_param, [""])[-1]
        if not token:
            raise UnauthorizedError("Unauthorized access to this resource", "unauthorized")
        return token
