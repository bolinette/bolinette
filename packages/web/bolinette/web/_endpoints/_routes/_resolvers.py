import json
from typing import Any, override

from muotti import Mapper, is_value_type
from muotti.errors import ConversionError
from peritype import TWrap
from soupape.extension import AnnotatedResolutionFunction, ResolutionContext

from bolinette.web._abstract import Request
from bolinette.web._endpoints import PathParams, Route
from bolinette.web._endpoints._resolution import (
    absent,
    caller_context,
    convert_value,
    map_payload,
    missing_payload,
    required_type,
)
from bolinette.web.exceptions import BadRequestError, InternalServerError


def _convert(mapper: Mapper, value: str, required: TWrap[Any], param_name: str) -> Any:
    if not is_value_type(required):
        raise InternalServerError(f"Could not inject param '{param_name}' of type {required}")
    try:
        return convert_value(mapper, value, required, param_name)
    except ConversionError as err:
        raise BadRequestError(
            f"Unable to convert {param_name} to type {required}",
            "web.route.param.wrong_type",
        ) from err


class PathParam(AnnotatedResolutionFunction):
    @override
    def __resolve__(self, context: ResolutionContext, path_params: PathParams, mapper: Mapper) -> Any:
        caller = caller_context(context, "path parameter")
        required = required_type(context, "path parameter")
        name = caller.param_name
        if name not in path_params:
            return absent(
                context,
                caller,
                required,
                BadRequestError(f"Path parameter '{name}' is missing", "web.route.param.missing", {"name": name}),
            )
        return _convert(mapper, path_params[name], required, name)


class QueryParam(AnnotatedResolutionFunction):
    @override
    def __resolve__(self, context: ResolutionContext, request: Request, mapper: Mapper) -> Any:
        caller = caller_context(context, "query parameter")
        required = required_type(context, "query parameter")
        name = caller.param_name
        if name not in request.query_params or not request.query_params[name]:
            return absent(
                context,
                caller,
                required,
                BadRequestError(f"Query parameter '{name}' is missing", "web.route.query.missing", {"name": name}),
            )
        values = request.query_params[name]
        if not required.union and required.inner_type is list:
            element = required.generic_params[0]
            return [_convert(mapper, value, element, name) for value in values]
        return _convert(mapper, values[-1], required, name)


class Payload(AnnotatedResolutionFunction):
    @override
    async def __resolve__(
        self,
        context: ResolutionContext,
        request: Request,
        mapper: Mapper,
        route: Route,
    ) -> Any:
        caller = caller_context(context, "payload")
        required = required_type(context, "payload")
        try:
            body = await request.json()
        except json.JSONDecodeError:
            body = None
        if body is None:
            return absent(context, caller, required, missing_payload(route))
        return map_payload(mapper, body, required, route)
