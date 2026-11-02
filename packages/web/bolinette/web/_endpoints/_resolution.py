from http import HTTPStatus
from typing import Any, Protocol, cast

from mirino import ExpressionTree
from muotti import FieldSpec, Mapper, is_value_type
from muotti.errors import (
    ConversionError,
    DestinationNotNullableError,
    MappingError,
    SourceNotFoundError,
    ValidationError,
)
from peritype import FWrap, TWrap, wrap_type
from soupape.extension import CallerContext, ResolutionContext

from bolinette.web.exceptions import (
    BadRequestError,
    GroupedWebError,
    MissingParameterError,
    ParameterNotNullableError,
    WebError,
    WrongParameterTypeError,
)


class PayloadTarget(Protocol):
    @property
    def owner(self) -> TWrap[Any] | None: ...

    @property
    def func(self) -> FWrap[..., Any]: ...


def caller_context(context: ResolutionContext, marker: str) -> CallerContext:
    if context.caller_context is None:  # pragma: no cover
        raise TypeError(f"A {marker} can only resolve a function parameter")
    return context.caller_context


def required_type(context: ResolutionContext, marker: str) -> TWrap[Any]:
    if context.required is None:  # pragma: no cover
        raise TypeError(f"A {marker} can only resolve an annotated parameter")
    return context.required


def absent(context: ResolutionContext, caller: CallerContext, required: TWrap[Any], error: WebError) -> Any:
    del context
    if caller.has_default_value:
        return caller.default_value
    if required.nullable:
        return None
    raise error


def convert_value(mapper: Mapper, value: Any, required: TWrap[Any], name: str) -> Any:
    value_cls = cast(type[Any], type(value))
    return mapper.converter.convert(
        value,
        FieldSpec.from_type(name, required),
        ExpressionTree.new(required),
        ExpressionTree.new(wrap_type(value_cls)),
    )


def map_payload(mapper: Mapper, body: Any, required: TWrap[Any], endpoint: PayloadTarget) -> Any:
    value_payload = is_value_type(required)
    match body:
        case dict():
            src_cls: type[Any] = dict[str, Any]
        case list():
            src_cls = list[Any]
        case _ if value_payload:
            src_cls = cast(type[Any], type(body))
        case _:
            raise invalid_payload(required, endpoint)
    dest_cls = required.value_type if value_payload else required.nodes[0].origin
    try:
        return mapper.map(src_cls, dest_cls, body, validate=True)
    except ValidationError as err:
        raise build_payload_error(err, required, endpoint) from err


def missing_payload(endpoint: PayloadTarget) -> BadRequestError:
    return BadRequestError(
        "Payload expected but none provided",
        "payload.expected",
        ctrl=endpoint.owner,
        route=endpoint.func,
    )


def build_payload_error(err: ValidationError, required: TWrap[Any], endpoint: PayloadTarget) -> GroupedWebError:
    return GroupedWebError(
        [transform_error(e, required, endpoint) for e in err.errors],
        HTTPStatus.BAD_REQUEST,
        ctrl=endpoint.owner,
        route=endpoint.func,
    )


def invalid_payload(required: TWrap[Any], endpoint: PayloadTarget) -> BadRequestError:
    return BadRequestError(
        f"Payload could not be mapped to {required}",
        "payload.invalid",
        {"type": str(required)},
        ctrl=endpoint.owner,
        route=endpoint.func,
    )


def transform_error(err: MappingError, required: TWrap[Any], endpoint: PayloadTarget) -> WebError:
    if err.dest is None:
        return invalid_payload(required, endpoint)
    match err:
        case SourceNotFoundError():
            return MissingParameterError(err.dest, ctrl=endpoint.owner, route=endpoint.func)
        case DestinationNotNullableError():
            return ParameterNotNullableError(err.dest, ctrl=endpoint.owner, route=endpoint.func)
        case ConversionError() if err.target is not None:
            return WrongParameterTypeError(err.dest, err.target, ctrl=endpoint.owner, route=endpoint.func)
        case _:
            return invalid_payload(required, endpoint)
