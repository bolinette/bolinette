"""The `command` decorator, argument parsing and command execution through the application."""

import inspect
from typing import Annotated, Any, override

import pytest
from escondite import Cache
from peritype import FWrap, TWrap, wrap_func, wrap_type
from saihai import CommandMeta
from saihai import meta as saihai_meta
from saihai.errors import CommandDefinitionError, CommandHelpError, CommandUsageError
from soupape import ServiceCollection
from soupape.extension import InjectionScope, ResolutionContext, ResolutionFunction, ServiceResolver

from bolinette.core import startup
from bolinette.core.commands import CommandArg, CommandOption, command
from bolinette.core.commands._bundled._debug import build_type_tree, format_type_tree
from tests.core.conftest import AppFactory


def _commands(cache: Cache) -> list[FWrap[..., Any]]:
    return list(cache.get(CommandMeta.KEY, raises=False))


class TestCommandDecorator:
    def test_decorator_form(self, cache: Cache) -> None:
        """`command(name, summary)` used as a decorator registers the function and its metadata."""

        @command("hello", "Says hello", cache=cache)
        async def hello() -> None:
            pass

        assert [f.func for f in _commands(cache)] == [hello]
        assert saihai_meta.get(hello, CommandMeta.KEY) == CommandMeta("hello", "Says hello", {"run_startup": True})

    def test_direct_form(self, cache: Cache) -> None:
        """`command(func, name, summary)` registers an existing function and returns it."""

        async def hello() -> None:
            pass

        assert command(hello, "hello", "Says hello", cache=cache, run_startup=False) is hello
        assert saihai_meta.get(hello, CommandMeta.KEY) == CommandMeta("hello", "Says hello", {"run_startup": False})

    def test_invalid_arguments_raise(self, cache: Cache) -> None:
        """Any other argument shape is a programming error."""
        with pytest.raises(TypeError):
            command("hello", cache=cache)  # pyright: ignore[reportCallIssue]


class TestCommandParams:
    def test_arg_defaults(self) -> None:
        """`CommandArg()` describes a positional argument without default or summary."""
        arg = CommandArg()

        assert arg.default is None
        assert arg.summary is None

    def test_option_with_shorthand(self) -> None:
        """`CommandOption("x")` describes an option with a one-letter shorthand."""
        opt = CommandOption("x", summary="An option", default=1)

        assert opt.shorthand == "x"
        assert opt.summary == "An option"
        assert opt.default == 1

    def test_option_without_shorthand(self) -> None:
        """An option needs no shorthand."""
        assert CommandOption().shorthand is None


class TestRunCommand:
    async def test_runs_command_and_returns_code(self, make_app: AppFactory, cache: Cache) -> None:
        """`run_command` runs the matching command and returns its exit code."""
        calls: list[str] = []

        @command("hello", "Says hello", cache=cache)
        async def hello() -> int:
            calls.append("hello")
            return 3

        blnt = await make_app()

        assert await blnt.run_command(["hello"]) == 3
        assert calls == ["hello"]

    async def test_command_without_return_yields_none(self, make_app: AppFactory, cache: Cache) -> None:
        """A command that returns nothing yields `None` as its exit code."""

        @command("hello", "Says hello", cache=cache)
        async def hello() -> None:
            pass

        blnt = await make_app()

        assert await blnt.run_command(["hello"]) is None

    async def test_nested_command_path(self, make_app: AppFactory, cache: Cache) -> None:
        """Command names with spaces build a tree of sub-commands."""
        calls: list[str] = []

        @command("db migrate", "Runs migrations", cache=cache)
        async def migrate() -> None:
            calls.append("migrate")

        @command("db seed", "Seeds the database", cache=cache)
        async def seed() -> None:
            calls.append("seed")

        blnt = await make_app()
        await blnt.run_command(["db", "seed"])
        await blnt.run_command(["db", "migrate"])

        assert calls == ["seed", "migrate"]

    async def test_services_are_injected(self, make_app: AppFactory, cache: Cache) -> None:
        """Command parameters without `CommandArg` or `CommandOption` annotation are resolved by the injector."""
        seen: list[Cache] = []

        @command("hello", "Says hello", cache=cache)
        async def hello(cache: Cache) -> None:
            seen.append(cache)

        blnt = await make_app()
        await blnt.run_command(["hello"])

        assert len(seen) == 1

    async def test_run_startup_by_default(self, make_app: AppFactory, cache: Cache) -> None:
        """Commands trigger the application startup before running unless told otherwise."""
        calls: list[str] = []

        @startup(cache=cache)
        async def init() -> None:
            calls.append("startup")

        @command("hello", "Says hello", cache=cache)
        async def hello() -> None:
            calls.append("hello")

        blnt = await make_app()
        await blnt.run_command(["hello"])

        assert calls == ["startup", "hello"]
        assert blnt.started

    async def test_skip_startup(self, make_app: AppFactory, cache: Cache) -> None:
        """A command with `run_startup=False` does not start the application."""
        calls: list[str] = []

        @startup(cache=cache)
        async def init() -> None:
            calls.append("startup")

        @command("hello", "Says hello", cache=cache, run_startup=False)
        async def hello() -> None:
            calls.append("hello")

        blnt = await make_app()
        await blnt.run_command(["hello"])

        assert calls == ["hello"]
        assert not blnt.started

    async def test_no_command_raises_help(
        self, make_app: AppFactory, cache: Cache, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Running without a command raises the root help with exit code 1, printing nothing itself."""
        blnt = await make_app()

        with pytest.raises(CommandHelpError) as info:
            await blnt.run_command([])

        assert info.value.code == 1
        assert "Bolinette Framework" in info.value.message
        assert capsys.readouterr() == ("", "")

    async def test_incomplete_path_raises_group_help(self, make_app: AppFactory, cache: Cache) -> None:
        """Stopping at a command group raises that group's help with exit code 1."""

        @command("db migrate", "Runs migrations", cache=cache)
        async def migrate() -> None:
            pass

        blnt = await make_app()

        with pytest.raises(CommandHelpError) as info:
            await blnt.run_command(["db"])

        assert info.value.code == 1
        assert "migrate" in info.value.message

    async def test_unknown_command_raises_usage_error(self, make_app: AppFactory) -> None:
        """An unknown command is a usage error carrying the usage text and exit code 2."""
        blnt = await make_app()

        with pytest.raises(CommandUsageError) as info:
            await blnt.run_command(["nope"])

        assert info.value.code == 2
        assert info.value.message.startswith("usage:")
        assert "invalid choice: 'nope'" in info.value.message

    async def test_conflicting_paths_raise(self, make_app: AppFactory, cache: Cache) -> None:
        """Two commands registered under the same path fail at application build."""

        @command("hello", "First", cache=cache)
        async def first() -> None:
            pass

        @command("hello", "Second", cache=cache)
        async def second() -> None:
            pass

        with pytest.raises(CommandDefinitionError, match="Conflict"):
            await make_app()

    async def test_bundled_debug_command(self, make_app: AppFactory, capsys: pytest.CaptureFixture[str]) -> None:
        """The bundled `debug injection` command lists the registered types."""
        blnt = await make_app()

        assert await blnt.run_command(["debug", "injection", "-f", "Bolinette"]) is None
        out = capsys.readouterr().out
        assert "All registered types" in out
        assert "Bolinette: singleton" in out


class TestCommandArguments:
    async def test_positional_string(self, make_app: AppFactory, cache: Cache) -> None:
        """A positional `str` argument is taken from the command line."""
        received: list[str] = []

        @command("greet", "Greets", cache=cache)
        async def greet(name: Annotated[str, CommandArg()]) -> None:
            received.append(name)

        blnt = await make_app()
        await blnt.run_command(["greet", "Bob"])

        assert received == ["Bob"]

    async def test_option_with_long_and_short_flags(self, make_app: AppFactory, cache: Cache) -> None:
        """An option is accepted under its long name and its shorthand."""
        received: list[str] = []

        @command("greet", "Greets", cache=cache)
        async def greet(name: Annotated[str, CommandOption("n")]) -> None:
            received.append(name)

        blnt = await make_app()
        await blnt.run_command(["greet", "--name", "Bob"])
        await blnt.run_command(["greet", "-n", "Ann"])

        assert received == ["Bob", "Ann"]

    async def test_bare_class_annotation_is_rejected(self, make_app: AppFactory, cache: Cache) -> None:
        """Annotating with `CommandArg` or `CommandOption` itself instead of an instance fails at build."""

        @command("greet", "Greets", cache=cache)
        async def greet(name: Annotated[str, CommandArg], loud: Annotated[bool, CommandOption] = False) -> None:
            pass

        with pytest.raises(CommandDefinitionError, match="CommandArg\\(\\) instead of the bare class"):
            await make_app()


class Base:
    pass


class Impl(Base):
    pass


class FixedResolver(ServiceResolver[..., Any]):
    """A resolver that is not tied to a registered implementation."""

    @property
    @override
    def name(self) -> str:
        return "fixed"

    @property
    @override
    def scope(self) -> InjectionScope:
        return InjectionScope.SINGLETON

    @property
    @override
    def required(self) -> TWrap[Any]:
        return wrap_type(Base)

    @override
    def get_resolution_hints(self, context: ResolutionContext) -> dict[str, TWrap[Any]]:
        return {}

    @override
    def get_instance_function(self) -> FWrap[..., Any]:
        return wrap_func(self.get_resolution_func)

    @override
    def get_resolution_signature(self) -> inspect.Signature:
        return inspect.signature(self.get_resolution_func)

    @override
    def get_resolution_func(self, context: ResolutionContext) -> ResolutionFunction[..., Any]:
        return lambda: Base()


class TestDebugTree:
    def test_lines_show_scope_and_implementation(self) -> None:
        """Each registered type prints its scope, and its implementation when it differs."""
        services = ServiceCollection()
        services.add_singleton(Base, Impl)
        services.add_scoped(Impl)

        lines = [line.strip() for line in format_type_tree(build_type_tree(services))]

        assert lines[-2:] == [f"{Base.__qualname__} -> {Impl.__qualname__}: singleton", f"{Impl.__qualname__}: scoped"]

    def test_custom_resolver_shows_its_name(self) -> None:
        """A type served by a custom resolver prints the resolver name instead of an implementation."""
        services = ServiceCollection()
        services.add_resolver(FixedResolver())

        lines = format_type_tree(build_type_tree(services))

        assert lines[-1].endswith(": singleton (fixed)")

    def test_filter_keeps_matching_names_only(self) -> None:
        """The filter keeps types whose full name contains the given text."""
        services = ServiceCollection()
        services.add_singleton(Base)
        services.add_singleton(Impl)

        assert build_type_tree(services, "Nope") == {}
        assert len(format_type_tree(build_type_tree(services, "Impl"))) > 0

    @staticmethod
    def _fake(module: str, qualname: str) -> type[Any]:
        cls = type(qualname, (), {})
        cls.__module__ = module
        cls.__qualname__ = qualname
        return cls

    def test_types_are_sorted_by_name(self) -> None:
        """Types are placed in name order, so the output does not depend on registration order."""
        services = ServiceCollection()
        services.add_singleton(self._fake("pkg", "Zed"))
        services.add_singleton(self._fake("pkg", "Alpha"))

        lines = [line.strip() for line in format_type_tree(build_type_tree(services))]

        assert lines == ["pkg", "Alpha: singleton", "Zed: singleton"]

    def test_type_conflicting_with_module_raises(self) -> None:
        """A type placed where a module segment already is cannot be added to the tree."""
        services = ServiceCollection()
        services.add_singleton(self._fake("pkg.sub", "Child"))
        services.add_singleton(self._fake("pkg", "sub"))

        with pytest.raises(TypeError, match="conflicts with a module path"):
            build_type_tree(services)

    def test_module_conflicting_with_type_raises(self) -> None:
        """A module segment placed where a type already is cannot be added to the tree."""
        services = ServiceCollection()
        services.add_singleton(self._fake("pkg", "aaa"))
        services.add_singleton(self._fake("pkg.aaa", "zzz"))

        with pytest.raises(TypeError, match="conflicts with a registered type"):
            build_type_tree(services)
