"""Business B3 review point 7: oversized uploads stop before they are spooled."""

import asyncio

from app.middleware.body_size_limit import BodySizeLimitMiddleware, _limit_for

PATH = "/api/v1/businesses/00000000-0000-0000-0000-000000000000/documents"


def _run(headers, chunks):
    seen = {"app_called": False}
    sent = []

    async def app(scope, receive, send):
        seen["app_called"] = True
        while True:
            m = await receive()
            if m["type"] == "http.disconnect" or not m.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 201, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    queue = [
        {"type": "http.request", "body": c, "more_body": i < len(chunks) - 1}
        for i, c in enumerate(chunks)
    ]

    async def receive():
        return queue.pop(0) if queue else {"type": "http.disconnect"}

    async def send(m):
        sent.append(m)

    scope = {"type": "http", "method": "POST", "path": PATH, "headers": headers}
    asyncio.run(BodySizeLimitMiddleware(app)(scope, receive, send))
    return seen["app_called"], [m.get("status") for m in sent if m["type"] == "http.response.start"]


def test_content_length_over_cap_is_refused_before_the_app():
    limit = _limit_for(PATH)
    called, statuses = _run([(b"content-length", str(limit + 1).encode())], [b""])
    assert called is False and statuses == [413]


def test_chunked_body_over_cap_is_stopped():
    limit = _limit_for(PATH)
    called, statuses = _run([], [b"x" * limit, b"x" * 10])
    assert statuses == [413]


def test_small_upload_passes_and_other_paths_are_untouched():
    assert _run([(b"content-length", b"10")], [b"x" * 10]) == (True, [201])
    assert _limit_for("/api/v1/businesses/me") is None
