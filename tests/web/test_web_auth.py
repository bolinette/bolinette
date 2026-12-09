import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from escondite import Cache

from bolinette.core import Bolinette, make_bolinette
from bolinette.core.exceptions import InitError
from bolinette.web import (
    AsgiApplication,
    BlntAuthOptions,
    Controller,
    WebExtension,
    channel,
    controller,
    get,
    topic,
    with_gate,
    with_middleware,
)
from bolinette.web.auth import (
    Authenticated,
    AuthProvider,
    AuthProviders,
    BolinetteAuthProvider,
    JwtClaims,
    auth_provider,
    blnt_auth_user_transformer,
)
from bolinette.web.exceptions import ForbiddenError, UnauthorizedError
from tests.web.conftest import AppFactory, AsgiClient, blnt_auth_env, write_env, ws_message

HMAC_KEY = "0123456789abcdef0123456789abcdef"
OTHER_HMAC_KEY = "fedcba9876543210fedcba9876543210"


def _hmac(kid: str = "main", key: str = HMAC_KEY) -> str:
    return f'kid = "{kid}"\ntype = "HS256"\nkey = "{key}"'


def _hmac_file(key_file: Path) -> str:
    return f'kid = "main"\ntype = "HS256"\nkey_file = "{key_file}"'


def _rsa(kid: str = "main", **fields: Path | str) -> str:
    return "\n".join([f'kid = "{kid}"', 'type = "RS256"', *(f'{name} = "{value}"' for name, value in fields.items())])


def _encryption(*keys: tuple[str, str, Path], active: str = "enc") -> str:
    tables = "".join(
        f'\n[[blntauth.encryption.keys]]\nkid = "{kid}"\ntype = "{algo}"\nfile = "{file}"\n' for kid, algo, file in keys
    )
    return f'\n[blntauth.encryption]\nactive = "{active}"\n{tables}'


def _token(kid: Any, body: str = "") -> str:
    header = base64.urlsafe_b64encode(json.dumps({"kid": kid}).encode()).decode().rstrip("=")
    return f"{header}.{body}"


def _header(token: str) -> dict[str, Any]:
    segment = token.split(".", 1)[0]
    return json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))


def _forge(claims: dict[str, Any], kid: str = "main") -> str:
    from joserfc import jwt as jose_jwt
    from joserfc.jwk import OctKey

    return jose_jwt.encode({"alg": "HS256", "kid": kid}, claims, OctKey.import_key(HMAC_KEY))


_BOB = _token("user", "bob")
_ALICE = _token("user", "alice")


class UserInfo:
    def __init__(self, name: str) -> None:
        self.name = name


def _transformer(cache: Cache) -> None:
    @blnt_auth_user_transformer(cache=cache)
    class Transformer:
        def check_user(self, payload: dict[str, Any], /) -> UserInfo:
            if payload.get("password") != "hunter2":
                raise UnauthorizedError("Bad credentials", "auth.bad_credentials")
            return UserInfo(str(payload["name"]))

        def user_from_claims(self, claims: dict[str, Any], /) -> UserInfo:
            return UserInfo(claims["name"])

        def user_to_claims(self, user_info: UserInfo, /) -> dict[str, Any]:
            return {"name": user_info.name}


def _me_controller(cache: Cache) -> None:
    @controller("me", cache=cache)
    class MeCtrl(Controller):
        @with_middleware(Authenticated)
        @get("")
        async def who(self, user: UserInfo) -> str:
            return user.name

        @with_middleware(Authenticated, query_param="token")
        @get("query")
        async def who_by_query(self, user: UserInfo) -> str:
            return user.name


def _chat_topic(cache: Cache, received: list[str], **options: Any) -> None:
    @with_gate(["sub", "send"], Authenticated, **options)
    @topic("chat", cache=cache)
    class Chat:
        @channel("rooms")
        async def on_message(self, user: UserInfo) -> None:
            received.append(user.name)


def _replies(sent: list[dict[str, Any]]) -> list[tuple[int, str]]:
    replies = [json.loads(m["text"]) for m in sent if m["type"] == "websocket.send"]
    return [(reply["status"], reply["errors"][0]["code"]) for reply in replies]


_SEND = {"action": "send", "path": "/chat/rooms", "data": None}


async def _auth_app(cache: Cache, options: BlntAuthOptions | None = None) -> Bolinette:
    blnt = await make_bolinette(
        [WebExtension(blnt_auth=options if options is not None else BlntAuthOptions())],
        cache=cache,
    )
    await blnt.startup()
    return blnt


def _rsa_keys(tmp_cwd: Path, passphrase: bytes | None = None) -> tuple[Path, Path]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    encryption = serialization.BestAvailableEncryption(passphrase) if passphrase else serialization.NoEncryption()
    private = tmp_cwd / "private.pem"
    public = tmp_cwd / "public.pem"
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption))
    public.write_bytes(
        key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    return private, public


def _rsa_jwks(tmp_cwd: Path) -> tuple[Path, Path]:
    from joserfc.jwk import RSAKey

    key = RSAKey.generate_key(2048)
    private = tmp_cwd / "private.jwk.json"
    public = tmp_cwd / "public.jwk.json"
    private.write_text(json.dumps(key.as_dict(private=True)))
    public.write_text(json.dumps(key.as_dict(private=False)))
    return private, public


def _encryption_key(tmp_cwd: Path, name: str, size: int) -> Path:
    import os

    path = tmp_cwd / f"{name}.aes"
    path.write_bytes(os.urandom(size))
    return path


class _Provider:
    key_ids = ("custom",)

    def validate(self, token: str) -> dict[str, Any]:
        return {"name": token.split(".", 1)[1]}


class _UserProvider:
    key_ids = ("user",)

    def validate(self, token: str) -> Any:
        return UserInfo(token.split(".", 1)[1])


class TestAuthProviders:
    async def test_without_any_provider(self, make_app: AppFactory) -> None:
        blnt = await make_app()
        providers = await blnt.injector.require(AuthProviders)

        assert await providers.get_providers() == {}
        with pytest.raises(UnauthorizedError) as raised:
            await providers.validate(_token("custom", "bob"))
        assert raised.value.error_code == "auth.token.unverified"

    async def test_a_cached_provider_is_used(self, make_app: AppFactory, cache: Cache) -> None:
        auth_provider(_Provider, cache=cache)
        blnt = await make_app()
        providers = await blnt.injector.require(AuthProviders)

        assert await providers.validate(_token("custom", "bob")) == {"name": "bob"}
        assert list(await providers.get_providers()) == ["custom"]

    async def test_a_provider_is_picked_by_key_id(self, make_app: AppFactory, cache: Cache) -> None:
        auth_provider(_Provider, cache=cache)
        auth_provider(_UserProvider, cache=cache)
        blnt = await make_app()
        providers = await blnt.injector.require(AuthProviders)

        assert await providers.validate(_token("custom", "bob")) == {"name": "bob"}
        assert (await providers.validate(_token("user", "alice"))).name == "alice"

    @pytest.mark.parametrize(
        "token",
        [
            _token("unknown", "bob"),
            "not a token",
            "!!!.payload",
            base64.urlsafe_b64encode(b"[1]").decode() + ".payload",
            _token(42, "bob"),
            _token(None, "bob"),
        ],
        ids=["unknown key id", "no segment", "not base64", "not an object", "key id not a string", "no key id"],
    )
    async def test_an_unroutable_token_is_unverified(self, make_app: AppFactory, cache: Cache, token: str) -> None:
        auth_provider(_Provider, cache=cache)
        blnt = await make_app()
        providers = await blnt.injector.require(AuthProviders)

        with pytest.raises(UnauthorizedError) as raised:
            await providers.validate(token)

        assert raised.value.error_code == "auth.token.unverified"

    async def test_two_providers_with_the_same_key_id(self, make_app: AppFactory, cache: Cache) -> None:
        class Clone:
            key_ids = ("custom",)

            def validate(self, token: str) -> dict[str, Any]:
                return {}

        auth_provider(_Provider, cache=cache)
        auth_provider(Clone, cache=cache)
        blnt = await make_app()
        providers = await blnt.injector.require(AuthProviders)

        with pytest.raises(InitError, match="both declare the key id 'custom'"):
            await providers.get_providers()

    async def test_add_provider_registers_another_one(self, make_app: AppFactory) -> None:
        class Second:
            key_ids = ("second",)

            def validate(self, token: str) -> dict[str, Any]:
                return {"from": "second"}

        blnt = await make_app()
        blnt.injector.services.add_singleton(Second)
        providers = await blnt.injector.require(AuthProviders)

        providers.add_provider(Second)
        providers.add_provider(Second)

        assert await providers.validate(_token("second")) == {"from": "second"}

    def test_the_protocol_shape(self) -> None:
        provider: AuthProvider = _Provider()

        assert provider.key_ids == ("custom",)


class TestAuthenticatedMiddleware:
    async def test_missing_header(self, make_app: AppFactory, cache: Cache) -> None:
        _me_controller(cache)
        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        result = await client.request("GET", "/me")

        assert result.status == 401
        assert result.json()["errors"][0]["code"] == "unauthorized"

    async def test_bad_header_format(self, make_app: AppFactory, cache: Cache) -> None:
        _me_controller(cache)
        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        result = await client.request("GET", "/me", headers=[(b"authorization", b"Basic abc")])

        assert result.status == 400
        assert result.json()["errors"][0]["code"] == "auth.token.bad_format"

    async def test_the_user_info_reaches_the_route(self, make_app: AppFactory, cache: Cache) -> None:
        _me_controller(cache)
        auth_provider(_UserProvider, cache=cache)
        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        result = await client.request("GET", "/me", headers=[(b"authorization", f"Bearer {_BOB}".encode())])

        assert result.text == "bob"

    async def test_a_query_token_is_ignored_by_default(self, make_app: AppFactory, cache: Cache) -> None:
        _me_controller(cache)
        auth_provider(_UserProvider, cache=cache)
        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        result = await client.request("GET", "/me", query=f"token={_BOB}")

        assert result.status == 401
        assert result.json()["errors"][0]["code"] == "unauthorized"

    async def test_a_query_token_is_accepted_when_opted_in(self, make_app: AppFactory, cache: Cache) -> None:
        _me_controller(cache)
        auth_provider(_UserProvider, cache=cache)
        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        result = await client.request("GET", "/me/query", query=f"token={_BOB}")

        assert result.text == "bob"

    async def test_the_header_wins_over_the_query_token(self, make_app: AppFactory, cache: Cache) -> None:
        _me_controller(cache)
        auth_provider(_UserProvider, cache=cache)
        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        result = await client.request(
            "GET", "/me/query", query=f"token={_BOB}", headers=[(b"authorization", f"Bearer {_ALICE}".encode())]
        )

        assert result.text == "alice"

    async def test_an_opted_in_route_without_any_token(self, make_app: AppFactory, cache: Cache) -> None:
        _me_controller(cache)
        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        result = await client.request("GET", "/me/query")

        assert result.status == 401
        assert result.json()["errors"][0]["code"] == "unauthorized"

    async def test_an_empty_bearer_token_is_missing(self, make_app: AppFactory, cache: Cache) -> None:
        _me_controller(cache)
        auth_provider(_UserProvider, cache=cache)
        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        result = await client.request("GET", "/me", headers=[(b"authorization", b"Bearer ")])

        assert result.status == 401
        assert result.json()["errors"][0]["code"] == "unauthorized"

    async def test_an_empty_query_token_is_missing(self, make_app: AppFactory, cache: Cache) -> None:
        _me_controller(cache)
        auth_provider(_UserProvider, cache=cache)
        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        result = await client.request("GET", "/me/query", query="token=")

        assert result.status == 401
        assert result.json()["errors"][0]["code"] == "unauthorized"


class TestAuthenticatedGate:
    async def test_a_header_token_reaches_the_channel(self, make_app: AppFactory, cache: Cache) -> None:
        received: list[str] = []
        _chat_topic(cache, received)
        auth_provider(_UserProvider, cache=cache)
        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        sent = await client.websocket(
            {"type": "websocket.connect"}, ws_message(_SEND), headers=[(b"authorization", f"Bearer {_BOB}".encode())]
        )

        assert _replies(sent) == []
        assert received == ["bob"]

    async def test_a_query_token_is_accepted_when_opted_in(self, make_app: AppFactory, cache: Cache) -> None:
        received: list[str] = []
        _chat_topic(cache, received, query_param="token")
        auth_provider(_UserProvider, cache=cache)
        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        sent = await client.websocket({"type": "websocket.connect"}, ws_message(_SEND), query=f"token={_BOB}")

        assert _replies(sent) == []
        assert received == ["bob"]

    async def test_a_query_token_is_ignored_by_default(self, make_app: AppFactory, cache: Cache) -> None:
        received: list[str] = []
        _chat_topic(cache, received)
        auth_provider(_UserProvider, cache=cache)
        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        sent = await client.websocket({"type": "websocket.connect"}, ws_message(_SEND), query=f"token={_BOB}")

        assert _replies(sent) == [(401, "unauthorized")]
        assert received == []

    @pytest.mark.parametrize(
        ("headers", "expected"),
        [
            ([], (401, "unauthorized")),
            ([(b"authorization", b"Basic abc")], (400, "auth.token.bad_format")),
            ([(b"authorization", b"Bearer nope")], (401, "auth.token.unverified")),
        ],
        ids=["no token", "not a bearer token", "unverified token"],
    )
    async def test_a_refused_token_stops_the_send(
        self, make_app: AppFactory, cache: Cache, headers: list[tuple[bytes, bytes]], expected: tuple[int, str]
    ) -> None:
        received: list[str] = []
        _chat_topic(cache, received)
        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        sent = await client.websocket({"type": "websocket.connect"}, ws_message(_SEND), headers=headers)

        assert _replies(sent) == [expected]
        assert received == []

    async def test_a_refused_token_stops_the_subscription(self, make_app: AppFactory, cache: Cache) -> None:
        _chat_topic(cache, [])
        blnt = await make_app()
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        sent = await client.websocket(
            {"type": "websocket.connect"}, ws_message({"action": "sub", "path": "/chat/rooms"})
        )

        assert _replies(sent) == [(401, "unauthorized")]


async def _start_failing(cache: Cache) -> InitError:
    blnt = await make_bolinette([WebExtension(blnt_auth=BlntAuthOptions())], cache=cache)
    with pytest.raises(InitError) as raised:
        await blnt.startup()
    await blnt.dispose()
    return raised.value


class TestBolinetteAuthProvider:
    async def test_hmac_inline_key(self, cache: Cache, env_folder: Path) -> None:
        blnt_auth_env(env_folder, _hmac())
        _transformer(cache)
        _me_controller(cache)
        blnt = await _auth_app(cache)
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        tokens = (await client.json_request("POST", "/auth", {"name": "bob", "password": "hunter2"})).json()
        result = await client.request(
            "GET", "/me", headers=[(b"authorization", f"Bearer {tokens['access_token']}".encode())]
        )

        assert sorted(tokens) == ["access_token", "refresh_token"]
        assert result.text == "bob"
        await blnt.dispose()

    async def test_hmac_key_file(self, cache: Cache, env_folder: Path, tmp_cwd: Path) -> None:
        key_file = tmp_cwd / "hmac.key"
        key_file.write_text(HMAC_KEY)
        blnt_auth_env(env_folder, _hmac_file(key_file))
        _transformer(cache)
        blnt = await _auth_app(cache)
        provider = await blnt.injector.require(BolinetteAuthProvider)

        assert provider.validate(provider.create_tokens(UserInfo("bob")).access_token).name == "bob"
        await blnt.dispose()

    async def test_hmac_without_any_key(self, cache: Cache, env_folder: Path) -> None:
        blnt_auth_env(env_folder, 'kid = "main"\ntype = "HS256"')
        _transformer(cache)

        assert "HMAC signing key 'main'" in str(await _start_failing(cache))

    async def test_tokens_carry_the_key_id(self, cache: Cache, env_folder: Path) -> None:

        blnt_auth_env(env_folder, _hmac())
        _transformer(cache)
        blnt = await _auth_app(cache)
        provider = await blnt.injector.require(BolinetteAuthProvider)

        token = provider.create_tokens(UserInfo("bob")).access_token

        assert _header(token) == {"typ": "JWT", "alg": "HS256", "kid": "main"}
        assert provider.key_ids == ("main",)
        await blnt.dispose()

    async def test_rsa_pem_files(self, cache: Cache, env_folder: Path, tmp_cwd: Path) -> None:
        private, public = _rsa_keys(tmp_cwd)
        blnt_auth_env(env_folder, _rsa(private_key_file=private, public_key_file=public))
        _transformer(cache)
        blnt = await _auth_app(cache)
        provider = await blnt.injector.require(BolinetteAuthProvider)

        tokens = provider.create_tokens(UserInfo("bob"))

        assert provider.validate(tokens.access_token).name == "bob"
        await blnt.dispose()

    async def test_rsa_inline_pem(self, cache: Cache, env_folder: Path, tmp_cwd: Path) -> None:
        private, public = _rsa_keys(tmp_cwd)
        private_pem = private.read_text().replace("\n", "\\n")
        public_pem = public.read_text().replace("\n", "\\n")
        blnt_auth_env(env_folder, _rsa(private_key=private_pem, public_key=public_pem))
        _transformer(cache)
        blnt = await _auth_app(cache)
        provider = await blnt.injector.require(BolinetteAuthProvider)

        assert provider.validate(provider.create_tokens(UserInfo("bob")).access_token).name == "bob"
        await blnt.dispose()

    async def test_rsa_with_a_passphrase(self, cache: Cache, env_folder: Path, tmp_cwd: Path) -> None:
        private, public = _rsa_keys(tmp_cwd, b"secret")
        blnt_auth_env(env_folder, _rsa(passphrase="secret", private_key_file=private, public_key_file=public))
        _transformer(cache)
        blnt = await _auth_app(cache)
        provider = await blnt.injector.require(BolinetteAuthProvider)

        assert provider.validate(provider.create_tokens(UserInfo("bob")).access_token).name == "bob"
        await blnt.dispose()

    async def test_rsa_jwk_files(self, cache: Cache, env_folder: Path, tmp_cwd: Path) -> None:
        private, public = _rsa_jwks(tmp_cwd)
        blnt_auth_env(env_folder, _rsa(private_jwk_file=private, public_jwk_file=public))
        _transformer(cache)
        blnt = await _auth_app(cache)
        provider = await blnt.injector.require(BolinetteAuthProvider)

        assert provider.validate(provider.create_tokens(UserInfo("bob")).access_token).name == "bob"
        await blnt.dispose()

    async def test_rsa_public_key_derived_from_the_private_key(
        self, cache: Cache, env_folder: Path, tmp_cwd: Path
    ) -> None:
        private, _ = _rsa_keys(tmp_cwd)
        blnt_auth_env(env_folder, _rsa(private_key_file=private))
        _transformer(cache)
        blnt = await _auth_app(cache)
        provider = await blnt.injector.require(BolinetteAuthProvider)

        assert provider.validate(provider.create_tokens(UserInfo("bob")).access_token).name == "bob"
        assert not provider.verifying_keys["main"].key.is_private
        await blnt.dispose()

    async def test_a_public_jwk_as_a_private_key_is_rejected(
        self, cache: Cache, env_folder: Path, tmp_cwd: Path
    ) -> None:
        _, public = _rsa_jwks(tmp_cwd)
        blnt_auth_env(env_folder, _rsa(private_jwk_file=public, public_jwk_file=public))
        _transformer(cache)

        assert "private key of 'main' is not a private RSA key" in str(await _start_failing(cache))

    async def test_a_private_jwk_as_a_public_key_is_rejected(
        self, cache: Cache, env_folder: Path, tmp_cwd: Path
    ) -> None:
        private, _ = _rsa_jwks(tmp_cwd)
        blnt_auth_env(env_folder, _rsa(private_jwk_file=private, public_jwk_file=private))
        _transformer(cache)

        assert "public key of 'main' is not a public RSA key" in str(await _start_failing(cache))

    async def test_rsa_keys_that_do_not_form_a_pair(self, cache: Cache, env_folder: Path, tmp_cwd: Path) -> None:
        private, _ = _rsa_keys(tmp_cwd)
        (tmp_cwd / "other").mkdir()
        _, public = _rsa_keys(tmp_cwd / "other")
        blnt_auth_env(env_folder, _rsa(private_key_file=private, public_key_file=public))
        _transformer(cache)

        assert "do not form a pair" in str(await _start_failing(cache))

    async def test_the_active_rsa_key_needs_a_private_key(self, cache: Cache, env_folder: Path, tmp_cwd: Path) -> None:
        _, public = _rsa_keys(tmp_cwd)
        blnt_auth_env(env_folder, _rsa(public_key_file=public))
        _transformer(cache)

        assert "'private_key', 'private_key_file' or 'private_jwk_file'" in str(await _start_failing(cache))

    async def test_an_rsa_key_without_any_key(self, cache: Cache, env_folder: Path, tmp_cwd: Path) -> None:
        private, _ = _rsa_keys(tmp_cwd)
        blnt_auth_env(env_folder, _rsa(private_key_file=private), _rsa("old"))
        _transformer(cache)

        assert "'public_key', 'public_key_file' or 'public_jwk_file'" in str(await _start_failing(cache))


class TestKeyConfiguration:
    async def test_no_key(self, cache: Cache, env_folder: Path) -> None:
        write_env(
            env_folder,
            '[blntauth]\nissuer = "bolinette"\naudience = ["tests"]\n\n'
            '[blntauth.signing]\nactive = "main"\nkeys = []\n',
        )
        _transformer(cache)

        assert "the signing configuration declares no key" in str(await _start_failing(cache))

    async def test_duplicate_key_ids(self, cache: Cache, env_folder: Path) -> None:
        blnt_auth_env(env_folder, _hmac(), _hmac())
        _transformer(cache)

        assert "duplicate signing key ids: main" in str(await _start_failing(cache))

    async def test_an_undeclared_active_key(self, cache: Cache, env_folder: Path) -> None:
        blnt_auth_env(env_folder, _hmac(), active="missing")
        _transformer(cache)

        assert "the active signing key 'missing' is not declared" in str(await _start_failing(cache))

    async def test_a_key_without_a_key_id(self, cache: Cache, env_folder: Path) -> None:
        blnt_auth_env(env_folder, f'type = "HS256"\nkey = "{HMAC_KEY}"')
        _transformer(cache)

        assert "invalid 'blntauth'" in str(await _start_failing(cache))


class TestKeyRotation:
    async def _provider(self, cache: Cache, env_folder: Path, *keys: str, active: str) -> BolinetteAuthProvider:
        blnt_auth_env(env_folder, *keys, active=active)
        blnt = await _auth_app(cache)
        return await blnt.injector.require(BolinetteAuthProvider)

    async def test_the_active_key_signs(self, cache: Cache, env_folder: Path) -> None:

        _transformer(cache)
        provider = await self._provider(cache, env_folder, _hmac("old"), _hmac("new", OTHER_HMAC_KEY), active="new")

        token = provider.create_tokens(UserInfo("bob")).access_token

        assert _header(token)["kid"] == "new"
        assert provider.key_ids == ("old", "new")

    async def test_a_token_from_a_retired_active_key_still_validates(self, cache: Cache, env_folder: Path) -> None:
        _transformer(cache)
        before = await self._provider(cache, env_folder, _hmac("old"), active="old")
        token = before.create_tokens(UserInfo("bob")).access_token

        after = await self._provider(cache, env_folder, _hmac("old"), _hmac("new", OTHER_HMAC_KEY), active="new")

        assert after.validate(token).name == "bob"

    async def test_a_token_from_a_removed_key_is_forbidden(self, cache: Cache, env_folder: Path) -> None:
        _transformer(cache)
        before = await self._provider(cache, env_folder, _hmac("old"), active="old")
        token = before.create_tokens(UserInfo("bob")).access_token

        after = await self._provider(cache, env_folder, _hmac("new", OTHER_HMAC_KEY), active="new")

        with pytest.raises(ForbiddenError) as raised:
            after.validate(token)

        assert raised.value.message == "Invalid auth token: unknown key id"

    async def test_a_verification_only_rsa_key(self, cache: Cache, env_folder: Path, tmp_cwd: Path) -> None:
        _transformer(cache)
        private, public = _rsa_keys(tmp_cwd)
        before = await self._provider(cache, env_folder, _rsa("old", private_key_file=private), active="old")
        token = before.create_tokens(UserInfo("bob")).access_token

        after = await self._provider(cache, env_folder, _hmac("new"), _rsa("old", public_key_file=public), active="new")

        assert after.validate(token).name == "bob"
        assert after.signing_key.kid == "new"

    async def test_a_key_id_cannot_switch_algorithm(self, cache: Cache, env_folder: Path, tmp_cwd: Path) -> None:
        import hashlib
        import hmac

        _transformer(cache)
        _, public = _rsa_keys(tmp_cwd)
        provider = await self._provider(
            cache, env_folder, _hmac("new"), _rsa("old", public_key_file=public), active="new"
        )
        header = base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "kid": "old"}).encode()).decode().rstrip("=")
        claims = (
            base64.urlsafe_b64encode(json.dumps({"iss": "bolinette", "aud": ["tests"], "exp": 4102444800}).encode())
            .decode()
            .rstrip("=")
        )
        mac = hmac.new(public.read_bytes(), f"{header}.{claims}".encode(), hashlib.sha256).digest()
        signature = base64.urlsafe_b64encode(mac).decode().rstrip("=")

        with pytest.raises(ForbiddenError) as raised:
            provider.validate(f"{header}.{claims}.{signature}")

        assert raised.value.error_code == "auth.token.invalid"


class TestJwks:
    async def test_the_rsa_public_keys_are_published(self, cache: Cache, env_folder: Path, tmp_cwd: Path) -> None:
        private, public = _rsa_keys(tmp_cwd)
        blnt_auth_env(
            env_folder,
            _rsa("new", private_key_file=private),
            _rsa("old", public_key_file=public),
            _hmac("shared"),
            active="new",
        )
        _transformer(cache)
        blnt = await _auth_app(cache)
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        result = await client.request("GET", "/.well-known/jwks.json")

        keys = result.json()["keys"]
        assert [(key["kid"], key["alg"], key["use"], key["kty"]) for key in keys] == [
            ("new", "RS256", "sig", "RSA"),
            ("old", "RS256", "sig", "RSA"),
        ]
        assert all("d" not in key for key in keys)
        await blnt.dispose()

    async def test_an_hmac_only_provider_publishes_no_key(self, cache: Cache, env_folder: Path) -> None:
        blnt_auth_env(env_folder, _hmac())
        _transformer(cache)
        blnt = await _auth_app(cache)
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        result = await client.request("GET", "/.well-known/jwks.json")

        assert result.json() == {"keys": []}
        await blnt.dispose()

    async def test_a_published_key_verifies_a_token(self, cache: Cache, env_folder: Path, tmp_cwd: Path) -> None:
        from joserfc import jwt as jose_jwt
        from joserfc.jwk import KeySet

        private, _ = _rsa_keys(tmp_cwd)
        blnt_auth_env(env_folder, _rsa(private_key_file=private))
        _transformer(cache)
        blnt = await _auth_app(cache)
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())
        provider = await blnt.injector.require(BolinetteAuthProvider)

        key_set = KeySet.import_key_set((await client.request("GET", "/.well-known/jwks.json")).json())
        decoded = jose_jwt.decode(provider.create_tokens(UserInfo("bob")).access_token, key_set, algorithms=["RS256"])

        assert decoded.claims[JwtClaims.Payload] == {"name": "bob"}
        await blnt.dispose()

    async def test_a_custom_path(self, cache: Cache, env_folder: Path) -> None:
        blnt_auth_env(env_folder, _hmac())
        _transformer(cache)
        blnt = await _auth_app(cache, BlntAuthOptions(jwks_path="keys"))
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        assert (await client.request("GET", "/keys")).json() == {"keys": []}
        assert (await client.request("GET", "/.well-known/jwks.json")).status == 404
        await blnt.dispose()

    async def test_the_endpoint_can_be_disabled(self, cache: Cache, env_folder: Path) -> None:
        blnt_auth_env(env_folder, _hmac())
        _transformer(cache)
        blnt = await _auth_app(cache, BlntAuthOptions(jwks_path=None))
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        assert (await client.request("GET", "/.well-known/jwks.json")).status == 404
        await blnt.dispose()


class TestTokenValidation:
    async def _provider(self, cache: Cache, env_folder: Path) -> BolinetteAuthProvider:
        blnt_auth_env(env_folder, _hmac())
        _transformer(cache)
        blnt = await _auth_app(cache)
        return await blnt.injector.require(BolinetteAuthProvider)

    async def test_claims_and_fixed_date(self, cache: Cache, env_folder: Path) -> None:
        from joserfc import jwt as jose_jwt
        from joserfc.jwk import OctKey

        provider = await self._provider(cache, env_folder)
        moment = datetime(2020, 1, 1, tzinfo=UTC)

        tokens = provider.create_tokens(UserInfo("bob"), fresh=False, dt=moment)
        decoded = jose_jwt.decode(tokens.access_token, OctKey.import_key(HMAC_KEY), algorithms=["HS256"]).claims

        assert decoded[JwtClaims.Issuer] == "bolinette"
        assert decoded[JwtClaims.Audience] == ["tests"]
        assert decoded[JwtClaims.Type] == "access"
        assert decoded["fresh"] is False
        assert decoded[JwtClaims.IssuedAt] == int(moment.timestamp())
        assert decoded[JwtClaims.Expires] == int((moment + timedelta(minutes=5)).timestamp())

    async def test_a_garbage_token_is_forbidden(self, cache: Cache, env_folder: Path) -> None:
        provider = await self._provider(cache, env_folder)

        with pytest.raises(ForbiddenError) as raised:
            provider.validate(_token("main", "not.a.token"))

        assert raised.value.error_code == "auth.token.invalid"

    async def test_a_refresh_token_is_forbidden(self, cache: Cache, env_folder: Path) -> None:
        provider = await self._provider(cache, env_folder)
        tokens = provider.create_tokens(UserInfo("bob"))

        with pytest.raises(ForbiddenError) as raised:
            provider.validate(tokens.refresh_token)

        assert "'type'" in raised.value.message

    async def test_an_expired_token_is_forbidden(self, cache: Cache, env_folder: Path) -> None:
        provider = await self._provider(cache, env_folder)
        tokens = provider.create_tokens(UserInfo("bob"), dt=datetime.now(UTC) - timedelta(days=1))

        with pytest.raises(ForbiddenError) as raised:
            provider.validate(tokens.access_token)

        assert "expired_token" in raised.value.message

    async def test_a_tampered_token_is_forbidden(self, cache: Cache, env_folder: Path) -> None:
        provider = await self._provider(cache, env_folder)
        header, payload, signature = provider.create_tokens(UserInfo("bob")).access_token.split(".")
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        claims[JwtClaims.Payload] = {"name": "mallory"}
        forged = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")

        with pytest.raises(ForbiddenError) as raised:
            provider.validate(f"{header}.{forged}.{signature}")

        assert "bad_signature" in raised.value.message

    @pytest.mark.parametrize(
        "claims",
        [
            {"type": "access", "iss": "other", "aud": ["tests"], "exp": 4102444800},
            {"type": "access", "aud": ["tests"], "exp": 4102444800},
            {"type": "access", "iss": "bolinette", "aud": ["other"], "exp": 4102444800},
            {"type": "access", "iss": "bolinette", "aud": ["tests"]},
            {"type": "refresh", "iss": "bolinette", "aud": ["tests"], "exp": 4102444800},
            {"iss": "bolinette", "aud": ["tests"], "exp": 4102444800},
        ],
        ids=["another issuer", "no issuer", "another audience", "no expiry", "refresh type", "no type"],
    )
    async def test_a_token_with_wrong_claims_is_forbidden(
        self, cache: Cache, env_folder: Path, claims: dict[str, Any]
    ) -> None:
        provider = await self._provider(cache, env_folder)

        with pytest.raises(ForbiddenError) as raised:
            provider.validate(_forge(claims))

        assert raised.value.error_code == "auth.token.invalid"

    async def test_an_unsigned_token_is_forbidden(self, cache: Cache, env_folder: Path) -> None:
        provider = await self._provider(cache, env_folder)
        header = base64.urlsafe_b64encode(b'{"alg":"none","kid":"main"}').decode().rstrip("=")
        payload = base64.urlsafe_b64encode(b'{"iss":"bolinette","aud":["tests"],"exp":4102444800}').decode()

        with pytest.raises(ForbiddenError):
            provider.validate(f"{header}.{payload.rstrip('=')}.")


class TestEncryption:
    @pytest.mark.parametrize(
        ("algo", "size"),
        [
            ("A128GCM", 16),
            ("A192GCM", 24),
            ("A256GCM", 32),
            ("A128CBC-HS256", 32),
            ("A192CBC-HS384", 48),
            ("A256CBC-HS512", 64),
        ],
    )
    async def test_round_trip(self, cache: Cache, env_folder: Path, tmp_cwd: Path, algo: str, size: int) -> None:

        key_file = _encryption_key(tmp_cwd, "key", size)
        blnt_auth_env(env_folder, _hmac(), encryption=_encryption(("enc", algo, key_file)))
        _transformer(cache)
        blnt = await _auth_app(cache)
        provider = await blnt.injector.require(BolinetteAuthProvider)

        token = provider.create_tokens(UserInfo("bob")).access_token

        assert _header(token) == {
            "alg": "dir",
            "enc": algo,
            "kid": "enc",
            "cty": "JWT",
        }
        assert provider.key_ids == ("enc",)
        assert provider.validate(token).name == "bob"
        await blnt.dispose()

    async def test_a_wrong_key_size(self, cache: Cache, env_folder: Path, tmp_cwd: Path) -> None:
        key_file = _encryption_key(tmp_cwd, "key", 16)
        blnt_auth_env(env_folder, _hmac(), encryption=_encryption(("enc", "A256GCM", key_file)))
        _transformer(cache)

        assert "needs a 256-bit key" in str(await _start_failing(cache))

    async def test_an_undeclared_active_key(self, cache: Cache, env_folder: Path, tmp_cwd: Path) -> None:
        key_file = _encryption_key(tmp_cwd, "key", 32)
        blnt_auth_env(env_folder, _hmac(), encryption=_encryption(("enc", "A256GCM", key_file), active="other"))
        _transformer(cache)

        assert "the active encryption key 'other' is not declared" in str(await _start_failing(cache))

    async def test_a_signed_token_is_forbidden_when_encryption_is_on(
        self, cache: Cache, env_folder: Path, tmp_cwd: Path
    ) -> None:
        key_file = _encryption_key(tmp_cwd, "key", 32)
        blnt_auth_env(env_folder, _hmac(), encryption=_encryption(("main", "A256GCM", key_file), active="main"))
        _transformer(cache)
        blnt = await _auth_app(cache)
        provider = await blnt.injector.require(BolinetteAuthProvider)
        signed = _forge({"iss": "bolinette", "aud": ["tests"], "exp": 4102444800})

        with pytest.raises(ForbiddenError):
            provider.validate(signed)

        await blnt.dispose()

    async def test_encryption_keys_rotate(self, cache: Cache, env_folder: Path, tmp_cwd: Path) -> None:
        old_file = _encryption_key(tmp_cwd, "old", 32)
        new_file = _encryption_key(tmp_cwd, "new", 16)
        _transformer(cache)
        blnt_auth_env(env_folder, _hmac(), encryption=_encryption(("old", "A256GCM", old_file), active="old"))
        before = await (await _auth_app(cache)).injector.require(BolinetteAuthProvider)
        token = before.create_tokens(UserInfo("bob")).access_token

        blnt_auth_env(
            env_folder,
            _hmac(),
            encryption=_encryption(("old", "A256GCM", old_file), ("new", "A128GCM", new_file), active="new"),
        )
        after = await (await _auth_app(cache)).injector.require(BolinetteAuthProvider)

        assert after.validate(token).name == "bob"
        assert after.key_ids == ("old", "new")

    async def test_an_inner_token_with_an_unknown_key_id(self, cache: Cache, env_folder: Path, tmp_cwd: Path) -> None:
        from joserfc import jwe
        from joserfc.jwk import OctKey

        key_file = _encryption_key(tmp_cwd, "key", 32)
        blnt_auth_env(env_folder, _hmac(), encryption=_encryption(("enc", "A256GCM", key_file)))
        _transformer(cache)
        blnt = await _auth_app(cache)
        provider = await blnt.injector.require(BolinetteAuthProvider)
        inner = _forge({"iss": "bolinette", "aud": ["tests"], "exp": 4102444800}, kid="ghost")
        token = jwe.encrypt_compact(
            {"alg": "dir", "enc": "A256GCM", "kid": "enc"}, inner, OctKey.import_key(key_file.read_bytes())
        )

        with pytest.raises(ForbiddenError) as raised:
            provider.validate(token)

        assert raised.value.message == "Invalid auth token: unknown key id"
        await blnt.dispose()


class TestTransformerLookup:
    async def test_no_transformer(self, cache: Cache, env_folder: Path) -> None:
        blnt_auth_env(env_folder, _hmac())
        blnt = await make_bolinette([WebExtension(blnt_auth=BlntAuthOptions())], cache=cache)

        with pytest.raises(InitError, match="no token transformer"):
            await blnt.startup()

        await blnt.dispose()

    async def test_two_transformers(self, cache: Cache, env_folder: Path) -> None:
        blnt_auth_env(env_folder, _hmac())
        _transformer(cache)
        _transformer(cache)
        blnt = await make_bolinette([WebExtension(blnt_auth=BlntAuthOptions())], cache=cache)

        with pytest.raises(InitError, match="too many token transformer"):
            await blnt.startup()

        await blnt.dispose()


class TestLoginController:
    async def test_custom_paths(self, cache: Cache, env_folder: Path) -> None:
        blnt_auth_env(env_folder, _hmac())
        _transformer(cache)
        blnt = await _auth_app(cache, BlntAuthOptions("sessions", "login"))
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        result = await client.json_request("POST", "/sessions/login", {"name": "bob", "password": "hunter2"})

        assert sorted(result.json()) == ["access_token", "refresh_token"]
        assert (await client.json_request("POST", "/auth", {})).status == 404
        await blnt.dispose()

    async def test_bad_credentials(self, cache: Cache, env_folder: Path) -> None:
        blnt_auth_env(env_folder, _hmac())
        _transformer(cache)
        blnt = await _auth_app(cache)
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        result = await client.json_request("POST", "/auth", {"name": "bob", "password": "wrong"})

        assert result.status == 401
        assert result.json()["errors"][0]["code"] == "auth.bad_credentials"
        await blnt.dispose()

    async def test_a_bad_payload_is_reported(self, cache: Cache, env_folder: Path) -> None:
        blnt_auth_env(env_folder, _hmac())

        @blnt_auth_user_transformer(cache=cache)
        class Transformer:
            def check_user(self, payload: "LoginPayload", /) -> UserInfo:
                return UserInfo(payload.name)

            def user_from_claims(self, claims: dict[str, Any], /) -> UserInfo:
                return UserInfo(claims["name"])

            def user_to_claims(self, user_info: UserInfo, /) -> dict[str, Any]:
                return {"name": user_info.name}

        blnt = await _auth_app(cache)
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        result = await client.json_request("POST", "/auth", {})

        assert result.status == 400
        assert result.json()["errors"][0]["code"] == "payload.parameter.missing"
        await blnt.dispose()


from bolinette.core.mapping import BolinetteModel  # ruff: ignore[module-import-not-at-top-of-file]


class LoginPayload(BolinetteModel):
    name: str


class TestMissingLibrary:
    def test_the_crypto_imports_report_the_extra(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import sys

        from bolinette.web.auth._blntauth import BlntAuthCryptoImports

        monkeypatch.setitem(sys.modules, "joserfc", None)

        with pytest.raises(InitError, match=r"bolinette-web\[auth\]"):
            BlntAuthCryptoImports()
