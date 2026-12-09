import json
import logging
from collections.abc import Awaitable, Callable, Generator
from dataclasses import dataclass
from typing import Annotated, Any, Literal, override

import pytest
from escondite import Cache
from peritype import wrap_func, wrap_type
from soupape import ServiceCollection

from bolinette.core import meta
from bolinette.core.exceptions import InitError
from bolinette.web import (
    ActionPayload,
    ActionRequest,
    AsgiApplication,
    ChannelAction,
    ChannelGate,
    Message,
    PathParam,
    RequestMetadata,
    WebSocketConnection,
    WebSocketContext,
    WebSocketResponse,
    channel,
    channel_action,
    dispatch_error_handler,
    get,
    topic,
    with_gate,
    without_gate,
)
from bolinette.web._endpoints import Channel, ChannelProperties, EndpointBucket, PathParams
from bolinette.web._endpoints._channels import ChannelDispatcher, WebSocketTopicMeta
from bolinette.web._endpoints._channels._gate import ChannelGateBag
from bolinette.web._endpoints._routes import RouteDispatcher
from bolinette.web.exceptions import (
    BadRequestError,
    ChannelNotFoundDispatchError,
    ForbiddenError,
    NotFoundDispatchError,
    RouteNotFoundDispatchError,
)
from tests.web.conftest import AppFactory, AsgiClient, ws_message


class _Frame:
    def __init__(self, payload: Any) -> None:
        self.payload = payload

    def get_type(self) -> Literal["raw", "text"]:
        return "text"

    def raw(self) -> bytes:
        return json.dumps(self.payload).encode()

    def text(self) -> str:
        return json.dumps(self.payload)

    def json(self, *, cls: type[json.JSONDecoder] | None = None) -> Any:
        return self.payload


class _Socket:
    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def send(self, **kwargs: Any) -> None:
        self.sent.append(kwargs["json"])


class _BrokenSocket(_Socket):
    @override
    async def send(self, **kwargs: Any) -> None:
        raise ConnectionError("socket is gone")


class _Later:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    def __await__(self) -> Generator[Any]:
        self.calls.append("awaited")
        yield from ()


@dataclass
class _Post:
    author: str
    likes: int


class _Deferred:
    def __init__(self, value: Any) -> None:
        self.value = value

    def __await__(self) -> Generator[Any, None, Any]:
        yield from ()
        return self.value


class _GateTracer:
    def options(self, calls: list[str], tag: str = "gate") -> None:
        self.calls = calls
        self.tag = tag

    async def handle(self, next: Callable[[], Awaitable[Any]]) -> Any:
        self.calls.append(f"in:{self.tag}")
        result = await next()
        self.calls.append(f"out:{self.tag}")
        return result


class _GateMarker:
    def options(self, calls: list[str]) -> None:
        self.calls = calls

    async def handle(self, next: Callable[[], Awaitable[Any]]) -> Any:
        self.calls.append("marker")
        return await next()


class _GateBlocker:
    def options(self) -> None:
        pass

    async def handle(self, next: Callable[[], Awaitable[Any]]) -> Any:
        return None


class _GateFailer:
    def options(self) -> None:
        pass

    async def handle(self, next: Callable[[], Awaitable[Any]]) -> Any:
        raise ForbiddenError("Gate closed", "test.gate.closed")


class _GateWitness:
    def __init__(self, request: ActionRequest, endpoint: Channel, path_params: PathParams) -> None:
        self.request = request
        self.endpoint = endpoint
        self.path_params = path_params

    def options(self, seen: list[tuple[str, str, dict[str, str]]]) -> None:
        self.seen = seen

    async def handle(self, next: Callable[[], Awaitable[Any]]) -> Any:
        self.seen.append((self.request.action.name, self.endpoint.path, dict(self.path_params)))
        return await next()


@dataclass
class _Shout:
    path: str
    text: str


def _gate_bag(obj: Any) -> ChannelGateBag:
    return meta.get(obj, ChannelGateBag.KEY)


def _sub(path: Any) -> dict[str, Any]:
    return {"action": "sub", "path": path}


def _unsub(path: Any) -> dict[str, Any]:
    return {"action": "unsub", "path": path}


def _send(path: Any, data: Any) -> dict[str, Any]:
    return {"action": "send", "path": path, "data": data}


def _subscribed(dispatcher: ChannelDispatcher) -> dict[Any, set[str]]:
    return {socket: set(entry.paths) for socket, entry in dispatcher.connections.items()}


def _errors(socket: _Socket) -> list[tuple[int, str, dict[str, Any]]]:
    return [(reply["status"], error["code"], error["params"]) for reply in socket.sent for error in reply["errors"]]


async def _dispatcher(make_app: AppFactory, services: ServiceCollection | None = None) -> ChannelDispatcher:
    blnt = await make_app(services=services)
    return await blnt.injector.require(ChannelDispatcher)


async def _exchange(dispatcher: ChannelDispatcher, socket: _Socket, *payloads: Any) -> None:
    for payload in payloads:
        await dispatcher.dispatch(_Frame(payload), socket)


class TestDecorators:
    def test_topic_registers_the_class(self, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            pass

        topic_meta: WebSocketTopicMeta = meta.get(Chat, WebSocketTopicMeta.KEY)

        assert topic_meta.path == "chat"
        assert list(cache.get(WebSocketTopicMeta.KEY, hint=type[Any])) == [Chat]

    def test_topic_returns_the_class_unchanged(self, cache: Cache) -> None:
        class Chat:
            pass

        assert topic("chat", cache=cache)(Chat) is Chat

    def test_channel_fills_a_bucket(self) -> None:
        @channel("rooms/{room}")
        def handler() -> None:
            pass

        bucket: EndpointBucket[ChannelProperties] = meta.get(handler, EndpointBucket.KEY)

        assert [p.path for p in bucket] == ["rooms/{room}"]
        assert isinstance(bucket[0], ChannelProperties)

    def test_channel_returns_the_function_unchanged(self) -> None:
        def handler() -> None:
            pass

        assert channel("rooms")(handler) is handler

    def test_stacked_channels_share_one_bucket(self) -> None:
        @channel("a")
        @channel("b")
        def handler() -> None:
            pass

        bucket: EndpointBucket[ChannelProperties] = meta.get(handler, EndpointBucket.KEY)

        assert [p.path for p in bucket] == ["b", "a"]


class TestRegistration:
    async def test_channels_take_the_path_of_their_topic(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms/{room}")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)

        endpoints = dispatcher.find_endpoints("/chat/rooms/42", {})

        assert [(e.path, e.topic) for e in endpoints] == [("/chat/rooms/{room}", wrap_type(Chat))]

    async def test_an_absolute_channel_path_ignores_the_topic(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("/lobby")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)

        assert [e.path for e in dispatcher.find_endpoints("/lobby", {})] == ["/lobby"]
        assert dispatcher.find_endpoints("/chat/lobby", {}) == []

    async def test_an_empty_channel_path_is_the_topic_itself(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)

        assert [e.path for e in dispatcher.find_endpoints("/chat", {})] == ["/chat"]

    async def test_add_topic(self, make_app: AppFactory) -> None:
        class Chat:
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)

        dispatcher.add_topic(wrap_type(Chat), "chat")

        assert [e.path for e in dispatcher.find_endpoints("/chat/rooms", {})] == ["/chat/rooms"]

    async def test_add_channel(self, make_app: AppFactory) -> None:
        class Chat:
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)

        dispatcher.add_channel(wrap_type(Chat), "chat", wrap_func(Chat.on_message), "rooms")

        assert [e.func for e in dispatcher.find_endpoints("/chat/rooms", {})] == [wrap_func(Chat.on_message)]

    async def test_an_unknown_path_has_no_endpoint(self, make_app: AppFactory) -> None:
        dispatcher = await _dispatcher(make_app)

        assert dispatcher.find_endpoints("/nope", {}) == []

    async def test_routes_and_channels_do_not_mix(self, make_app: AppFactory) -> None:
        class Mixed:
            @get("items")
            @channel("items")
            async def handler(self) -> None:
                pass

        blnt = await make_app()
        channels = await blnt.injector.require(ChannelDispatcher)
        routes = await blnt.injector.require(RouteDispatcher)

        channels.add_topic(wrap_type(Mixed), "mixed")
        routes.add_controller(wrap_type(Mixed), "mixed")

        assert [type(e) for e in channels.find_endpoints("/mixed/items", {})] == [Channel]
        assert [e.method for e in routes.find_endpoints("/mixed/items", {})] == ["GET"]

    def test_channel_repr_and_call(self) -> None:
        class Chat:
            def on_message(self) -> str:
                return "handled"

        endpoint = Channel("/chat", wrap_type(Chat), wrap_func(Chat.on_message))

        assert repr(endpoint) == f"<Channel /chat -> {endpoint.func}>"
        assert endpoint.owner == wrap_type(Chat)
        assert endpoint(Chat()) == "handled"


class TestSubscriptions:
    async def test_subscribing_registers_the_socket(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms/{room}")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _sub("/chat/rooms/42"))

        assert dispatcher.subscriptions == {"/chat/rooms/42": {socket}}
        assert _subscribed(dispatcher) == {socket: {"/chat/rooms/42"}}
        assert socket.sent == []

    async def test_subscribing_twice_changes_nothing(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _sub("/chat/rooms"), _sub("/chat/rooms"))

        assert dispatcher.subscriptions == {"/chat/rooms": {socket}}
        assert socket.sent == []

    async def test_subscribing_to_an_unknown_path_is_not_found(self, make_app: AppFactory) -> None:
        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _sub("/nope"))

        assert _errors(socket) == [(404, "ws.channel.not_found", {"path": "/nope"})]
        assert dispatcher.subscriptions == {}

    async def test_unsubscribing_removes_the_subscription(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms/{room}")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _sub("/chat/rooms/1"), _sub("/chat/rooms/2"), _unsub("/chat/rooms/1"))

        assert dispatcher.subscriptions == {"/chat/rooms/2": {socket}}
        assert _subscribed(dispatcher) == {socket: {"/chat/rooms/2"}}
        assert socket.sent == []

    async def test_unsubscribing_from_the_last_path_keeps_the_connection(
        self, make_app: AppFactory, cache: Cache
    ) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _sub("/chat/rooms"), _unsub("/chat/rooms"))

        assert dispatcher.subscriptions == {}
        assert _subscribed(dispatcher) == {socket: set()}

    async def test_unsubscribing_without_a_subscription_is_not_found(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _unsub("/chat/rooms"))

        assert _errors(socket) == [(404, "ws.subscription.not_found", {"path": "/chat/rooms"})]

    async def test_unsubscribing_keeps_the_other_sockets(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)
        first, second = _Socket(), _Socket()

        await _exchange(dispatcher, first, _sub("/chat/rooms"))
        await _exchange(dispatcher, second, _sub("/chat/rooms"))
        await _exchange(dispatcher, first, _unsub("/chat/rooms"))

        assert dispatcher.subscriptions == {"/chat/rooms": {second}}

    async def test_close_drops_every_subscription_of_the_socket(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms/{room}")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)
        first, second = _Socket(), _Socket()

        await _exchange(dispatcher, first, _sub("/chat/rooms/1"), _sub("/chat/rooms/2"))
        await _exchange(dispatcher, second, _sub("/chat/rooms/1"))
        await _exchange(dispatcher, first, {"action": "close"})

        assert dispatcher.subscriptions == {"/chat/rooms/1": {second}}
        assert _subscribed(dispatcher) == {first: set(), second: {"/chat/rooms/1"}}

    async def test_close_without_a_subscription_does_nothing(self, make_app: AppFactory) -> None:
        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, {"action": "close"})

        assert socket.sent == []

    async def test_remove_connection_drops_every_subscription(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()
        await _exchange(dispatcher, socket, _sub("/chat/rooms"))

        await dispatcher.remove_connection(socket)

        assert dispatcher.subscriptions == {}


class TestSend:
    async def test_the_channel_receives_the_data(self, make_app: AppFactory, cache: Cache) -> None:
        received: list[str] = []

        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self, text: Annotated[str, Message()]) -> None:
                received.append(text)

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _send("/chat/rooms", "hello"))

        assert socket.sent == []
        assert received == ["hello"]

    async def test_path_parameters_are_injected(self, make_app: AppFactory, cache: Cache) -> None:
        received: list[tuple[int, str]] = []

        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms/{room}/users/{user}")
            async def on_message(
                self,
                room: Annotated[int, PathParam()],
                user: Annotated[str, PathParam()],
            ) -> None:
                received.append((room, user))

        dispatcher = await _dispatcher(make_app)

        await _exchange(dispatcher, _Socket(), _send("/chat/rooms/42/users/bob", None))

        assert received == [(42, "bob")]

    async def test_a_path_parameter_of_the_wrong_type_is_a_bad_request(
        self, make_app: AppFactory, cache: Cache
    ) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms/{room}")
            async def on_message(self, room: Annotated[int, PathParam()]) -> None:
                pass

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _send("/chat/rooms/abc", None))

        assert [(status, code) for status, code, _ in _errors(socket)] == [(400, "web.route.param.wrong_type")]

    async def test_services_and_scope_values_are_injected(self, make_app: AppFactory, cache: Cache) -> None:
        received: list[Any] = []

        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(
                self, context: WebSocketContext, response: WebSocketResponse, endpoint: Channel
            ) -> None:
                received.extend([context, response, endpoint.path])

        blnt = await make_app()
        dispatcher = await blnt.injector.require(ChannelDispatcher)
        socket = _Socket()

        await _exchange(dispatcher, socket, _send("/chat/rooms", None))

        assert received == [await blnt.injector.require(WebSocketContext), socket, "/chat/rooms"]

    async def test_every_channel_of_a_path_is_called(self, make_app: AppFactory, cache: Cache) -> None:
        calls: list[str] = []

        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self) -> None:
                calls.append("chat")

        @topic("chat", cache=cache)
        class Audit:
            @channel("rooms")
            async def on_message(self) -> None:
                calls.append("audit")

        dispatcher = await _dispatcher(make_app)

        await _exchange(dispatcher, _Socket(), _send("/chat/rooms", None))

        assert sorted(calls) == ["audit", "chat"]

    async def test_an_awaitable_result_is_awaited(self, make_app: AppFactory, cache: Cache) -> None:
        calls: list[str] = []

        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            def on_message(self) -> _Later:
                return _Later(calls)

        dispatcher = await _dispatcher(make_app)

        await _exchange(dispatcher, _Socket(), _send("/chat/rooms", None))

        assert calls == ["awaited"]

    async def test_sending_to_an_unknown_path_is_not_found(self, make_app: AppFactory) -> None:
        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _send("/nope", "hello"))

        assert _errors(socket) == [(404, "ws.channel.not_found", {"path": "/nope"})]

    async def test_a_web_error_is_sent_back(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self) -> None:
                raise BadRequestError("Nope", "chat.nope", {"why": "test"})

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _send("/chat/rooms", None))

        assert _errors(socket) == [(400, "chat.nope", {"why": "test"})]

    async def test_an_unexpected_error_is_an_internal_error(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self) -> None:
                raise RuntimeError("boom")

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _send("/chat/rooms", None))

        assert _errors(socket) == [(500, "internal.error", {})]


class TestMessageMapping:
    @staticmethod
    async def _receive(make_app: AppFactory, cache: Cache, annotation: Any, data: Any) -> tuple[list[Any], _Socket]:
        received: list[Any] = []

        async def on_message(self: Any, data: Any) -> None:
            received.append(data)

        on_message.__annotations__["data"] = Annotated[annotation, Message()]
        topic(type("Chat", (), {"on_message": channel(on_message, "rooms")}), "chat", cache=cache)
        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _send("/chat/rooms", data))

        return received, socket

    @pytest.mark.parametrize(
        ("annotation", "data", "expected"),
        [
            (str, "hello", "hello"),
            (int, 42, 42),
            (float, 1.5, 1.5),
            (float, 2, 2.0),
            (bool, True, True),
            (int, "42", 42),
            (bool, "yes", True),
            (str | int, 42, 42),
            (str | None, "hello", "hello"),
            (Any, {"a": [1, "b"]}, {"a": [1, "b"]}),
            (dict[str, Any], {"a": 1}, {"a": 1}),
            (list[int], [1, 2], [1, 2]),
        ],
        ids=[
            "text",
            "integer",
            "float",
            "integer as float",
            "boolean",
            "text as integer",
            "text as boolean",
            "union",
            "nullable",
            "any",
            "dict",
            "list",
        ],
    )
    async def test_matching_data_is_passed(
        self, make_app: AppFactory, cache: Cache, annotation: Any, data: Any, expected: Any
    ) -> None:
        received, socket = await self._receive(make_app, cache, annotation, data)

        assert socket.sent == []
        assert received == [expected]
        assert type(received[0]) is type(expected)

    async def test_an_object_is_mapped_to_a_model(self, make_app: AppFactory, cache: Cache) -> None:
        received, socket = await self._receive(make_app, cache, _Post, {"author": "bob", "likes": 3})

        assert socket.sent == []
        assert received == [_Post("bob", 3)]

    async def test_null_data_becomes_none_when_nullable(self, make_app: AppFactory, cache: Cache) -> None:
        received, socket = await self._receive(make_app, cache, str | None, None)

        assert socket.sent == []
        assert received == [None]

    async def test_null_data_falls_back_on_the_default(self, make_app: AppFactory, cache: Cache) -> None:
        received: list[str] = []

        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self, text: Annotated[str, Message()] = "nothing") -> None:
                received.append(text)

        dispatcher = await _dispatcher(make_app)

        await _exchange(dispatcher, _Socket(), _send("/chat/rooms", None))

        assert received == ["nothing"]

    async def test_null_data_is_refused_when_required(self, make_app: AppFactory, cache: Cache) -> None:
        received, socket = await self._receive(make_app, cache, str, None)

        assert received == []
        assert _errors(socket) == [(400, "payload.expected", {})]

    @pytest.mark.parametrize(
        ("annotation", "data", "expected"),
        [
            (str, 42, "payload.parameter.wrong_type"),
            (int, "abc", "payload.parameter.wrong_type"),
            (int, 1.5, "payload.parameter.wrong_type"),
            (str, {"a": 1}, "payload.parameter.wrong_type"),
            (int | None, [1], "payload.parameter.wrong_type"),
            (_Post, "hello", "payload.invalid"),
            (list[int], 42, "payload.invalid"),
        ],
        ids=[
            "integer for text",
            "words for integer",
            "float for integer",
            "object for text",
            "list for integer",
            "text for model",
            "integer for list",
        ],
    )
    async def test_data_of_the_wrong_shape_is_invalid(
        self, make_app: AppFactory, cache: Cache, annotation: Any, data: Any, expected: str
    ) -> None:
        received, socket = await self._receive(make_app, cache, annotation, data)

        assert received == []
        assert [(status, code) for status, code, _ in _errors(socket)] == [(400, expected)]

    async def test_a_model_with_a_missing_field_is_refused(self, make_app: AppFactory, cache: Cache) -> None:
        received, socket = await self._receive(make_app, cache, _Post, {"author": "bob"})

        assert received == []
        assert [(status, code) for status, code, _ in _errors(socket)] == [(400, "payload.parameter.missing")]

    async def test_a_list_with_a_wrong_item_is_refused(self, make_app: AppFactory, cache: Cache) -> None:
        received, socket = await self._receive(make_app, cache, list[int], [1, "x"])

        assert received == []
        assert [status for status, _, _ in _errors(socket)] == [400]


class TestDispatchErrorHandlers:
    async def test_the_result_of_a_handler_is_sent_to_the_socket(self, make_app: AppFactory, cache: Cache) -> None:
        @dispatch_error_handler(ChannelNotFoundDispatchError, cache=cache)
        def handler(error: ChannelNotFoundDispatchError) -> dict[str, str]:
            return {"unknown": error.path}

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _send("/nope", "hello"), _sub("/other"))

        assert socket.sent == [{"unknown": "/nope"}, {"unknown": "/other"}]
        assert dispatcher.subscriptions == {}

    async def test_a_handler_receives_the_socket(self, make_app: AppFactory, cache: Cache) -> None:
        received: list[Any] = []

        @dispatch_error_handler(ChannelNotFoundDispatchError, cache=cache)
        def handler(response: WebSocketResponse) -> None:
            received.append(response)

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _send("/nope", "hello"))

        assert received == [socket]
        assert socket.sent == []

    async def test_an_awaitable_result_is_awaited(self, make_app: AppFactory, cache: Cache) -> None:
        @dispatch_error_handler(ChannelNotFoundDispatchError, cache=cache)
        def handler() -> _Deferred:
            return _Deferred("later")

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _send("/nope", "hello"))

        assert socket.sent == ["later"]

    async def test_a_handler_on_the_base_error_serves_channels(self, make_app: AppFactory, cache: Cache) -> None:
        @dispatch_error_handler(NotFoundDispatchError, cache=cache)
        def handler(error: NotFoundDispatchError) -> str:
            return type(error).__name__

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _send("/nope", "hello"))

        assert socket.sent == ["ChannelNotFoundDispatchError"]

    async def test_a_route_handler_does_not_serve_channels(self, make_app: AppFactory, cache: Cache) -> None:
        @dispatch_error_handler(RouteNotFoundDispatchError, cache=cache)
        def handler() -> str:
            return "route"

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _send("/nope", "hello"))

        assert _errors(socket) == [(404, "ws.channel.not_found", {"path": "/nope"})]

    async def test_a_handler_added_to_the_dispatcher_replaces_the_default(self, make_app: AppFactory) -> None:
        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        dispatcher.add_dispatch_error_handler(NotFoundDispatchError, lambda: "added")
        await _exchange(dispatcher, socket, _send("/nope", "hello"))

        assert socket.sent == ["added"]

    async def test_a_web_error_raised_by_a_handler_is_sent_back(self, make_app: AppFactory, cache: Cache) -> None:
        @dispatch_error_handler(ChannelNotFoundDispatchError, cache=cache)
        def handler() -> None:
            raise BadRequestError("Nope", "handler.nope")

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _send("/nope", "hello"))

        assert _errors(socket) == [(400, "handler.nope", {})]


class TestProtocol:
    @pytest.mark.parametrize(
        "payload",
        [
            "sub",
            ["sub"],
            {},
            {"action": 42},
            {"action": "shout"},
            {"action": "send", "path": "/chat/rooms"},
        ],
        ids=["text", "list", "no action", "action that is not text", "unknown action", "send without data"],
    )
    async def test_malformed_messages_are_bad_requests(self, make_app: AppFactory, payload: Any) -> None:
        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, payload)

        assert _errors(socket) == [(400, "ws.bad_request", {})]

    @pytest.mark.parametrize(
        ("payload", "code"),
        [
            ({"action": "sub"}, "payload.parameter.missing"),
            ({"action": "sub", "path": 42}, "payload.parameter.wrong_type"),
            ({"action": "unsub"}, "payload.parameter.missing"),
            ({"action": "send", "data": "hello"}, "payload.parameter.missing"),
        ],
        ids=["sub without a path", "sub with a path that is not text", "unsub without a path", "send without a path"],
    )
    async def test_an_invalid_action_payload_names_the_field(
        self, make_app: AppFactory, payload: dict[str, Any], code: str
    ) -> None:
        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, payload)

        assert _errors(socket) == [(400, code, {"path": "path"})]

    async def test_invalid_json_is_a_bad_request(self, make_app: AppFactory) -> None:
        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        sent = await client.websocket({"type": "websocket.connect"}, {"type": "websocket.receive", "text": "{"})

        replies = [json.loads(m["text"]) for m in sent if m["type"] == "websocket.send"]
        assert [(r["status"], r["errors"][0]["code"]) for r in replies] == [(400, "ws.bad_request")]


class TestGateDecorators:
    def test_with_gate_fills_the_bag_of_the_action(self) -> None:
        calls: list[str] = []

        @with_gate("send", _GateTracer, calls, tag="t")
        def handler() -> None:
            pass

        bag = _gate_bag(handler)

        assert list(bag.actions) == ["send"]
        assert list(bag.actions["send"].added) == [wrap_type(_GateTracer)]
        assert bag.actions["send"].added[wrap_type(_GateTracer)].args == (calls,)
        assert bag.actions["send"].added[wrap_type(_GateTracer)].kwargs == {"tag": "t"}
        assert bag.actions["send"].removed == []

    def test_with_gate_fills_one_bag_per_action(self) -> None:
        @with_gate(["sub", "send"], _GateBlocker)
        def handler() -> None:
            pass

        bag = _gate_bag(handler)

        assert list(bag.actions) == ["sub", "send"]
        assert all(list(b.added) == [wrap_type(_GateBlocker)] for b in bag.actions.values())

    def test_without_gate_only_removes_from_the_named_actions(self) -> None:
        @without_gate("sub", _GateBlocker)
        @with_gate(["sub", "send"], _GateBlocker)
        def handler() -> None:
            pass

        bag = _gate_bag(handler)

        assert bag.actions["sub"].removed == [wrap_type(_GateBlocker)]
        assert bag.actions["send"].removed == []

    def test_both_decorators_take_a_target(self) -> None:
        def handler() -> None:
            pass

        assert with_gate(handler, "send", _GateBlocker) is handler
        assert without_gate(handler, ["sub", "send"], _GateFailer) is handler
        bag = _gate_bag(handler)
        assert list(bag.actions["send"].added) == [wrap_type(_GateBlocker)]
        assert bag.actions["sub"].removed == [wrap_type(_GateFailer)]
        assert bag.actions["send"].removed == [wrap_type(_GateFailer)]

    def test_the_decorators_return_the_target_unchanged(self) -> None:
        def handler() -> None:
            pass

        assert with_gate("send", _GateBlocker)(handler) is handler
        assert without_gate("send", _GateBlocker)(handler) is handler

    def test_with_gate_without_a_gate_is_a_type_error(self) -> None:
        with pytest.raises(TypeError):
            with_gate("send")  # pyright: ignore[reportCallIssue]

    def test_without_gate_with_wrong_arguments_is_a_type_error(self) -> None:
        with pytest.raises(TypeError):
            without_gate()  # pyright: ignore[reportCallIssue]

    def test_gate_protocol_is_satisfied(self) -> None:
        gate: ChannelGate[...] = _GateBlocker()

        assert isinstance(gate, ChannelGate)


class TestGates:
    async def test_a_send_gate_wraps_the_channel(self, make_app: AppFactory, cache: Cache) -> None:
        calls: list[str] = []

        @topic("chat", cache=cache)
        class Chat:
            @with_gate("send", _GateTracer, calls)
            @channel("rooms")
            async def on_message(self) -> None:
                calls.append("channel")

        dispatcher = await _dispatcher(make_app)

        await _exchange(dispatcher, _Socket(), _send("/chat/rooms", None))

        assert calls == ["in:gate", "channel", "out:gate"]

    async def test_topic_gates_wrap_channel_gates(self, make_app: AppFactory, cache: Cache) -> None:
        calls: list[str] = []

        @with_gate("send", _GateTracer, calls, "topic")
        @topic("chat", cache=cache)
        class Chat:
            @with_gate("send", _GateMarker, calls)
            @channel("rooms")
            async def on_message(self) -> None:
                calls.append("channel")

        dispatcher = await _dispatcher(make_app)

        await _exchange(dispatcher, _Socket(), _send("/chat/rooms", None))

        assert calls == ["in:topic", "marker", "channel", "out:topic"]

    async def test_the_upper_decorator_is_the_outer_gate(self, make_app: AppFactory, cache: Cache) -> None:
        calls: list[str] = []

        @topic("chat", cache=cache)
        class Chat:
            @with_gate("send", _GateMarker, calls)
            @with_gate("send", _GateTracer, calls)
            @channel("rooms")
            async def on_message(self) -> None:
                calls.append("channel")

        dispatcher = await _dispatcher(make_app)

        await _exchange(dispatcher, _Socket(), _send("/chat/rooms", None))

        assert calls == ["marker", "in:gate", "channel", "out:gate"]

    async def test_channel_options_replace_the_topic_ones(self, make_app: AppFactory, cache: Cache) -> None:
        calls: list[str] = []

        @with_gate("send", _GateTracer, calls, "topic")
        @topic("chat", cache=cache)
        class Chat:
            @with_gate("send", _GateTracer, calls, "channel")
            @channel("rooms")
            async def on_message(self) -> None:
                calls.append("channel")

        dispatcher = await _dispatcher(make_app)

        await _exchange(dispatcher, _Socket(), _send("/chat/rooms", None))

        assert calls == ["in:channel", "channel", "out:channel"]

    async def test_a_channel_can_remove_a_topic_gate_for_one_action(self, make_app: AppFactory, cache: Cache) -> None:
        calls: list[str] = []

        @with_gate(["sub", "send"], _GateTracer, calls)
        @topic("chat", cache=cache)
        class Chat:
            @without_gate("send", _GateTracer)
            @channel("rooms")
            async def on_message(self) -> None:
                calls.append("channel")

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _send("/chat/rooms", None))
        await _exchange(dispatcher, socket, _sub("/chat/rooms"))

        assert calls == ["channel", "in:gate", "out:gate"]
        assert dispatcher.subscriptions == {"/chat/rooms": {socket}}

    async def test_a_gate_only_runs_for_its_actions(self, make_app: AppFactory, cache: Cache) -> None:
        calls: list[str] = []

        @topic("chat", cache=cache)
        class Chat:
            @with_gate("sub", _GateTracer, calls)
            @channel("rooms")
            async def on_message(self) -> None:
                calls.append("channel")

        dispatcher = await _dispatcher(make_app)

        await _exchange(dispatcher, _Socket(), _send("/chat/rooms", None))

        assert calls == ["channel"]

    async def test_a_send_gate_can_skip_the_channel(self, make_app: AppFactory, cache: Cache) -> None:
        calls: list[str] = []

        @topic("chat", cache=cache)
        class Chat:
            @with_gate("send", _GateBlocker)
            @channel("rooms")
            async def on_message(self) -> None:
                calls.append("channel")

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _send("/chat/rooms", None))

        assert calls == []
        assert socket.sent == []

    async def test_a_send_gate_error_is_sent_back(self, make_app: AppFactory, cache: Cache) -> None:
        calls: list[str] = []

        @topic("chat", cache=cache)
        class Chat:
            @with_gate("send", _GateFailer)
            @channel("rooms")
            async def on_message(self) -> None:
                calls.append("channel")

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _send("/chat/rooms", None))

        assert calls == []
        assert _errors(socket) == [(403, "test.gate.closed", {})]

    async def test_a_passing_sub_gate_subscribes(self, make_app: AppFactory, cache: Cache) -> None:
        calls: list[str] = []

        @topic("chat", cache=cache)
        class Chat:
            @with_gate("sub", _GateTracer, calls)
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _sub("/chat/rooms"))

        assert calls == ["in:gate", "out:gate"]
        assert dispatcher.subscriptions == {"/chat/rooms": {socket}}

    async def test_a_sub_gate_that_stops_does_not_subscribe(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @with_gate("sub", _GateBlocker)
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _sub("/chat/rooms"))

        assert dispatcher.subscriptions == {}
        assert socket.sent == []

    async def test_a_sub_gate_error_is_sent_back(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @with_gate("sub", _GateFailer)
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _sub("/chat/rooms"))

        assert dispatcher.subscriptions == {}
        assert _errors(socket) == [(403, "test.gate.closed", {})]

    async def test_every_channel_of_a_path_must_let_the_sub_through(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        @topic("chat", cache=cache)
        class Locked:
            @with_gate("sub", _GateBlocker)
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)

        await _exchange(dispatcher, _Socket(), _sub("/chat/rooms"))

        assert dispatcher.subscriptions == {}

    async def test_a_gate_receives_the_action_and_the_channel(self, make_app: AppFactory, cache: Cache) -> None:
        seen: list[tuple[str, str, dict[str, str]]] = []

        @with_gate(["sub", "send"], _GateWitness, seen)
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms/{room}")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, _sub("/chat/rooms/7"), _send("/chat/rooms/8", None))

        assert seen == [("sub", "/chat/rooms/{room}", {"room": "7"}), ("send", "/chat/rooms/{room}", {"room": "8"})]

    async def test_gate_dependencies_are_injected(self, make_app: AppFactory, cache: Cache) -> None:
        class Counter:
            def __init__(self) -> None:
                self.hits = 0

        class Counting:
            def __init__(self, counter: Counter) -> None:
                self.counter = counter

            def options(self) -> None:
                pass

            async def handle(self, next: Callable[[], Awaitable[Any]]) -> Any:
                self.counter.hits += 1
                return await next()

        @with_gate("send", Counting)
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        services = ServiceCollection()
        services.add_singleton(Counter)
        blnt = await make_app(services=services)
        dispatcher = await blnt.injector.require(ChannelDispatcher)

        await _exchange(dispatcher, _Socket(), _send("/chat/rooms", None), _send("/chat/rooms", None))

        assert (await blnt.injector.require(Counter)).hits == 2

    async def test_a_gate_is_logged_as_a_gate(
        self, make_app: AppFactory, cache: Cache, caplog: pytest.LogCaptureFixture
    ) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @with_gate("send", _GateBlocker)
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)
        caplog.set_level(logging.DEBUG)

        await _exchange(dispatcher, _Socket(), _send("/chat/rooms", None))

        assert "Calling gate _GateBlocker" in caplog.text

    @pytest.mark.parametrize("action", ["unsub", "close"])
    async def test_a_gate_on_an_ungated_action_is_an_init_error(
        self, make_app: AppFactory, cache: Cache, action: str
    ) -> None:
        @with_gate(action, _GateFailer)
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        with pytest.raises(InitError, match=f"action '{action}', which runs no gates"):
            await _dispatcher(make_app)

    async def test_a_gate_on_an_unknown_action_is_an_init_error(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @with_gate("shout", _GateBlocker)
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        with pytest.raises(InitError, match="unknown action 'shout'"):
            await _dispatcher(make_app)


class TestActionDecorators:
    def test_channel_action_registers_the_handler(self, cache: Cache) -> None:
        @channel_action("ping", cache=cache)
        def ping() -> None:
            pass

        actions = list(cache.get(ChannelAction.KEY, hint=ChannelAction))

        assert [(a.name, a.func) for a in actions] == [("ping", wrap_func(ping))]

    def test_channel_action_returns_the_handler_unchanged(self, cache: Cache) -> None:
        def ping() -> None:
            pass

        assert channel_action("ping", cache=cache)(ping) is ping
        assert channel_action("pong", ping, cache=cache) is ping
        assert sorted(a.name for a in cache.get(ChannelAction.KEY, hint=ChannelAction)) == ["ping", "pong"]

    @pytest.mark.parametrize("args", [(), (42,)], ids=["no name", "name that is not text"])
    def test_wrong_arguments_are_a_type_error(self, cache: Cache, args: tuple[Any, ...]) -> None:
        with pytest.raises(TypeError):
            channel_action(*args, cache=cache)

    def test_an_action_is_gated_by_default(self, cache: Cache) -> None:
        @channel_action("ping", cache=cache)
        def ping() -> None:
            pass

        @channel_action("pong", gated=False, cache=cache)
        def pong() -> None:
            pass

        actions = {a.name: a.gated for a in cache.get(ChannelAction.KEY, hint=ChannelAction)}

        assert actions == {"ping": True, "pong": False}

    def test_an_action_has_no_owner(self) -> None:
        def ping() -> None:
            pass

        assert ChannelAction("ping", wrap_func(ping)).owner is None


class TestActions:
    async def test_a_registered_action_is_called(self, make_app: AppFactory, cache: Cache) -> None:
        @channel_action("ping", cache=cache)
        async def ping(request: ActionRequest, response: WebSocketResponse) -> None:
            await response.send(json={"action": request.action.name, "content": request.content})

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, {"action": "ping", "extra": 1})

        assert socket.sent == [{"action": "ping", "content": {"action": "ping", "extra": 1}}]

    async def test_an_awaitable_result_is_awaited(self, make_app: AppFactory, cache: Cache) -> None:
        calls: list[str] = []

        @channel_action("ping", cache=cache)
        def ping() -> _Later:
            return _Later(calls)

        dispatcher = await _dispatcher(make_app)

        await _exchange(dispatcher, _Socket(), {"action": "ping"})

        assert calls == ["awaited"]

    async def test_a_handler_error_is_sent_back(self, make_app: AppFactory, cache: Cache) -> None:
        @channel_action("ping", cache=cache)
        def ping() -> None:
            raise BadRequestError("Nope", "test.ping.nope")

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, {"action": "ping"})

        assert _errors(socket) == [(400, "test.ping.nope", {})]

    async def test_the_payload_is_mapped(self, make_app: AppFactory, cache: Cache) -> None:
        received: list[_Shout] = []

        @channel_action("shout", cache=cache)
        def shout(payload: Annotated[_Shout, ActionPayload()]) -> None:
            received.append(payload)

        dispatcher = await _dispatcher(make_app)

        await _exchange(dispatcher, _Socket(), {"action": "shout", "path": "/chat", "text": "hey"})

        assert received == [_Shout("/chat", "hey")]

    async def test_an_invalid_payload_names_the_field(self, make_app: AppFactory, cache: Cache) -> None:
        @channel_action("shout", cache=cache)
        def shout(payload: Annotated[_Shout, ActionPayload()]) -> None:
            pass

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, {"action": "shout", "path": "/chat"})

        assert _errors(socket) == [(400, "payload.parameter.missing", {"path": "text"})]

    async def test_a_registered_action_replaces_the_builtin_one(self, make_app: AppFactory, cache: Cache) -> None:
        calls: list[str] = []

        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        @channel_action("sub", cache=cache)
        def sub() -> None:
            calls.append("sub")

        dispatcher = await _dispatcher(make_app)

        await _exchange(dispatcher, _Socket(), _sub("/chat/rooms"))

        assert calls == ["sub"]
        assert dispatcher.subscriptions == {}

    async def test_two_handlers_for_one_action_are_an_init_error(self, make_app: AppFactory, cache: Cache) -> None:
        @channel_action("ping", cache=cache)
        def first() -> None:
            pass

        @channel_action("ping", cache=cache)
        def second() -> None:
            pass

        with pytest.raises(InitError, match="action 'ping' already has handler"):
            await _dispatcher(make_app)

    @pytest.mark.parametrize("wrap", [False, True], ids=["function", "wrapped function"])
    async def test_add_action(self, make_app: AppFactory, wrap: bool) -> None:
        calls: list[str] = []

        def ping() -> None:
            calls.append("ping")

        dispatcher = await _dispatcher(make_app)

        dispatcher.add_action("ping", wrap_func(ping) if wrap else ping)
        await _exchange(dispatcher, _Socket(), {"action": "ping"})

        assert calls == ["ping"]

    async def test_a_gate_on_an_ungated_registered_action_is_an_init_error(
        self, make_app: AppFactory, cache: Cache
    ) -> None:
        @channel_action("ping", gated=False, cache=cache)
        def ping() -> None:
            pass

        @topic("chat", cache=cache)
        class Chat:
            @with_gate("ping", _GateBlocker)
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        with pytest.raises(InitError, match="action 'ping', which runs no gates"):
            await _dispatcher(make_app)

    async def test_add_action_can_declare_an_ungated_action(self, make_app: AppFactory) -> None:
        class Chat:
            @with_gate("ping", _GateBlocker)
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)
        dispatcher.add_action("ping", lambda: None, gated=False)

        with pytest.raises(InitError, match="action 'ping', which runs no gates"):
            dispatcher.add_topic(wrap_type(Chat), "chat")

    async def test_a_builtin_override_can_declare_gates(self, make_app: AppFactory, cache: Cache) -> None:
        calls: list[str] = []

        @channel_action("unsub", cache=cache)
        async def unsub(request: ActionRequest, dispatcher: ChannelDispatcher) -> None:
            async def _terminal() -> None:
                calls.append("unsub")

            channels, _ = dispatcher.find_channels(request.content["path"])
            for endpoint in channels:
                async with dispatcher.injector.get_scoped_injector() as scoped:
                    await dispatcher.run_gates("unsub", endpoint, scoped, _terminal)

        @topic("chat", cache=cache)
        class Chat:
            @with_gate("unsub", _GateTracer, calls)
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)

        await _exchange(dispatcher, _Socket(), _unsub("/chat/rooms"))

        assert calls == ["in:gate", "unsub", "out:gate"]

    async def test_find_channels_returns_the_path_params(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms/{room}")
            async def on_message(self) -> None:
                pass

        dispatcher = await _dispatcher(make_app)

        channels, path_params = dispatcher.find_channels("/chat/rooms/3")

        assert [c.path for c in channels] == ["/chat/rooms/{room}"]
        assert path_params == {"room": "3"}

    async def test_an_extension_action_can_run_the_gates(self, make_app: AppFactory, cache: Cache) -> None:
        calls: list[str] = []

        @topic("chat", cache=cache)
        class Chat:
            @with_gate("shout", _GateTracer, calls)
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        @channel_action("shout", cache=cache)
        async def shout(
            payload: Annotated[_Shout, ActionPayload()],
            request: ActionRequest,
            dispatcher: ChannelDispatcher,
        ) -> None:
            async def _terminal() -> None:
                calls.append(payload.text)

            channels, _ = dispatcher.find_channels(payload.path)
            for endpoint in channels:
                async with dispatcher.injector.get_scoped_injector() as scoped:
                    await dispatcher.run_gates(request.action.name, endpoint, scoped, _terminal)

        dispatcher = await _dispatcher(make_app)

        await _exchange(dispatcher, _Socket(), {"action": "shout", "path": "/chat/rooms", "text": "hey"})

        assert calls == ["in:gate", "hey", "out:gate"]


class TestWebSocketContext:
    async def test_send_reaches_every_subscriber_of_the_path(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms/{room}")
            async def on_message(self) -> None:
                pass

        blnt = await make_app()
        dispatcher = await blnt.injector.require(ChannelDispatcher)
        context = await blnt.injector.require(WebSocketContext)
        first, second, other = _Socket(), _Socket(), _Socket()
        await _exchange(dispatcher, first, _sub("/chat/rooms/1"))
        await _exchange(dispatcher, second, _sub("/chat/rooms/1"))
        await _exchange(dispatcher, other, _sub("/chat/rooms/2"))

        await context.send("/chat/rooms/1", {"text": "hello"})

        assert first.sent == [{"text": "hello"}]
        assert second.sent == [{"text": "hello"}]
        assert other.sent == []

    async def test_a_failing_socket_does_not_stop_the_broadcast(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self, text: Annotated[str, Message()], context: WebSocketContext) -> None:
                await context.send("/chat/rooms", text)

        dispatcher = await _dispatcher(make_app)
        sockets = [_Socket(), _BrokenSocket(), _Socket(), _BrokenSocket(), _Socket()]
        for socket in sockets:
            await _exchange(dispatcher, socket, _sub("/chat/rooms"))
        sender = _Socket()

        await _exchange(dispatcher, sender, _send("/chat/rooms", "hello"))

        assert [socket.sent for socket in sockets if not isinstance(socket, _BrokenSocket)] == [["hello"]] * 3
        assert sender.sent == []

    async def test_a_failing_socket_loses_all_its_subscriptions(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms/{room}")
            async def on_message(self) -> None:
                pass

        blnt = await make_app()
        dispatcher = await blnt.injector.require(ChannelDispatcher)
        context = await blnt.injector.require(WebSocketContext)
        broken, healthy = _BrokenSocket(), _Socket()
        await _exchange(dispatcher, broken, _sub("/chat/rooms/1"), _sub("/chat/rooms/2"))
        await _exchange(dispatcher, healthy, _sub("/chat/rooms/1"))

        await context.send("/chat/rooms/1", "hello")

        assert dispatcher.subscriptions == {"/chat/rooms/1": {healthy}}
        assert _subscribed(dispatcher) == {healthy: {"/chat/rooms/1"}, broken: set()}
        assert healthy.sent == ["hello"]

    async def test_a_dropped_socket_can_still_be_removed(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        blnt = await make_app()
        dispatcher = await blnt.injector.require(ChannelDispatcher)
        context = await blnt.injector.require(WebSocketContext)
        broken = _BrokenSocket()
        await _exchange(dispatcher, broken, _sub("/chat/rooms"))
        await context.send("/chat/rooms", "hello")

        await dispatcher.remove_connection(broken)

        assert dispatcher.subscriptions == {}
        assert dispatcher.connections == {}

    async def test_send_to_a_path_without_subscriber_does_nothing(self, make_app: AppFactory) -> None:
        blnt = await make_app()
        context = await blnt.injector.require(WebSocketContext)

        await context.send("/chat/rooms/1", "hello")

    async def test_a_channel_can_broadcast_to_its_path(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms/{room}")
            async def on_message(
                self,
                room: Annotated[int, PathParam()],
                text: Annotated[str, Message()],
                context: WebSocketContext,
            ) -> None:
                await context.send(f"/chat/rooms/{room}", text.upper())

        dispatcher = await _dispatcher(make_app)
        listener, sender = _Socket(), _Socket()
        await _exchange(dispatcher, listener, _sub("/chat/rooms/1"))

        await _exchange(dispatcher, sender, _send("/chat/rooms/1", "hello"))

        assert listener.sent == ["HELLO"]
        assert sender.sent == []


class TestWebSocketConnection:
    def test_headers_are_looked_up_without_case(self) -> None:
        connection = WebSocketConnection("/ws", {"X-Token": "abc"}, {"q": ["1"]})

        assert connection.path == "/ws"
        assert connection.headers == {"x-token": "abc"}
        assert connection.has_header("X-TOKEN")
        assert connection.get_header("x-Token") == "abc"
        assert not connection.has_header("other")
        assert connection.query_params == {"q": ["1"]}

    def test_an_empty_connection(self) -> None:
        connection = WebSocketConnection()

        assert (connection.path, connection.headers, connection.query_params) == ("", {}, {})

    def test_request_metadata_is_satisfied(self) -> None:
        metadata: RequestMetadata = WebSocketConnection()

        assert metadata.query_params == {}


class TestConnections:
    async def test_an_added_connection_is_injected_in_actions(self, make_app: AppFactory, cache: Cache) -> None:
        received: list[Any] = []

        @channel_action("ping", cache=cache)
        def ping(connection: WebSocketConnection, metadata: RequestMetadata) -> None:
            received.extend([connection, metadata])

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()
        connection = WebSocketConnection("/ws")
        dispatcher.add_connection(socket, connection)

        await _exchange(dispatcher, socket, {"action": "ping"})

        assert received == [connection, connection]

    async def test_the_connection_is_injected_in_channels(self, make_app: AppFactory, cache: Cache) -> None:
        received: list[Any] = []

        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self, connection: WebSocketConnection, metadata: RequestMetadata) -> None:
                received.extend([connection, metadata])

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()
        connection = WebSocketConnection("/ws")
        dispatcher.add_connection(socket, connection)

        await _exchange(dispatcher, socket, _send("/chat/rooms", None))

        assert received == [connection, connection]

    async def test_a_socket_without_a_connect_gets_an_empty_connection(
        self, make_app: AppFactory, cache: Cache
    ) -> None:
        received: list[WebSocketConnection] = []

        @channel_action("ping", cache=cache)
        def ping(connection: WebSocketConnection) -> None:
            received.append(connection)

        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, {"action": "ping"}, {"action": "ping"})

        assert received[0] is received[1]
        assert received[0].headers == {}
        assert list(dispatcher.connections) == [socket]

    async def test_remove_connection_forgets_the_connection(self, make_app: AppFactory) -> None:
        dispatcher = await _dispatcher(make_app)
        socket = _Socket()
        dispatcher.add_connection(socket, WebSocketConnection())

        await dispatcher.remove_connection(socket)

        assert dispatcher.connections == {}


class TestAsgi:
    async def test_messages_flow_through_the_application(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms/{room}")
            async def on_message(
                self,
                room: Annotated[int, PathParam()],
                text: Annotated[str, Message()],
                context: WebSocketContext,
            ) -> None:
                await context.send(f"/chat/rooms/{room}", {"room": room, "text": text})

        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        sent = await client.websocket(
            {"type": "websocket.connect"},
            ws_message(_sub("/chat/rooms/42")),
            ws_message(_send("/chat/rooms/42", "hello")),
        )

        assert sent[0] == {"type": "websocket.accept"}
        assert [json.loads(m["text"]) for m in sent[1:]] == [{"room": 42, "text": "hello"}]

    async def test_the_handshake_builds_the_connection(self, make_app: AppFactory, cache: Cache) -> None:
        received: list[WebSocketConnection] = []

        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self, connection: WebSocketConnection) -> None:
                received.append(connection)

        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        await client.websocket(
            {"type": "websocket.connect"},
            ws_message(_send("/chat/rooms", None)),
            path="/socket",
            query="room=1&room=2&empty=",
            headers=[(b"X-Client", b"tests")],
        )

        [connection] = received
        assert connection.path == "/socket"
        assert connection.get_header("x-client") == "tests"
        assert connection.query_params == {"room": ["1", "2"], "empty": [""]}

    async def test_disconnecting_releases_the_subscriptions(self, make_app: AppFactory, cache: Cache) -> None:
        @topic("chat", cache=cache)
        class Chat:
            @channel("rooms")
            async def on_message(self) -> None:
                pass

        blnt = await make_app()
        dispatcher = await blnt.injector.require(ChannelDispatcher)
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        await client.websocket({"type": "websocket.connect"}, ws_message(_sub("/chat/rooms")))

        assert dispatcher.subscriptions == {}
        assert dispatcher.connections == {}
