import json
from collections.abc import Generator
from dataclasses import dataclass
from typing import Annotated, Any, Literal

import pytest
from escondite import Cache
from peritype import wrap_func, wrap_type
from soupape import ServiceCollection

from bolinette.core import meta
from bolinette.web import (
    AsgiApplication,
    Message,
    PathParam,
    WebSocketContext,
    WebSocketResponse,
    channel,
    dispatch_error_handler,
    get,
    topic,
)
from bolinette.web._endpoints import Channel, ChannelProperties, EndpointBucket
from bolinette.web._endpoints._channels import ChannelDispatcher, WebSocketTopicMeta
from bolinette.web._endpoints._routes import RouteDispatcher
from bolinette.web.exceptions import (
    BadRequestError,
    ChannelNotFoundDispatchError,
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


def _sub(path: Any) -> dict[str, Any]:
    return {"action": "sub", "path": path}


def _unsub(path: Any) -> dict[str, Any]:
    return {"action": "unsub", "path": path}


def _send(path: Any, data: Any) -> dict[str, Any]:
    return {"action": "send", "path": path, "data": data}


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
        assert dispatcher.connections == {socket: {"/chat/rooms/42"}}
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
        assert dispatcher.connections == {socket: {"/chat/rooms/2"}}
        assert socket.sent == []

    async def test_unsubscribing_from_the_last_path_forgets_the_socket(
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
        assert dispatcher.connections == {}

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
        assert dispatcher.connections == {second: {"/chat/rooms/1"}}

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
        topic("chat", cache=cache)(type("Chat", (), {"on_message": channel("rooms")(on_message)}))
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
            {"action": "shout"},
            {"action": "sub"},
            {"action": "sub", "path": 42},
            {"action": "unsub"},
            {"action": "send", "path": "/chat/rooms"},
            {"action": "send", "data": "hello"},
        ],
        ids=[
            "text",
            "list",
            "no action",
            "unknown action",
            "sub without a path",
            "sub with a path that is not text",
            "unsub without a path",
            "send without data",
            "send without a path",
        ],
    )
    async def test_malformed_messages_are_bad_requests(self, make_app: AppFactory, payload: Any) -> None:
        dispatcher = await _dispatcher(make_app)
        socket = _Socket()

        await _exchange(dispatcher, socket, payload)

        assert _errors(socket) == [(400, "ws.bad_request", {})]

    async def test_invalid_json_is_a_bad_request(self, make_app: AppFactory) -> None:
        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        sent = await client.websocket({"type": "websocket.connect"}, {"type": "websocket.receive", "text": "{"})

        replies = [json.loads(m["text"]) for m in sent if m["type"] == "websocket.send"]
        assert [(r["status"], r["errors"][0]["code"]) for r in replies] == [(400, "ws.bad_request")]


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
