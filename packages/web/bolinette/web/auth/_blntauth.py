import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol, overload

import pydantic
from escondite import Cache
from muotti import Mapper
from muotti.errors import ValidationError
from peritype import TWrap, wrap_func, wrap_type
from pydantic import Field
from soupape import AsyncInjector, ServiceCollection

from bolinette.core import startup
from bolinette.core.configuration import ConfigSection, Configuration, resolve_config_section
from bolinette.core.exceptions import InitError
from bolinette.core.mapping import BolinetteModel
from bolinette.web._config import BlntAuthOptions
from bolinette.web._endpoints import Route
from bolinette.web._endpoints._resolution import build_payload_error
from bolinette.web._endpoints._routes import Payload, RouteDispatcher
from bolinette.web.auth._jwt import JwtClaims
from bolinette.web.auth._provider import read_key_id
from bolinette.web.exceptions import ForbiddenError

if TYPE_CHECKING:
    from joserfc.jwk import OctKey, RSAKey

BLNT_AUTH_SECTION_NAME = "blntauth"

type EncryptionAlgorithm = Literal["A128GCM", "A192GCM", "A256GCM", "A128CBC-HS256", "A192CBC-HS384", "A256CBC-HS512"]

ENCRYPTION_KEY_SIZES: dict[str, int] = {
    "A128GCM": 16,
    "A192GCM": 24,
    "A256GCM": 32,
    "A128CBC-HS256": 32,
    "A192CBC-HS384": 48,
    "A256CBC-HS512": 64,
}


class HmacSigningKey(BolinetteModel):
    kid: str
    type: Literal["HS256", "HS384", "HS512"]
    key: str | None = None
    key_file: str | None = None


class RsaSigningKey(BolinetteModel):
    kid: str
    type: Literal["RS256", "RS384", "RS512"]
    passphrase: bytes | None = None
    private_key: bytes | None = None
    private_key_file: str | None = None
    private_jwk_file: str | None = None
    public_key: bytes | None = None
    public_key_file: str | None = None
    public_jwk_file: str | None = None


class SigningConfig(BolinetteModel):
    active: str
    keys: list[Annotated[HmacSigningKey | RsaSigningKey, Field(discriminator="type")]]


class EncryptionKey(BolinetteModel):
    kid: str
    type: EncryptionAlgorithm
    file: str


class EncryptionConfig(BolinetteModel):
    active: str
    keys: list[EncryptionKey]


class BlntAuthSection(BolinetteModel):
    issuer: str
    audience: list[str]
    signing: SigningConfig
    encryption: EncryptionConfig | None = None


class BlntAuthUserTransformer[InfoT, ClaimsT: Mapping[str, Any], PayloadT](Protocol):
    def check_user(self, payload: PayloadT, /) -> InfoT: ...
    def user_from_claims(self, claims: ClaimsT, /) -> InfoT: ...
    def user_to_claims(self, user_info: InfoT, /) -> ClaimsT: ...


class BlntAuthUserTransformerMeta:
    KEY = "__blnt_web_auth_transformer__"


@overload
def blnt_auth_user_transformer[TransT: BlntAuthUserTransformer[Any, Any, Any]](
    cls: type[TransT], /, *, cache: Cache | None = None
) -> type[TransT]: ...
@overload
def blnt_auth_user_transformer[TransT: BlntAuthUserTransformer[Any, Any, Any]](
    *, cache: Cache | None = None
) -> Callable[[type[TransT]], type[TransT]]: ...
def blnt_auth_user_transformer(*args: Any, cache: Cache | None = None) -> Any:
    def decorator(cls: Any) -> Any:
        Cache.with_fallback(cache).add(BlntAuthUserTransformerMeta.KEY, cls)
        return cls

    match args:
        case ():
            return decorator
        case (cls,):
            return decorator(cls)
        case _:
            raise TypeError(args)


@dataclass(frozen=True, slots=True)
class BolinetteJwt:
    access_token: str
    refresh_token: str


@dataclass(frozen=True, slots=True)
class _Key:
    kid: str
    algorithm: str
    key: "OctKey | RSAKey"


class BlntAuthCryptoImports:
    def __init__(self) -> None:
        try:
            from joserfc import errors, jwe, jwt
            from joserfc.jwk import OctKey, RSAKey
        except ImportError as err:
            raise InitError("Library joserfc is not available, install bolinette-web[auth]") from err
        self.jwt = jwt
        self.jwe = jwe
        self.errors = errors
        self.oct_key = OctKey
        self.rsa_key = RSAKey


def resolve_blnt_auth_section(configuration: Configuration) -> ConfigSection[BlntAuthSection]:
    if BLNT_AUTH_SECTION_NAME not in configuration.config:
        raise InitError(
            f"Bolinette auth: the '{BLNT_AUTH_SECTION_NAME}' configuration section is missing, "
            "it is required when the web extension is built with blnt_auth options"
        )
    try:
        return resolve_config_section(configuration, BlntAuthSection)
    except pydantic.ValidationError as err:
        raise InitError(f"Bolinette auth: invalid '{BLNT_AUTH_SECTION_NAME}' configuration section: {err}") from err


class BolinetteAuthProvider:
    def __init__(
        self,
        section: ConfigSection[BlntAuthSection],
        cache: Cache,
        injector: AsyncInjector,
        options: BlntAuthOptions,
    ) -> None:
        del injector
        config = section.value
        self.options = options
        self.crypto = BlntAuthCryptoImports()
        self.transformer: BlntAuthUserTransformer[Any, dict[str, Any], Any] = self._resolve_transformer(cache)
        self.login_payload_type: TWrap[Any] = wrap_func(self.transformer.check_user).get_signature_hint(0)
        self.issuer: str = config.issuer
        self.audience: list[str] = config.audience
        self.signing_key, self.verifying_keys = self._init_signing(config.signing)
        self.encryption_key, self.decrypting_keys = self._init_encryption(config.encryption)
        self.key_ids = tuple(self.verifying_keys if self.encryption_key is None else self.decrypting_keys)
        self.claims_registry = self.crypto.jwt.JWTClaimsRegistry(
            iss={"essential": True, "value": self.issuer},
            aud={"essential": True, "values": self.audience},
            exp={"essential": True},
            type={"essential": True, "value": "access"},
        )

    @staticmethod
    def _resolve_transformer(cache: Cache) -> "BlntAuthUserTransformer[Any, dict[str, Any], Any]":
        classes = list(
            cache.get(
                BlntAuthUserTransformerMeta.KEY,
                raises=False,
                hint=type[BlntAuthUserTransformer[Any, dict[str, Any], Any]],
            )
        )
        if len(classes) < 1:
            raise InitError(
                f"Bolinette auth: no token transformer was registered with @{blnt_auth_user_transformer.__name__}"
            )
        if len(classes) > 1:
            raise InitError("Bolinette auth: too many token transformer were registered")
        return classes[0]()

    @staticmethod
    def _check_key_ids(kind: str, active: str, kids: list[str]) -> None:
        if not kids:
            raise InitError(f"Bolinette auth: the {kind} configuration declares no key.")
        duplicates = sorted({kid for kid in kids if kids.count(kid) > 1})
        if duplicates:
            raise InitError(f"Bolinette auth: duplicate {kind} key ids: {', '.join(duplicates)}.")
        if active not in kids:
            raise InitError(f"Bolinette auth: the active {kind} key '{active}' is not declared.")

    def _init_signing(self, config: SigningConfig) -> tuple[_Key, dict[str, _Key]]:
        self._check_key_ids("signing", config.active, [key.kid for key in config.keys])
        verifying: dict[str, _Key] = {}
        signing: _Key | None = None
        for key_config in config.keys:
            active = key_config.kid == config.active
            match key_config:
                case HmacSigningKey():
                    signer = verifier = self._load_hmac_key(key_config)
                case RsaSigningKey():
                    signer, verifier = self._load_rsa_pair(key_config, active)
            verifying[key_config.kid] = _Key(key_config.kid, key_config.type, verifier)
            if active:
                signing = _Key(key_config.kid, key_config.type, signer)
        assert signing is not None
        return signing, verifying

    def _load_hmac_key(self, config: HmacSigningKey) -> "OctKey":
        key = config.key
        if key is None:
            if config.key_file is None:
                raise InitError(f"Bolinette auth: HMAC signing key '{config.kid}' must specify a 'key' or 'key_file'.")
            key = Path(config.key_file).read_text()
        return self.crypto.oct_key.import_key(key)

    def _load_rsa_pair(self, config: RsaSigningKey, active: bool) -> "tuple[RSAKey, RSAKey]":
        private_key = self._load_rsa_key(config, "private", required=active)
        public_key = self._load_rsa_key(config, "public", required=private_key is None)
        if private_key is None:
            assert public_key is not None
            return public_key, public_key
        if public_key is None:
            return private_key, self.crypto.rsa_key.import_key(private_key.as_dict(private=False))
        if private_key.thumbprint() != public_key.thumbprint():
            raise InitError(f"Bolinette auth: the private and public keys of '{config.kid}' do not form a pair.")
        return private_key, public_key

    def _load_rsa_key(
        self, config: RsaSigningKey, side: Literal["private", "public"], *, required: bool
    ) -> "RSAKey | None":
        pem: bytes | None = getattr(config, f"{side}_key")
        pem_file: str | None = getattr(config, f"{side}_key_file")
        jwk_file: str | None = getattr(config, f"{side}_jwk_file")
        if pem:
            key = self.crypto.rsa_key.import_key(pem, password=config.passphrase)
        elif pem_file:
            key = self.crypto.rsa_key.import_key(Path(pem_file).read_bytes(), password=config.passphrase)
        elif jwk_file:
            key = self.crypto.rsa_key.import_key(json.loads(Path(jwk_file).read_text()))
        elif required:
            raise InitError(
                f"Bolinette auth: RSA signing key '{config.kid}' must specify a "
                f"'{side}_key', '{side}_key_file' or '{side}_jwk_file'."
            )
        else:
            return None
        if key.is_private != (side == "private"):
            raise InitError(f"Bolinette auth: the {side} key of '{config.kid}' is not a {side} RSA key.")
        return key

    def _init_encryption(self, config: EncryptionConfig | None) -> tuple[_Key | None, dict[str, _Key]]:
        if config is None:
            return None, {}
        self._check_key_ids("encryption", config.active, [key.kid for key in config.keys])
        keys: dict[str, _Key] = {}
        for key_config in config.keys:
            raw = Path(key_config.file).read_bytes()
            size = ENCRYPTION_KEY_SIZES[key_config.type]
            if len(raw) != size:
                raise InitError(
                    f"Bolinette auth: encryption key '{key_config.kid}' is {key_config.type}, "
                    f"which needs a {size * 8}-bit key, but {key_config.file} holds {len(raw) * 8} bits."
                )
            keys[key_config.kid] = _Key(key_config.kid, key_config.type, self.crypto.oct_key.import_key(raw))
        return keys[config.active], keys

    def jwks(self) -> dict[str, list[dict[str, Any]]]:
        return {
            "keys": [
                {**key.key.as_dict(private=False), "kid": key.kid, "alg": key.algorithm, "use": "sig"}
                for key in self.verifying_keys.values()
                if isinstance(key.key, self.crypto.rsa_key)
            ]
        }

    def _create_token(
        self,
        type: str,
        issued_at: datetime,
        expires: datetime,
        additional_fields: dict[str, Any],
        payload: dict[str, Any],
    ) -> str:
        token = self.crypto.jwt.encode(
            {"alg": self.signing_key.algorithm, "kid": self.signing_key.kid},
            {
                JwtClaims.Type: type,
                JwtClaims.IssuedAt: int(issued_at.timestamp()),
                JwtClaims.Expires: int(expires.timestamp()),
                JwtClaims.Issuer: self.issuer,
                JwtClaims.Audience: self.audience,
                **additional_fields,
                JwtClaims.Payload: payload,
            },
            self.signing_key.key,
            algorithms=[self.signing_key.algorithm],
        )
        if self.encryption_key is None:
            return token
        return self.crypto.jwe.encrypt_compact(
            {"alg": "dir", "enc": self.encryption_key.algorithm, "kid": self.encryption_key.kid, "cty": "JWT"},
            token,
            self.encryption_key.key,
            algorithms=["dir", self.encryption_key.algorithm],
        )

    def create_tokens(self, user_info: Any, fresh: bool = True, dt: datetime | None = None) -> BolinetteJwt:
        if dt is None:
            dt = datetime.now(UTC)
        payload = self.transformer.user_to_claims(user_info)
        return BolinetteJwt(
            self._create_token("access", dt, dt + timedelta(minutes=5), {"fresh": fresh}, payload),
            self._create_token("refresh", dt, dt + timedelta(days=30), {}, payload),
        )

    def validate(self, token: str) -> Any:
        try:
            if self.encryption_key is not None:
                key = self._find_key(self.decrypting_keys, token)
                decrypted = self.crypto.jwe.decrypt_compact(token, key.key, algorithms=["dir", key.algorithm])
                token = (decrypted.plaintext or b"").decode()
            key = self._find_key(self.verifying_keys, token)
            decoded = self.crypto.jwt.decode(token, key.key, algorithms=[key.algorithm])
            self.claims_registry.validate(decoded.claims)
        except (self.crypto.errors.JoseError, ValueError) as err:
            raise ForbiddenError(f"Invalid auth token: {err}", "auth.token.invalid") from err
        return self.transformer.user_from_claims(decoded.claims.get(JwtClaims.Payload, {}))

    @staticmethod
    def _find_key(keys: dict[str, _Key], token: str) -> _Key:
        kid = read_key_id(token)
        key = None if kid is None else keys.get(kid)
        if key is None:
            raise ForbiddenError("Invalid auth token: unknown key id", "auth.token.invalid")
        return key


class _BlntAuthLoginController:
    async def login_route(
        self,
        payload: Annotated[dict[str, Any], Payload()],
        provider: BolinetteAuthProvider,
        mapper: Mapper,
        route: Route,
    ) -> dict[str, str]:
        required = provider.login_payload_type
        try:
            login_payload = mapper.map(dict[str, Any], required.nodes[0].origin, payload, validate=True)
        except ValidationError as err:
            raise build_payload_error(err, required, route) from err
        user_info = provider.transformer.check_user(login_payload)
        tokens = provider.create_tokens(user_info, fresh=True, dt=datetime.now(UTC))
        return {"access_token": tokens.access_token, "refresh_token": tokens.refresh_token}


async def _check_blnt_auth_provider(provider: BolinetteAuthProvider) -> None:
    del provider


class _BlntAuthJwksController:
    async def jwks_route(self, provider: BolinetteAuthProvider) -> dict[str, list[dict[str, Any]]]:
        return provider.jwks()


async def _register_auth_routes(dispatcher: RouteDispatcher, options: BlntAuthOptions) -> None:
    dispatcher.add_route(
        wrap_type(_BlntAuthLoginController),
        options.controller_path,
        wrap_func(_BlntAuthLoginController.login_route),
        "POST",
        options.route_path,
    )
    if options.jwks_path is not None:
        dispatcher.add_route(
            wrap_type(_BlntAuthJwksController),
            options.jwks_path,
            wrap_func(_BlntAuthJwksController.jwks_route),
            "GET",
            "",
        )


def register_blnt_auth(services: ServiceCollection, cache: Cache) -> None:
    services.add_singleton(resolve_blnt_auth_section)
    startup(cache=cache)(_check_blnt_auth_provider)
    for transformer_cls in cache.get(BlntAuthUserTransformerMeta.KEY, hint=type[Any], raises=False):
        services.add_singleton(transformer_cls)

    services.add_scoped(_BlntAuthLoginController)
    services.add_scoped(_BlntAuthJwksController)
    startup(cache=cache)(_register_auth_routes)
