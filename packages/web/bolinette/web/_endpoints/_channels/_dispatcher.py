import inspect
import json
from collections.abc import Callable
from typing import Any, TypeGuard, override

from escondite import Cache
from muotti import Mapper
from peritype import FWrap, TWrap, wrap_type
from soupape import AsyncInjector, post_init

from bolinette.core import Logger, meta
from bolinette.core.configuration import ConfigSection, CoreConfigSection
from bolinette.web._abstract import WebSocketRequest, WebSocketResponse
from bolinette.web._endpoints import Channel, ChannelProperties, EndpointDispatcher, EndpointProperties, PathParams
from bolinette.web._endpoints._channels._objects import (
    IncomingMessage,
    WebSocketTopic,
    WebSocketTopicMeta,
)
from bolinette.web._endpoints._channels._requests import (
    ChannelRequest,
    ChannelSendRequest,
    ChannelSubscribeRequest,
    ChannelUnsubscribeRequest,
    SocketContent,
)
from bolinette.web._json import to_json_value
from bolinette.web._utils import instance_resolver
from bolinette.web.exceptions import BadRequestError, ChannelNotFoundDispatchError, DispatchError, NotFoundError


def _is_request(content: Any) -> TypeGuard[ChannelRequest]:
    if not isinstance(content, dict):
        return False
    values: dict[str, Any] = content  # pyright: ignore[reportUnknownVariableType]
    return values.get("action") in ("sub", "unsub", "send", "close")


def _has_path(content: dict[str, Any]) -> bool:
    return isinstance(content.get("path"), str)


def _is_sub_request(content: ChannelRequest) -> TypeGuard[ChannelSubscribeRequest]:
    return _has_path(dict(content))


def _is_unsub_request(content: ChannelRequest) -> TypeGuard[ChannelUnsubscribeRequest]:
    return _has_path(dict(content))


def _is_send_request(content: ChannelRequest) -> TypeGuard[ChannelSendRequest[SocketContent]]:
    values = dict(content)
    return _has_path(values) and "data" in values


class ChannelDispatcher(EndpointDispatcher[Channel]):
    def __init__(
        self,
        injector: AsyncInjector,
        logger: "Logger[ChannelDispatcher]",
        core_section: ConfigSection[CoreConfigSection],
        mapper: Mapper,
    ) -> None:
        super().__init__(injector, logger, core_section, mapper)
        self.subscriptions: dict[str, set[WebSocketResponse]] = {}
        self.connections: dict[WebSocketResponse, set[str]] = {}

    @post_init
    def _init_topics(self, cache: Cache) -> None:
        for topic_cls in cache.get(WebSocketTopicMeta.KEY, hint=type[WebSocketTopic], raises=False):
            topic_meta: WebSocketTopicMeta = meta.get(topic_cls, WebSocketTopicMeta.KEY)
            self.add_topic(wrap_type(topic_cls), topic_meta.path)

    def add_topic(self, topic: TWrap[Any], path: str) -> None:
        self.add_endpoints(topic, path)

    def add_channel(
        self,
        topic: TWrap[Any],
        topic_path: str,
        channel_func: FWrap[..., Any],
        channel_path: str,
    ) -> None:
        self.tree.add(Channel(self.join_paths(topic_path, channel_path), topic, channel_func))

    @override
    def _create_endpoint(
        self,
        owner: TWrap[Any],
        func: FWrap[..., Any],
        path: str,
        props: EndpointProperties,
    ) -> Channel | None:
        if not isinstance(props, ChannelProperties):
            return None
        return Channel(path, owner, func)

    @override
    def _get_default_dispatch_error_handlers(self) -> dict[type[DispatchError], Callable[..., Any]]:
        return {ChannelNotFoundDispatchError: self._handle_channel_not_found}

    async def dispatch(self, request: WebSocketRequest, response: WebSocketResponse) -> None:
        try:
            try:
                content = request.json()
            except json.JSONDecodeError as err:
                raise BadRequestError("Invalid message, must be valid JSON", "ws.bad_request") from err
            if not _is_request(content):
                raise BadRequestError(
                    "Invalid message, action must be sub, unsub, send or close",
                    "ws.bad_request",
                )
            match content["action"]:
                case "sub":
                    if not _is_sub_request(content):
                        raise BadRequestError("Invalid sub action, must contain a path", "ws.bad_request")
                    await self._subscribe(content["path"], response)
                case "unsub":
                    if not _is_unsub_request(content):
                        raise BadRequestError("Invalid unsub action, must contain a path", "ws.bad_request")
                    self._unsubscribe(content["path"], response)
                case "send":
                    if not _is_send_request(content):
                        raise BadRequestError("Invalid send action, must contain a path and data", "ws.bad_request")
                    await self._send(content["path"], content["data"], response)
                case "close":
                    self._close(response)
        except Exception as err:
            self.logger.exception("Error while handling the websocket message")
            _, payload = self.create_error_payload(err)
            await response.send(json=to_json_value(self.mapper, payload))

    async def remove_connection(self, response: WebSocketResponse) -> None:
        self._close(response)

    async def _subscribe(self, path: str, response: WebSocketResponse) -> None:
        if not self.find_endpoints(path, {}):
            await self._handle_dispatch_error(ChannelNotFoundDispatchError(path), response)
            return
        self.subscriptions.setdefault(path, set()).add(response)
        self.connections.setdefault(response, set()).add(path)

    def _unsubscribe(self, path: str, response: WebSocketResponse) -> None:
        if path not in self.connections.get(response, ()):
            raise NotFoundError("Subscription not found", "ws.subscription.not_found", {"path": path})
        self._remove_subscription(path, response)

    async def _send(self, path: str, data: SocketContent, response: WebSocketResponse) -> None:
        path_params = PathParams()
        channels = self.find_endpoints(path, path_params)
        if not channels:
            await self._handle_dispatch_error(ChannelNotFoundDispatchError(path), response)
            return
        message = IncomingMessage(path, data)
        for channel in channels:
            async with self.injector.get_scoped_injector() as scoped:
                self._prepare_scope(
                    scoped,
                    channel=channel,
                    message=message,
                    path_params=path_params,
                    response=response,
                )
                topic = await scoped.require(channel.topic)
                self.logger.debug("Calling channel %s(...)", channel.func)
                result = await scoped.call(channel.func, positional_args=[topic])
                if inspect.isawaitable(result):
                    await result

    async def _handle_dispatch_error(self, error: DispatchError, response: WebSocketResponse) -> None:
        async with self.injector.get_scoped_injector() as scoped:
            scoped.services.add_scoped(instance_resolver(WebSocketResponse, response))
            result = await self.call_dispatch_error_handler(scoped, error)
            if inspect.isawaitable(result):
                result = await result
            if result is not None:
                await response.send(json=to_json_value(self.mapper, result))

    def _handle_channel_not_found(self, error: ChannelNotFoundDispatchError) -> None:
        raise NotFoundError("Unknown channel", "ws.channel.not_found", {"path": error.path})

    def _close(self, response: WebSocketResponse) -> None:
        for path in list(self.connections.get(response, ())):
            self._remove_subscription(path, response)

    def _remove_subscription(self, path: str, response: WebSocketResponse) -> None:
        sockets = self.subscriptions[path]
        sockets.remove(response)
        if not sockets:
            del self.subscriptions[path]
        paths = self.connections[response]
        paths.remove(path)
        if not paths:
            del self.connections[response]

    @staticmethod
    def _prepare_scope(
        scoped: AsyncInjector,
        *,
        channel: Channel,
        message: IncomingMessage,
        path_params: PathParams,
        response: WebSocketResponse,
    ) -> None:
        scoped.services.add_scoped(instance_resolver(Channel, channel))
        scoped.services.add_scoped(instance_resolver(IncomingMessage, message))
        scoped.services.add_scoped(instance_resolver(PathParams, path_params))
        scoped.services.add_scoped(instance_resolver(WebSocketResponse, response))


class WebSocketContext:
    def __init__(self, dispatcher: ChannelDispatcher) -> None:
        self._dispatcher = dispatcher

    async def send(self, path: str, content: SocketContent) -> None:
        for socket in list(self._dispatcher.subscriptions.get(path, ())):
            await socket.send(json=to_json_value(self._dispatcher.mapper, content))
