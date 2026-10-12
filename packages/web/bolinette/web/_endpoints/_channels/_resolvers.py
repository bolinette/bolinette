from typing import Any, override

from muotti import Mapper
from soupape.extension import AnnotatedResolutionFunction, ResolutionContext

from bolinette.web._endpoints import Channel
from bolinette.web._endpoints._channels._objects import IncomingMessage
from bolinette.web._endpoints._resolution import absent, caller_context, map_payload, missing_payload, required_type


class Message(AnnotatedResolutionFunction):
    @override
    def __resolve__(
        self,
        context: ResolutionContext,
        incoming: IncomingMessage,
        mapper: Mapper,
        channel: Channel,
    ) -> Any:
        caller = caller_context(context, "message")
        required = required_type(context, "message")
        if incoming.data is None:
            return absent(context, caller, required, missing_payload(channel))
        return map_payload(mapper, incoming.data, required, channel)
