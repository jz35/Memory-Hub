"""Loopback authentication for the local management service and its browser UI."""

import secrets

from starlette.responses import JSONResponse


async def read_limited_body(receive, cap):
    """Read one request body. None means the client left; False means the body exceeds cap."""
    body = bytearray()
    while True:
        part = await receive()
        if part["type"] == "http.disconnect":
            return None
        body.extend(part.get("body", b""))
        if len(body) > cap:
            return False
        if not part.get("more_body"):
            return bytes(body)


class LocalAuth:
    def __init__(self, app, config, browser=None):
        self.app, self.config, self.browser = app, config, browser

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        host = headers.get("host", "").split(":")[0].lower()
        error, status = None, 403
        path = scope["path"]
        ui = path.startswith("/api/ui/")
        public_ui = path == "/ui" or path.startswith("/ui/")
        if host not in ("127.0.0.1", "localhost"):
            error = "loopback Host required; browser Origin requests are disabled"
        elif ui and self.browser:
            rejected = self.browser.authenticate(scope, headers)
            if rejected:
                status, error = rejected
        elif public_ui:
            pass
        elif "origin" in headers:
            error = "browser Origin requests are disabled for this endpoint"
        elif scope["path"] != "/health":
            token = headers.get("authorization", "").removeprefix("Bearer ")
            expected = (
                self.config.admin_token if scope["path"].startswith("/admin/") else self.config.read_token
            )
            if not secrets.compare_digest(token, expected):
                status = 403 if secrets.compare_digest(token, self.config.read_token) else 401
                error = (
                    "administrative credential required" if status == 403 else "valid Bearer token required"
                )
        # Read a body before any rejection. On Windows, answering while unread
        # bytes remain makes the stack abort the socket, so the client never
        # sees the HTTP status.
        body = None
        if scope["method"] in ("POST", "PUT", "PATCH"):
            cap = 65536 if path.startswith("/admin/") else 262144
            body = await read_limited_body(receive, cap)
            if body is None:
                return
        if error:
            return await JSONResponse({"error": error}, status_code=status)(scope, receive, send)
        if body is False:
            return await JSONResponse({"error": "request too large"}, status_code=413)(scope, receive, send)
        if body is not None:
            supplied = False
            original = receive

            async def replay():
                nonlocal supplied
                if not supplied:
                    supplied = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await original()

            receive = replay

        async def secured_send(message):
            if message["type"] == "http.response.start" and (ui or public_ui):
                message["headers"] = [*message.get("headers", []),
                    (b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"no-referrer"),
                    (b"cache-control", b"no-store"),
                    (b"content-security-policy", b"default-src 'self'; script-src 'self'; style-src 'self'; "
                     b"img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")]
            await send(message)

        if path == "/mcp":
            # A second, project-specific credential. Never accept it as a tool argument.
            lead = [v for k, v in scope["headers"] if k.lower() == b"x-memory-hub-lead"]
            if lead:
                scope["headers"] = [(k, v) for k, v in scope["headers"] if k.lower() != b"x-memory-hub-lead"]
            if len(lead) == 1 and len(lead[0]) == 43 and lead[0].isascii():
                scope["mh_lead"] = lead[0].decode("ascii")
        await self.app(scope, receive, secured_send)
