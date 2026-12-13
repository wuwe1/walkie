"""共用的 fixture。"""

import asyncio
import tempfile
import threading
from pathlib import Path

import pytest
import uvicorn

from walkie import cli, server
from walkie.bridge import Bridge
from walkie.front import Front


@pytest.fixture
def agent(monkeypatch):
    """在另一个线程里起会话接口（命令是同步的）。返回 bridge，测试可以开关通话。"""
    state = tempfile.TemporaryDirectory(prefix="w")  # pytest 的 tmp_path 太长，超过 unix socket 路径的上限
    sock = Path(state.name) / "agent.sock"
    monkeypatch.setattr(cli, "SOCK", sock)
    server.bridge, server.front, server.call, server.held = Bridge(), Front(key=None), None, []
    srv = uvicorn.Server(uvicorn.Config(server.agent, uds=str(sock), log_level="warning"))
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_until_complete, args=(srv.serve(),))
    thread.start()
    while not srv.started:
        thread.join(0.01)

    def in_loop(fn):  # 在服务的事件循环里调 fn，返回它的结果
        async def go():
            return fn()

        return asyncio.run_coroutine_threadsafe(go(), loop).result()

    yield in_loop
    srv.should_exit = True
    thread.join()
    state.cleanup()
