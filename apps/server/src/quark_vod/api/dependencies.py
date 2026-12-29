"""Application resources injected at the HTTP boundary."""

from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from quark_vod.application.playback.coordinator import Playback
from quark_vod.infrastructure.storage import private


class AdminJSONRoute(APIRoute):
    """Bound automatic FastAPI body parsing and keep submitted values out of errors."""

    def get_route_handler(self):
        handler = super().get_route_handler()
        if self.body_field is None:
            return handler

        async def bounded(request: Request):
            limit = 256 * 1024
            lengths = request.headers.getlist("content-length")
            if lengths and (len(lengths) != 1 or not lengths[0].isascii()
                            or not lengths[0].isdecimal() or len(lengths[0]) > 8 or int(lengths[0]) > limit):
                raise HTTPException(413, "admin_body_too_large")
            remaining = limit

            async def receive():
                nonlocal remaining
                message = await request.receive()
                remaining -= len(message.get("body", b""))
                if remaining < 0:
                    raise HTTPException(413, "admin_body_too_large")
                return message

            bounded_request = Request(request.scope, receive)
            try:
                private.parse_json(await bounded_request.body(), limit)
            except private.StateError:
                raise HTTPException(422, "invalid_admin_request") from None
            try:
                return await handler(bounded_request)
            except RequestValidationError:
                raise HTTPException(422, "invalid_admin_request") from None

        return bounded


async def playback_for(request: Request) -> Playback:
    playback = getattr(request.app.state, "playback", None)
    if playback is None:
        raise HTTPException(status_code=503, detail="temporarily_unavailable")
    return playback


PlaybackDep = Annotated[Playback, Depends(playback_for)]


def paired_route(router, path, other_method, operation, **options):
    """One OpenAPI operation per method, with the original combined Allow header."""
    def register(endpoint):
        methods = ("GET", other_method)
        endpoint.allowed_methods = methods
        for method in methods:
            router.add_api_route(
                path, endpoint, methods=[method], operation_id=f"{operation}_{method.lower()}", **options
            )
        return endpoint

    return register
