import json
import sys
from pathlib import Path

import pytest

from bolinette.core import Bolinette
from bolinette.core.commands.exceptions import CommandHelpError, CommandUsageError
from bolinette.core.exceptions import BolinetteError, InitError
from bolinette.web._commands._auth import new_rsa_key
from bolinette.web.auth._blntauth import ENCRYPTION_KEY_SIZES
from tests.web.conftest import AppFactory


async def _run(blnt: Bolinette, *args: str) -> int | None:
    return await blnt.run_command(list(args))


def _only_file(folder: Path, suffix: str) -> Path:
    (path,) = folder.glob(f"*{suffix}")
    return path


class TestNewRsaKey:
    async def test_files_are_named_after_the_thumbprint(
        self, make_app: AppFactory, tmp_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from joserfc.jwk import RSAKey

        blnt = await make_app()

        assert await _run(blnt, "auth", "new", "rsa", "-s", "2048") is None

        public = _only_file(tmp_cwd / "env" / "keys", ".pem.pub")
        kid = public.name.removesuffix(".pem.pub")
        assert kid == RSAKey.import_key(public.read_bytes()).thumbprint()
        assert (tmp_cwd / "env" / "keys" / f"{kid}.pem").exists()
        assert capsys.readouterr().out == (
            "[[blntauth.signing.keys]]\n"
            f'kid = "{kid}"\n'
            'type = "RS256"\n'
            f'private_key_file = "env/keys/{kid}.pem"\n'
            f'public_key_file = "env/keys/{kid}.pem.pub"\n'
        )

    async def test_custom_directory_kid_and_algorithm(
        self, make_app: AppFactory, tmp_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        blnt = await make_app()

        await _run(blnt, "auth", "new", "rsa", "-s", "2048", "-o", "keys", "-k", "2026-12", "-a", "RS512")

        assert sorted(p.name for p in (tmp_cwd / "keys").iterdir()) == ["2026-12.pem", "2026-12.pem.pub"]
        out = capsys.readouterr().out
        assert 'kid = "2026-12"\ntype = "RS512"\n' in out
        assert 'private_key_file = "keys/2026-12.pem"' in out

    async def test_jwk_files(self, make_app: AppFactory, tmp_cwd: Path) -> None:
        blnt = await make_app()

        await _run(blnt, "auth", "new", "rsa", "-s", "2048", "-o", "keys", "-k", "mine", "--jwk")

        private = json.loads((tmp_cwd / "keys" / "mine.private.jwk.json").read_text())
        public = json.loads((tmp_cwd / "keys" / "mine.public.jwk.json").read_text())
        assert private["kty"] == "RSA"
        assert "d" in private
        assert "d" not in public
        assert private["kid"] == public["kid"] == "mine"

    async def test_passphrase_encrypts_the_private_key(
        self, make_app: AppFactory, tmp_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        blnt = await make_app()

        await _run(blnt, "auth", "new", "rsa", "-s", "2048", "-o", "keys", "-k", "mine", "-p", "secret")

        assert b"ENCRYPTED PRIVATE KEY" in (tmp_cwd / "keys" / "mine.pem").read_bytes()
        out = capsys.readouterr().out
        assert 'passphrase = "<the passphrase given with -p>"' in out
        assert "secret" not in out

    async def test_an_existing_key_is_not_overwritten(self, make_app: AppFactory, tmp_cwd: Path) -> None:
        (tmp_cwd / "keys").mkdir()
        (tmp_cwd / "keys" / "mine.pem").write_text("keep me")
        blnt = await make_app()

        with pytest.raises(BolinetteError, match="already exists"):
            await _run(blnt, "auth", "new", "rsa", "-s", "2048", "-o", "keys", "-k", "mine")

        assert (tmp_cwd / "keys" / "mine.pem").read_text() == "keep me"

    @pytest.mark.parametrize("kid", ["../escape", "a/b", "..", "with space"])
    async def test_an_unsafe_kid_is_rejected(self, make_app: AppFactory, tmp_cwd: Path, kid: str) -> None:
        blnt = await make_app()

        with pytest.raises(BolinetteError, match="can only hold"):
            await _run(blnt, "auth", "new", "rsa", "-s", "2048", "-o", "keys", "-k", kid)

        assert not (tmp_cwd / "keys").exists()

    async def test_an_existing_file_as_outdir_is_rejected(self, make_app: AppFactory, tmp_cwd: Path) -> None:
        (tmp_cwd / "keys").write_text("not a directory")
        blnt = await make_app()

        with pytest.raises(BolinetteError, match="is not a directory"):
            await _run(blnt, "auth", "new", "rsa", "-s", "2048", "-o", "keys")

    async def test_an_invalid_size_is_a_usage_error(self, make_app: AppFactory) -> None:
        blnt = await make_app()

        with pytest.raises(CommandUsageError):
            await _run(blnt, "auth", "new", "rsa", "-s", "123")


class TestNewEncryptionKey:
    @pytest.mark.parametrize("algo", list(ENCRYPTION_KEY_SIZES))
    async def test_every_algorithm_gets_its_key_size(self, make_app: AppFactory, tmp_cwd: Path, algo: str) -> None:
        blnt = await make_app()

        await _run(blnt, "auth", "new", "encrypt", "-a", algo, "-o", "keys", "-k", "enc")

        assert (tmp_cwd / "keys" / "enc.aes").stat().st_size == ENCRYPTION_KEY_SIZES[algo]

    async def test_the_default_kid_is_random(
        self, make_app: AppFactory, tmp_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        blnt = await make_app()

        await _run(blnt, "auth", "new", "encrypt", "-a", "A256GCM", "-o", "keys")
        await _run(blnt, "auth", "new", "encrypt", "-a", "A256GCM", "-o", "keys")

        files = sorted(p.name for p in (tmp_cwd / "keys").iterdir())
        assert len(files) == 2
        kid = files[0].removesuffix(".aes")
        assert len(kid) == 16
        assert (
            f'[[blntauth.encryption.keys]]\nkid = "{kid}"\ntype = "A256GCM"\nfile = "keys/{kid}.aes"\n'
        ) in capsys.readouterr().out

    async def test_an_unsafe_kid_is_rejected(self, make_app: AppFactory, tmp_cwd: Path) -> None:
        blnt = await make_app()

        with pytest.raises(BolinetteError, match="can only hold"):
            await _run(blnt, "auth", "new", "encrypt", "-a", "A256GCM", "-o", "keys", "-k", "../x")

        assert not (tmp_cwd / "keys").exists()

    async def test_a_size_option_is_a_usage_error(self, make_app: AppFactory) -> None:
        blnt = await make_app()

        with pytest.raises(CommandUsageError):
            await _run(blnt, "auth", "new", "encrypt", "-a", "A256GCM", "-s", "128", "-o", "keys")

    async def test_an_unknown_algorithm_is_a_usage_error(self, make_app: AppFactory) -> None:
        blnt = await make_app()

        with pytest.raises(CommandUsageError):
            await _run(blnt, "auth", "new", "encrypt", "-a", "Nope")

    async def test_a_missing_algorithm_is_a_usage_error(self, make_app: AppFactory) -> None:
        blnt = await make_app()

        with pytest.raises(CommandUsageError):
            await _run(blnt, "auth", "new", "encrypt")

    async def test_help(self, make_app: AppFactory) -> None:
        blnt = await make_app()

        with pytest.raises(CommandHelpError) as raised:
            await _run(blnt, "auth", "new", "encrypt", "--help")

        assert raised.value.code == 0
        assert "--algo" in raised.value.message


class TestMissingLibrary:
    async def test_rsa_without_joserfc(self, monkeypatch: pytest.MonkeyPatch, tmp_cwd: Path) -> None:
        monkeypatch.setitem(sys.modules, "joserfc.jwk", None)

        with pytest.raises(InitError, match=r"bolinette-web\[auth\]"):
            await new_rsa_key(size=2048)

        assert not (tmp_cwd / "env" / "keys").exists()
