"""会话这一侧的命令：输出 JSON lines，错误用退出码表达。"""

import asyncio
import json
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
    server.bridge, server.front, server.call = Bridge(), Front(key=None), None
    srv = uvicorn.Server(uvicorn.Config(server.agent, uds=str(sock), log_level="warning"))
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_until_complete, args=(srv.serve(),))
    thread.start()
    while not srv.started:
        thread.join(0.01)

    def in_loop(fn):  # 在服务的事件循环里调 fn
        async def go():
            fn()

        asyncio.run_coroutine_threadsafe(go(), loop).result()

    yield in_loop
    srv.should_exit = True
    thread.join()
    state.cleanup()


def run(capsys, *argv) -> tuple[int, list[dict], str]:
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, [json.loads(line) for line in out.splitlines()], err


def test_exit_codes(agent, capsys):
    assert run(capsys, "reply", "你好。")[0] == 5  # 不在通话中
    code, [task], _ = run(capsys, "task", "new", "改配置")
    assert code == 0 and task["task"]["status"]["state"] == "TASK_STATE_WORKING"
    tid = task["task"]["id"]
    assert run(capsys, "task", tid, "--state", "done")[0] == 2
    assert run(capsys, "task", tid, "--state", "completed", "--say", "好了。")[0] == 5  # 念不出去
    assert run(capsys, "task", "t-99", "--state", "working")[0] == 4
    code, [event], _ = run(capsys, "task", tid, "--state", "canceled")
    assert code == 0 and event["statusUpdate"]["status"]["state"] == "TASK_STATE_CANCELED"
    assert run(capsys, "task", tid, "--state", "working")[0] == 3
    assert run(capsys, "task")[0] == 2
    assert run(capsys, "reply")[0] == 2
    assert run(capsys, "wait")[0] == 2  # 旧命令不在了


def test_unspeakable_reply_says_how_to_fix_it(agent, capsys):
    agent(server.bridge.start_call)
    code, out, err = run(capsys, "reply", "看", "`main.py`")
    assert code == 2 and out == [] and "代码和链接留在终端里" in err


def test_next_prints_json_lines_and_nothing_on_timeout(agent, capsys):
    assert run(capsys, "next", "--timeout", "0.1") == (0, [], "")
    agent(server.bridge.start_call)
    code, [line], _ = run(capsys, "next", "--timeout", "1")
    assert code == 0 and line["call"]["state"] == "connected"


def test_status(agent, capsys):
    code, [s], _ = run(capsys, "status")
    assert code == 0 and s["call"] is None and s["tasks"] == [] and s["front"] == "off"


def test_not_running(monkeypatch, capsys):
    monkeypatch.setattr(cli, "SOCK", Path("/nonexistent/agent.sock"))
    code, _, err = run(capsys, "status")
    assert code == 5 and "没在跑" in err


def test_a_superseded_next_exits_6_and_says_why(agent, capsys):
    import threading

    codes = []
    old = threading.Thread(target=lambda: codes.append(cli.main(["next", "--timeout", "5"])))
    old.start()
    while not server.bridge.status()["agent"]["waiting"]:
        old.join(0.01)
    new = threading.Thread(target=lambda: cli.main(["next", "--timeout", "0.5"]))
    new.start()
    old.join(3)
    new.join(3)
    assert codes == [6] and "另一个会话接管了" in capsys.readouterr().err
