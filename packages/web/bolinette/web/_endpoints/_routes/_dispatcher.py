from collections.abc import Callable
from http import HTTPStatus
from typing import Any, override

from escondite import Cache
from muotti import Mapper
from peritype import FWrap, TWrap, wrap_type
from soupape import AsyncInjector, post_init

from bolinette.core import Logger, meta
from bolinette.core.configuration import ConfigSection, CoreConfigSection
from bolinette.web._abstract import Request, Response, ResponseState
from bolinette.web._endpoints import EndpointDispatcher, EndpointProperties, PathParams, Route
from bolinette.web._endpoints._routes._data import ResponseData
from bolinette.web._endpoints._routes._middleware import Middleware, MiddlewareBag
from bolinette.web._endpoints._routes._objects import Controller, ControllerMeta, RouteProperties
from bolinette.web._endpoints._routes._writer import ResponseWriter
from bolinette.web._headers import HttpHeaders
from bolinette.web._utils import instance_resolver
from bolinette.web.exceptions import (
    DispatchError,
    ErrorResponseContent,
    MethodNotAllowedDispatchError,
    RouteNotFoundDispatchError,
)


class RouteDispatcher(EndpointDispatcher[Route]):
    def __init__(
        self,
        injector: AsyncInjector,
        logger: "Logger[RouteDispatcher]",
        core_section: ConfigSection[CoreConfigSection],
        mapper: Mapper,
    ) -> None:
        super().__init__(injector, logger, core_section, mapper)

    @post_init
    def _init_controllers(self, cache: Cache) -> None:
        for ctrl_cls in cache.get(ControllerMeta.KEY, hint=type[Controller], raises=False):
            ctrl_meta: ControllerMeta = meta.get(ctrl_cls, ControllerMeta.KEY)
            self.add_controller(wrap_type(ctrl_cls), ctrl_meta.path)

    @override
    def _get_default_dispatch_error_handlers(self) -> dict[type[DispatchError], Callable[..., Any]]:
        return {
            RouteNotFoundDispatchError: self._handle_route_not_found,
            MethodNotAllowedDispatchError: self._handle_method_not_allowed,
        }

    def add_controller(self, ctrl: TWrap[Any], path: str) -> None:
        self.add_endpoints(ctrl, path)

    @override
    def _create_endpoint(
        self,
        owner: TWrap[Any],
        func: FWrap[..., Any],
        path: str,
        props: EndpointProperties,
    ) -> Route | None:
        if not isinstance(props, RouteProperties):
            return None
        return Route(path, props.method, owner, func)

    def add_route(
        self,
        ctrl: TWrap[Any],
        controller_path: str,
        route_func: FWrap[..., Any],
        method: str,
        route_path: str,
    ) -> None:
        self.tree.add(Route(self.join_paths(controller_path, route_path), method, ctrl, route_func))

    async def dispatch(self, request: Request, response: Response) -> None:
        endpoints = self.find_endpoints(request.path, request.path_params)
        if not endpoints:
            await self._handle_dispatch_error(RouteNotFoundDispatchError(request.path), request, response)
        else:
            endpoint = next((e for e in endpoints if e.method == request.method), None)
            if endpoint is None:
                error = MethodNotAllowedDispatchError(request.path, request.method)
                await self._handle_dispatch_error(error, request, response)
            else:
                await self._handle_request(endpoint, request, response)

    async def _handle_request(self, route: Route, request: Request, response: Response) -> None:
        self.logger.info("Received request on %s", request.path)
        writer = ResponseWriter(self.injector, self.mapper, response)
        try:
            async with self.injector.get_scoped_injector() as scoped:
                data = ResponseData()
                self._prepare_scope(scoped, request=request, data=data, route=route)
                mdlws = await self._collect_middlewares(route, scoped)
                result = await self._middleware_chain(route, request, scoped, mdlws)
                await writer.write_result(result, data)
        except Exception as err:
            status, content = self.create_error_payload(err)
            self.logger.error(str(type(err)), exc_info=err if status == HTTPStatus.INTERNAL_SERVER_ERROR else None)
            await self._write_error(status, content, writer, response)
        finally:
            await writer.close()

    async def _handle_dispatch_error(self, error: DispatchError, request: Request, response: Response) -> None:
        self.logger.info("Received request on %s", request.path)
        writer = ResponseWriter(self.injector, self.mapper, response)
        try:
            async with self.injector.get_scoped_injector() as scoped:
                data = ResponseData()
                self._prepare_scope(scoped, request=request, data=data)
                result = await self.call_dispatch_error_handler(scoped, error)
                await writer.write_result(result, data)
        except Exception as err:
            status, content = self.create_error_payload(err)
            self.logger.error(str(type(err)), exc_info=err if status == HTTPStatus.INTERNAL_SERVER_ERROR else None)
            await self._write_error(status, content, writer, response)
        finally:
            await writer.close()

    async def _write_error(
        self,
        status: HTTPStatus,
        content: ErrorResponseContent,
        writer: ResponseWriter,
        response: Response,
    ) -> None:
        if response.state != ResponseState.Idle:
            self.logger.error("Response has already started, unable to send error")
        else:
            await writer.write_result(
                content,
                ResponseData(status=status, headers={HttpHeaders.ContentType: "application/json"}),
            )

    async def _middleware_chain(
        self,
        route: Route,
        request: Request,
        scoped: AsyncInjector,
        mdlws: list[Middleware[Any]],
        index: int = 0,
    ) -> Any:
        async def _next_handle() -> Any:
            return await self._middleware_chain(route, request, scoped, mdlws, index + 1)

        if index >= len(mdlws):
            return await self._call_controller(route, scoped)
        mdlw = mdlws[index]
        self.logger.debug("Calling middleware %s", mdlw.__class__.__qualname__)
        return await scoped.call(mdlw.handle, positional_args=[_next_handle])

    async def _call_controller(self, route: Route, scoped: AsyncInjector) -> Any:
        ctrl = await scoped.require(route.controller)
        self.logger.debug("Calling controller route %s(...)", route.func)
        return await scoped.call(route.func, positional_args=[ctrl])

    async def _handle_route_not_found(self, resp_data: ResponseData) -> str:
        resp_data.set_content_type("text/plain")
        resp_data.set_status(HTTPStatus.NOT_FOUND)
        return HTTPStatus.NOT_FOUND.phrase

    async def _handle_method_not_allowed(self, resp_data: ResponseData) -> str:
        resp_data.set_content_type("text/plain")
        resp_data.set_status(HTTPStatus.METHOD_NOT_ALLOWED)
        return HTTPStatus.METHOD_NOT_ALLOWED.phrase

    @staticmethod
    async def _collect_middlewares(route: Route, scoped: AsyncInjector) -> list[Middleware[Any]]:
        bags: list[MiddlewareBag] = []
        if meta.has(route.controller.inner_type, MiddlewareBag.KEY):
            ctrl_bag: MiddlewareBag = meta.get(route.controller.inner_type, MiddlewareBag.KEY)
            bags.append(ctrl_bag)
        if meta.has(route.func.func, MiddlewareBag.KEY):
            route_bag: MiddlewareBag = meta.get(route.func.func, MiddlewareBag.KEY)
            bags.append(route_bag)
        mdlws: dict[TWrap[Any], Middleware[Any]] = {}
        for bag in bags:
            for t, mdlw_meta in reversed(bag.added.items()):
                mdlw: Middleware[Any] = await scoped.require(t)
                mdlw.options(*mdlw_meta.args, **mdlw_meta.kwargs)
                mdlws[t] = mdlw
            for t in bag.removed:
                mdlws.pop(t, None)
        return list(mdlws.values())

    @staticmethod
    def _prepare_scope(
        scoped: AsyncInjector,
        *,
        request: Request,
        data: ResponseData,
        route: Route | None = None,
    ) -> None:
        scoped.services.add_scoped(instance_resolver(Request, request))
        scoped.services.add_scoped(instance_resolver(PathParams, PathParams(request.path_params)))
        scoped.services.add_scoped(instance_resolver(ResponseData, data))
        if route is not None:
            scoped.services.add_scoped(instance_resolver(Route, route))
