import json
import os
import re
import secrets
from pathlib import Path
from typing import Annotated, Literal

from bolinette.core.commands import CommandOption
from bolinette.core.exceptions import BolinetteError, InitError
from bolinette.web.auth._blntauth import ENCRYPTION_KEY_SIZES, EncryptionAlgorithm

_MISSING_LIBRARY = "Library joserfc is not available, install bolinette-web[auth]"
_KID_PATTERN = re.compile(r"[A-Za-z0-9._-]+")

type RsaAlgorithm = Literal["RS256", "RS384", "RS512"]


def _check_kid(kid: str) -> str:
    if not _KID_PATTERN.fullmatch(kid) or kid in (".", ".."):
        raise BolinetteError(f"Key id '{kid}' can only hold letters, digits, '.', '_' and '-'")
    return kid


def _prepare_outdir(outdir: str) -> Path:
    output_path = Path(outdir)
    if not output_path.exists():
        output_path.mkdir(parents=True)
    if not output_path.is_dir():
        raise BolinetteError(f"Output path {output_path} is not a directory")
    return output_path


def _write_new(path: Path, content: bytes | str) -> Path:
    if path.exists():
        raise BolinetteError(f"File {path} already exists, choose another key id")
    if isinstance(content, str):
        path.write_text(content)
    else:
        path.write_bytes(content)
    return path


def _generate_rsa_key(
    size: int,
    outdir: str,
    kid: str | None,
    passphrase: bytes | None,
    jwk: bool,
    algo: RsaAlgorithm,
) -> str:
    try:
        from cryptography.hazmat.primitives import serialization as crypto_serial
        from cryptography.hazmat.primitives.asymmetric import rsa as crypto_rsa
        from joserfc.jwk import RSAKey
    except ImportError as err:
        raise InitError(_MISSING_LIBRARY) from err

    if kid is not None:
        _check_kid(kid)
    output_path = _prepare_outdir(outdir)

    private_key = crypto_rsa.generate_private_key(public_exponent=65537, key_size=size)
    jwk_key = RSAKey.import_key(private_key)
    kid = kid or jwk_key.thumbprint()

    private_bytes = private_key.private_bytes(
        crypto_serial.Encoding.PEM,
        crypto_serial.PrivateFormat.PKCS8,
        crypto_serial.BestAvailableEncryption(passphrase) if passphrase else crypto_serial.NoEncryption(),
    )
    public_bytes = private_key.public_key().public_bytes(
        crypto_serial.Encoding.PEM,
        crypto_serial.PublicFormat.SubjectPublicKeyInfo,
    )
    private_file = _write_new(output_path / f"{kid}.pem", private_bytes)
    public_file = _write_new(output_path / f"{kid}.pem.pub", public_bytes)

    if jwk:
        for private, suffix in ((True, "private"), (False, "public")):
            _write_new(
                output_path / f"{kid}.{suffix}.jwk.json",
                json.dumps({"kid": kid, **jwk_key.as_dict(private=private)}, indent=2, separators=(",", ": ")),
            )

    lines = [
        "[[blntauth.signing.keys]]",
        f'kid = "{kid}"',
        f'type = "{algo}"',
        f'private_key_file = "{private_file}"',
        f'public_key_file = "{public_file}"',
    ]
    if passphrase:
        lines.append('passphrase = "<the passphrase given with -p>"')
    return "\n".join(lines)


def _generate_encryption_key(algo: EncryptionAlgorithm, outdir: str, kid: str | None) -> str:
    kid = _check_kid(kid) if kid is not None else secrets.token_hex(8)
    output_path = _prepare_outdir(outdir)
    key_file = _write_new(output_path / f"{kid}.aes", os.urandom(ENCRYPTION_KEY_SIZES[algo]))
    return "\n".join(
        [
            "[[blntauth.encryption.keys]]",
            f'kid = "{kid}"',
            f'type = "{algo}"',
            f'file = "{key_file}"',
        ]
    )


async def new_rsa_key(
    size: Annotated[Literal[2048, 3072, 4096], CommandOption("s")] = 2048,
    outdir: Annotated[str, CommandOption("o")] = "env/keys",
    kid: Annotated[str | None, CommandOption("k")] = None,
    passphrase: Annotated[bytes | None, CommandOption("p")] = None,
    jwk: Annotated[bool, CommandOption()] = False,
    algo: Annotated[RsaAlgorithm, CommandOption("a")] = "RS256",
) -> None:
    print(_generate_rsa_key(size, outdir, kid, passphrase, jwk, algo))


async def new_encryption_key(
    algo: Annotated[EncryptionAlgorithm, CommandOption("a")],
    outdir: Annotated[str, CommandOption("o")] = "env/keys",
    kid: Annotated[str | None, CommandOption("k")] = None,
) -> None:
    print(_generate_encryption_key(algo, outdir, kid))
