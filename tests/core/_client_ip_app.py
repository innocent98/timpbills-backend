"""Minimal ASGI app that echoes the client IP uvicorn resolved.

Used by test_gunicorn_worker.py to boot gunicorn without the real app's
DB/Redis dependencies.
"""


async def app(scope, receive, send):
    if scope["type"] != "http":
        return
    client = scope.get("client") or ("", 0)
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"text/plain")],
        }
    )
    await send({"type": "http.response.body", "body": client[0].encode()})
