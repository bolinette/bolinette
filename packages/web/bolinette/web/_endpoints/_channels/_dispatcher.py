import inspect
import json
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Annotated, Any, TypeGuard, override

from escondite import Cache
from muotti import Mapper
from peritype import FWrap, TWrap, wrap_func, wrap_type
from soupape import AsyncInjector, post_init

from bolinette.core import Logger, meta
from bolinette.core.configuration import ConfigSection, CoreConfigSection
from bolinette.core.exceptions import InitError
from bolinette.web._abstract import WebSocketRequest, WebSocketResponse
from bolinette.web._endpoints import Channel, ChannelProperties, EndpointDispatcher, EndpointProperties, PathParams
from bolinette.web._endpoints._channels._actions import ActionPayload, ActionRequest, ChannelAction
from bolinette.web._endpoints._channels._gate import ChannelGate, ChannelGateBag
from bolinette.web._endpoints._channels._objects import (
    IncomingMessage,
    WebSocketTopic,
    WebSocketTopicMeta,
)
from bolinette.web._endpoints._channels._requests import PathActionPayload, SendActionPayload, SocketContent
from bolinette.web._json import to_json_value
from bolinette.web._utils import instance_resolver
from bolinette.web.exceptions import BadRequestError, ChannelNotFoundDispatchError, DispatchError, NotFoundError


def _is_action_request(content: Any) -> TypeGuard[dict[str, Any]]:
    if not isinstance(content, dict):
        return False
    values: dict[str, Any] = content  # pyright: ignore[reportUnknownVariableType]
    return isinstance(values.get("action"), str)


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
        self._actions: dict[str, ChannelAction] = {}

    @post_init
    def _init_actions(self, cache: Cache) -> None:
        for name, handler in self._get_default_action_handlers().items():
            self.add_action(name, handler)
        registered: dict[str, ChannelAction] = {}
        for action in cache.get(ChannelAction.KEY, hint=ChannelAction, raises=False):
            if action.name in registered:
                raise InitError(
                    f"Channel action handler {action.func}, "
                    f"action '{action.name}' already has handler {registered[action.name].func}, "
                    "only one handler can be registered for an action"
                )
            registered[action.name] = action
        self._actions.update(registered)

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

    def add_action(self, name: str, handler: Callable[..., Any] | FWrap[..., Any]) -> None:
        if not isinstance(handler, FWrap):
            handler = wrap_func(handler)
        self._actions[name] = ChannelAction(name, handler)  # pyright: ignore[reportUnknownArgumentType]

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
        for bag in self._get_bags(ChannelGateBag, owner, func):
            for name in bag.actions:
                if name not in self._actions:
                    raise InitError(f"Channel {func}, gates are registered for unknown action '{name}'")
        return Channel(path, owner, func)

    @override
    def _get_default_dispatch_error_handlers(self) -> dict[type[DispatchError], Callable[..., Any]]:
        return {ChannelNotFoundDispatchError: self._handle_channel_not_found}

    def _get_default_action_handlers(self) -> dict[str, Callable[..., Any]]:
        return {
            "sub": self._subscribe_action,
            "unsub": self._unsubscribe_action,
            "send": self._send_action,
            "close": self._close_action,
        }

    async def dispatch(self, request: WebSocketRequest, response: WebSocketResponse) -> None:
        try:
            try:
                content = request.json()
            except json.JSONDecodeError as err:
                raise BadRequestError("Invalid message, must be valid JSON", "ws.bad_request") from err
            if not _is_action_request(content):
                raise BadRequestError("Invalid message, must be an object with an action", "ws.bad_request")
            action = self._actions.get(content["action"])
            if action is None:
                raise BadRequestError(f"Invalid message, unknown action '{content['action']}'", "ws.bad_request")
            async with self.injector.get_scoped_injector() as scoped:
                scoped.services.add_scoped(instance_resolver(ActionRequest, ActionRequest(action, content)))
                scoped.services.add_scoped(instance_resolver(WebSocketResponse, response))
                result = await scoped.call(action.func)
                if inspect.isawaitable(result):
                    await result
        except Exception as err:
            self.logger.exception("Error while handling the websocket message")
            _, payload = self.create_error_payload(err)
            await response.send(json=to_json_value(self.mapper, payload))

    async def remove_connection(self, response: WebSocketResponse) -> None:
        self._close(response)

    def find_channels(self, path: str) -> tuple[list[Channel], PathParams]:
        path_params = PathParams()
        return self.find_endpoints(path, path_params), path_params

    async def run_gates(
        self,
        action: str,
        channel: Channel,
        scoped: AsyncInjector,
        terminal: Callable[[], Awaitable[Any]],
    ) -> Any:
        bags = [
            bag.actions[action]
            for bag in self._get_bags(ChannelGateBag, channel.topic, channel.func)
            if action in bag.actions
        ]
        gates = await self._resolve_middlewares(ChannelGate, bags, scoped)
        return await self._run_chain(gates, scoped, terminal)

    async def _subscribe_action(
        self,
        payload: Annotated[PathActionPayload, ActionPayload()],
        request: ActionRequest,
        response: WebSocketResponse,
    ) -> None:
        channels, path_params = self.find_channels(payload.path)
        if not channels:
            await self._handle_dispatch_error(ChannelNotFoundDispatchError(payload.path), response)
            return
        for channel in channels:
            if not await self._gates_pass(request, channel, path_params, response):
                return
        self.subscriptions.setdefault(payload.path, set()).add(response)
        self.connections.setdefault(response, set()).add(payload.path)

    async def _gates_pass(
        self,
        request: ActionRequest,
        channel: Channel,
        path_params: PathParams,
        response: WebSocketResponse,
    ) -> bool:
        reached = False

        async def _reach() -> None:
            nonlocal reached
            reached = True

        async with self.injector.get_scoped_injector() as scoped:
            self._prepare_scope(scoped, request=request, channel=channel, path_params=path_params, response=response)
            await self.run_gates(request.action.name, channel, scoped, _reach)
        return reached

    def _unsubscribe_action(
        self,
        payload: Annotated[PathActionPayload, ActionPayload()],
        response: WebSocketResponse,
    ) -> None:
        if payload.path not in self.connections.get(response, ()):
            raise NotFoundError("Subscription not found", "ws.subscription.not_found", {"path": payload.path})
        self._remove_subscription(payload.path, response)

    async def _send_action(
        self,
        payload: Annotated[SendActionPayload, ActionPayload()],
        request: ActionRequest,
        response: WebSocketResponse,
    ) -> None:
        if "data" not in request.content:
            raise BadRequestError("Invalid send action, must contain data", "ws.bad_request")
        channels, path_params = self.find_channels(payload.path)
        if not channels:
            await self._handle_dispatch_error(ChannelNotFoundDispatchError(payload.path), response)
            return
        message = IncomingMessage(payload.path, payload.data)
        for channel in channels:
            async with self.injector.get_scoped_injector() as scoped:
                self._prepare_scope(
                    scoped,
                    request=request,
                    channel=channel,
                    path_params=path_params,
                    response=response,
                    message=message,
                )
                await self.run_gates(request.action.name, channel, scoped, partial(self._call_channel, channel, scoped))

    async def _call_channel(self, channel: Channel, scoped: AsyncInjector) -> None:
        topic = await scoped.require(channel.topic)
        self.logger.debug("Calling channel %s(...)", channel.func)
        result = await scoped.call(channel.func, positional_args=[topic])
        if inspect.isawaitable(result):
            await result

    def _close_action(self, response: WebSocketResponse) -> None:
        self._close(response)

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
        request: ActionRequest,
        channel: Channel,
        path_params: PathParams,
        response: WebSocketResponse,
        message: IncomingMessage | None = None,
    ) -> None:
        scoped.services.add_scoped(instance_resolver(ActionRequest, request))
        scoped.services.add_scoped(instance_resolver(Channel, channel))
        scoped.services.add_scoped(instance_resolver(PathParams, path_params))
        scoped.services.add_scoped(instance_resolver(WebSocketResponse, response))
        if message is not None:
            scoped.services.add_scoped(instance_resolver(IncomingMessage, message))


class WebSocketContext:
    def __init__(self, dispatcher: ChannelDispatcher) -> None:
        self._dispatcher = dispatcher

    async def send(self, path: str, content: SocketContent) -> None:
        value = to_json_value(self._dispatcher.mapper, content)
        for socket in list(self._dispatcher.subscriptions.get(path, ())):
            try:
                await socket.send(json=value)
            except Exception:
                self._dispatcher.logger.exception("Could not send a message to a subscriber of %s", path)
