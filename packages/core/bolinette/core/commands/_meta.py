from dataclasses import dataclass
from typing import Any, override

from saihai import CommandArg as _CommandArg
from saihai import CommandOption as _CommandOption
from saihai import CommandParam as _CommandParam
from soupape.extension import AnnotatedResolutionFunction, ResolutionContext

RUN_STARTUP_EXTRA = "run_startup"


@dataclass(slots=True, frozen=True)
class ParsedParams:
    params: dict[str, Any]


class _ResolvedParam(AnnotatedResolutionFunction):
    @override
    def __resolve__(self, context: ResolutionContext, params: ParsedParams) -> Any:
        if context.caller_context is None:  # pragma: no cover
            raise TypeError("A command parameter can only resolve a function parameter")
        return params.params[context.caller_context.param_name]


class CommandParam(_CommandParam, _ResolvedParam):
    pass


class CommandArg(_CommandArg, _ResolvedParam):
    pass


class CommandOption(_CommandOption, _ResolvedParam):
    pass
