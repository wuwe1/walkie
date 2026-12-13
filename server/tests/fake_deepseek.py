"""假的 DeepSeek：按 OpenAI 兼容的 SSE 流式回放事先给好的回复，记下收到的请求。测试不打真 API。"""

import asyncio
import json
import socket
from contextlib import asynccontextmanager

from aiohttp import web


@asynccontextmanager
async def deepseek(replies: list[str], *, first_s: float = 0.0, hang: bool = False, requests: list | None = None):
    """replies 依次用作每次请求的回复，一个字一个 chunk。first_s：第一个 chunk 前等多久。

    hang：收下请求，什么也不回（黑洞）。
    """
    queue = list(replies)

    async def chat(request: web.Request):
        if requests is not None:
            requests.append({"headers": dict(request.headers), "body": await request.json()})
        if hang:
            await asyncio.sleep(3600)
        reply = queue.pop(0) if queue else "转好。"
        r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await r.prepare(request)
        await asyncio.sleep(first_s)
        for ch in reply:
            chunk = {"choices": [{"index": 0, "delta": {"content": ch}}]}
            await r.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
        await r.write(b"data: [DONE]\n\n")
        return r

    app = web.Application()
    app.router.add_post("/chat/completions", chat)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    try:
        yield f"http://127.0.0.1:{port}/chat/completions"
    finally:
        await runner.cleanup()
