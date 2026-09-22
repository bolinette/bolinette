from escondite import Cache
from saihai import CommandParser, ParsedCommand
from soupape import AsyncInjector

from bolinette.core.commands._meta import RUN_STARTUP_EXTRA, ParsedParams


def resolve_command_parser(cache: Cache) -> CommandParser:
    return CommandParser(cache, prog="blnt", description="Bolinette Framework")


def _make_params_resolver(cmd: ParsedCommand):
    def _resolve_params() -> ParsedParams:
        return ParsedParams({**cmd.args})

    return _resolve_params


class CommandRunner:
    def __init__(self, injector: AsyncInjector, parser: CommandParser) -> None:
        self._injector = injector
        self._parser = parser

    def parse(self, args: list[str]) -> ParsedCommand:
        return self._parser.parse_command(args)

    @staticmethod
    def runs_startup(cmd: ParsedCommand) -> bool:
        return bool(cmd.meta.extras.get(RUN_STARTUP_EXTRA, True))

    async def run(self, cmd: ParsedCommand) -> int | None:
        async with self._injector.get_scoped_injector() as scope:
            scope.services.add_scoped(_make_params_resolver(cmd))
            return await scope.call(cmd.func)
