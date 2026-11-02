from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Collection, Iterable, Sequence
from http import HTTPStatus
from typing import Any, ClassVar, Protocol

from escondite import Cache
from muotti import Mapper
from peritype import FWrap, TWrap, wrap_func, wrap_type
from peritype.collections import TypeMap
from soupape import AsyncInjector, post_init

from bolinette.core import Logger, meta
from bolinette.core.configuration import ConfigSection, CoreConfigSection
from bolinette.core.exceptions import InitError
from bolinette.web._endpoints._error_handler import DispatchErrorHandlerMeta
from bolinette.web._endpoints._objects import Endpoint, EndpointBucket, EndpointProperties
from bolinette.web._endpoints._tree import EndpointTree
from bolinette.web._utils import get_cls_attrs, instance_resolver
from bolinette.web.exceptions import DispatchError, ErrorResponseContent, WebErrorHandler


class EndpointDispatcher[E: Endpoint](ABC):
    def __init__(
        self,
        injector: AsyncInjector,
        logger: Logger[Any],
        core_section: ConfigSection[CoreConfigSection],
        mapper: Mapper,
    ) -> None:
        self.injector = injector
        self.logger = logger
        self.core_section = core_section
        self.mapper = mapper
        self.tree = EndpointTree[E]()
        self._dispatch_error_handlers = TypeMap[DispatchError, FWrap[..., Any]]()
        self._default_dispatch_error_handlers = TypeMap[DispatchError, FWrap[..., Any]]()

    @post_init
    def _init_default_dispatch_error_handlers(self) -> None:
        for error_t, handler in self._get_default_dispatch_error_handlers().items():
            self._default_dispatch_error_handlers.add(wrap_type(error_t), wrap_func(handler))

    @post_init
    def _init_dispatch_error_handlers(self, cache: Cache) -> None:
        handlers = cache.get(DispatchErrorHandlerMeta.KEY, hint=DispatchErrorHandlerMeta[Any], raises=False)
        for handler_meta in handlers:
            if handler_meta.error_tw in self._dispatch_error_handlers:
                raise InitError(
                    f"Dispatch error handler {handler_meta.handler}, "
                    f"error {handler_meta.error_tw} already has dispatch error handler "
                    f"{self._dispatch_error_handlers[handler_meta.error_tw]}, "
                    "only one dispatch error handler can be registered for an error"
                )
            self.add_dispatch_error_handler(handler_meta.error_tw, handler_meta.handler)

    @abstractmethod
    def _create_endpoint(
        self,
        owner: TWrap[Any],
        func: FWrap[..., Any],
        path: str,
        props: EndpointProperties,
    ) -> E | None: ...

    @abstractmethod
    def _get_default_dispatch_error_handlers(self) -> dict[type[DispatchError], Callable[..., Any]]: ...

    def add_endpoints(self, owner: TWrap[Any], owner_path: str) -> None:
        for attr in get_cls_attrs(owner.inner_type).values():
            if not meta.has(attr, EndpointBucket.KEY):
                continue
            bucket: EndpointBucket[EndpointProperties] = meta.get(attr, EndpointBucket.KEY)
            for props in bucket:
                path = self.join_paths(owner_path, props.path)
                endpoint = self._create_endpoint(owner, wrap_func(attr), path, props)
                if endpoint is not None:
                    self.tree.add(endpoint)

    def find_endpoints(self, path: str, path_params: dict[str, str]) -> list[E]:
        node = self.tree.get_node(path, path_params)
        if node is None:
            return []
        return node.endpoints

    def add_dispatch_error_handler(
        self,
        error_t: type[DispatchError] | TWrap[DispatchError],
        handler: Callable[..., Any] | FWrap[..., Any],
    ) -> None:
        if not isinstance(error_t, TWrap):
            error_t = wrap_type(error_t)
        if not isinstance(handler, FWrap):
            handler = wrap_func(handler)
        self._dispatch_error_handlers.add(error_t, handler)  # pyright: ignore[reportUnknownArgumentType]

    def find_dispatch_error_handler(self, error_t: type[DispatchError]) -> FWrap[..., Any] | None:
        error_tws = [wrap_type(cls) for cls in error_t.__mro__ if issubclass(cls, DispatchError)]
        for handlers in (self._dispatch_error_handlers, self._default_dispatch_error_handlers):
            for error_tw in error_tws:
                handler = handlers.get(error_tw)
                if handler is not None:
                    return handler
        return None

    async def call_dispatch_error_handler(self, scoped: AsyncInjector, error: DispatchError) -> Any:
        for cls in type(error).__mro__:
            if issubclass(cls, DispatchError):
                scoped.services.add_scoped(instance_resolver(cls, error))
        handler = self.find_dispatch_error_handler(type(error))
        if handler is None:
            raise error
        return await scoped.call(handler)

    def create_error_payload(self, err: Exception) -> tuple[HTTPStatus, ErrorResponseContent]:
        return WebErrorHandler.create_error_payload(err, self.core_section.value.debug)

    @staticmethod
    def join_paths(owner_path: str, endpoint_path: str) -> str:
        if not endpoint_path.startswith("/"):
            endpoint_path = "/".join(p for p in [owner_path.removesuffix("/"), endpoint_path] if p)
        if not endpoint_path.startswith("/"):
            endpoint_path = f"/{endpoint_path}"
        return endpoint_path

    @staticmethod
    def _get_bags[B: KeyedBag](bag_t: type[B], class_tw: TWrap[Any], endpoint_fw: FWrap[..., Any]) -> list[B]:
        bags: list[B] = []
        for obj in (class_tw.inner_type, endpoint_fw.func):
            if meta.has(obj, bag_t.KEY):
                bag: B = meta.get(obj, bag_t.KEY)
                bags.append(bag)
        return bags

    @staticmethod
    async def _resolve_middlewares[M: GenericMiddleware, MM: GenericMiddlewareMeta](
        mdlw_t: type[M],
        bags: "Iterable[GenericMiddlewareBag[MM]]",
        scoped: AsyncInjector,
    ) -> list[M]:
        metas: dict[TWrap[Any], MM] = {}
        for bag in bags:
            metas.update(reversed(bag.added.items()))
            for t in bag.removed:
                metas.pop(t, None)
        mdlws: list[M] = []
        for t, mdlw_meta in metas.items():
            mdlw: M = await scoped.require(t)
            mdlw.options(*mdlw_meta.args, **mdlw_meta.kwargs)
            mdlws.append(mdlw)
        return mdlws

    async def _run_chain(
        self,
        mdlws: "Sequence[GenericMiddleware]",
        scoped: AsyncInjector,
        terminal: Callable[[], Awaitable[Any]],
        index: int = 0,
    ) -> Any:
        async def _next_handle() -> Any:
            return await self._run_chain(mdlws, scoped, terminal, index + 1)

        if index >= len(mdlws):
            return await terminal()
        mdlw = mdlws[index]
        self.logger.debug("Calling middleware %s", mdlw.__class__.__qualname__)
        return await scoped.call(mdlw.handle, positional_args=[_next_handle])


class GenericMiddleware(Protocol):
    def options(self, *args: Any, **kwargs: Any) -> None: ...

    async def handle(self, next: Callable[[], Awaitable[Any]]) -> Any: ...


class GenericMiddlewareMeta(Protocol):
    @property
    def args(self) -> tuple[Any, ...]: ...

    @property
    def kwargs(self) -> dict[str, Any]: ...


class KeyedBag(Protocol):
    KEY: ClassVar[str]


class GenericMiddlewareBag[MM: GenericMiddlewareMeta](Protocol):
    @property
    def added(self) -> dict[TWrap[Any], MM]: ...

    @property
    def removed(self) -> Collection[TWrap[Any]]: ...
