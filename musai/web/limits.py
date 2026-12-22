"""How much anyone may send to the cloud. It holds no courses and no files, so its forms and reports are small.

Read and counted here, before any page or parser sees it: one 29 MB body, sent by nobody in particular, took
1.5 GB of memory. The relay has its own limit (`routes_relay.MAX_BYTES`) and checks who asks before reading.
"""

from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

MAX_BYTES = 1024 * 1024
RELAY = "/app/gemini/"


class BodyLimit:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith(RELAY):
            return await self.app(scope, receive, send)
        said = dict(scope["headers"]).get(b"content-length", b"0")
        body, more = bytearray(), not said.isdigit() or int(said) <= MAX_BYTES
        fits = more
        while more:
            piece = await receive()
            if piece["type"] == "http.disconnect":
                return None
            body += piece.get("body", b"")
            more, fits = piece.get("more_body", False), len(body) <= MAX_BYTES
            more = more and fits
        if not fits:
            return await PlainTextResponse("Too much data.", 413)(scope, receive, send)
        given = False

        async def replay():
            nonlocal given
            if given:
                return await receive()
            given = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)
