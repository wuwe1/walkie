"""walkie channel：MCP 握手、工具、事件推送（meta 的键）、只认一个取消息的、拉起 serve、stdio 走一遍。"""

import io
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from walkie import channel, cli, server
from walkie.bridge import Dispatch
from walkie.channel import Channel, event_notification, notification

SRC = str(Path(__file__).parents[1] / "src")


class Lines(io.TextIOBase):
    """Channel 写出的每一行放进队列，测试按顺序取。"""

    def __init__(self):
        self.q: queue.Queue[dict] = queue.Queue()

    def write(self, s: str) -> int:
        for line in s.splitlines():
            self.q.put(json.loads(line))
        return len(s)

    def get(self, timeout: float = 3) -> dict:
        return self.q.get(timeout=timeout)


def talk(*msgs: dict) -> list[dict]:
    out = Lines()
    Channel(out).serve(json.dumps(m) + "\n" for m in msgs)
    return list(out.q.queue)


def call(name: str, **arguments) -> dict:
    [r] = talk({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments, "_meta": {"progressToken": 1}}})
    return r["result"]


def test_handshake_falls_back_from_discover_and_declares_the_channel():
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
    got = talk(
        {"jsonrpc": "2.0", "id": "server-discover-probe-1", "method": "server/discover", "params": {"_meta": meta}},
        {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}}},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}},  # 不认识的通知：不回
    )
    discover, init, tools, ping = got
    assert discover == {"jsonrpc": "2.0", "id": "server-discover-probe-1",
                        "error": {"code": -32601, "message": "不支持 server/discover"}}
    result = init["result"]
    assert result["protocolVersion"] == "2025-06-18" and result["serverInfo"]["name"] == "walkie"
    assert result["capabilities"] == {"experimental": {"claude/channel": {}}, "tools": {}}
    assert "kind" in result["instructions"] and "task_update" in result["instructions"]
    assert {t["name"] for t in tools["result"]["tools"]} == {"reply", "task_update", "task_new", "status", "voice"}
    assert all(t["inputSchema"]["type"] == "object" for t in tools["result"]["tools"])
    assert ping == {"jsonrpc": "2.0", "id": 2, "result": {}}


def test_bad_json_is_a_parse_error():
    out = Lines()
    Channel(out).serve(["{oops\n"])
    assert out.get()["error"]["code"] == -32700


def test_meta_keys_are_only_letters_digits_and_underscores():
    n = notification("正文", **{"task-id": "t-1", "walkie/front": "x", "at": 3, "gone": None})
    assert n == {"jsonrpc": "2.0", "method": "notifications/claude/channel",
                 "params": {"content": "正文", "meta": {"task_id": "t-1", "walkie_front": "x", "at": "3"}}}


def test_events_become_channel_notifications():
    from walkie.bridge import Bridge

    b = Bridge()
    b.start_call()
    ctx = b.context_id
    front = {"handled": "dispatched", "reply": "好，我让它去查。"}
    task = b.dispatch(Dispatch("查天气", "用户想知道明天上海会不会下雨。"), front)
    b.dispatch(Dispatch(task.id, "用户说只看上午。"), front)
    b.user_message("帮我看看 CI", {"handled": "none"})
    b.interrupted({"messageId": "m-1", "role": "ROLE_AGENT", "parts": [{"text": "第一句。第二句。"}]}, 4)
    b.end_call()
    b.summary(ctx, "聊了天气。")
    got = [event_notification(e) for e in b._outbox]
    assert got[0] is None and got[-2] is None  # 接通、挂断不推
    params = [n["params"] for n in got if n]
    assert params == [
        {"content": "用户想知道明天上海会不会下雨。",
         "meta": {"kind": "task", "task_id": task.id, "title": "查天气", "context_id": ctx, "front_said": "好，我让它去查。"}},
        {"content": "用户说只看上午。", "meta": {"kind": "message", "task_id": task.id, "context_id": ctx}},
        {"content": "帮我看看 CI", "meta": {"kind": "turn", "front": "none", "context_id": ctx}},
        {"content": "第一句。第二句。", "meta": {"kind": "interrupted", "interrupted_at": "4"}},
        {"content": "聊了天气。", "meta": {"kind": "summary", "context_id": ctx}},
    ]
    for p in params:
        assert all(set(k) <= set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_") for k in p["meta"])


def test_tools_echo_what_will_be_said(agent):
    r = call("reply", text="测试都过了。")
    assert r == {"content": [{"type": "text", "text": "挂断了，留到下次接通先说：测试都过了。"}], "isError": False}
    r = call("task_new", title="跑测试")
    assert r["content"][0]["text"] == "开了 t-1「跑测试」" and not r["isError"]
    r = call("task_update", task_id="t-1", state="input-required", say="要不要连集成测试一起跑？")
    assert r["content"][0]["text"] == "t-1 现在是 input-required；挂断了，留到下次接通先说：要不要连集成测试一起跑？"
    status = json.loads(call("status")["content"][0]["text"])
    assert status["tasks"][0]["status"]["state"] == "TASK_STATE_INPUT_REQUIRED" and status["held"] == 2


def test_tool_errors_say_how_to_fix_them(agent):
    r = call("reply", text="看 `main.py`")
    assert r["isError"] and "代码和链接留在终端里" in r["content"][0]["text"]
    assert call("task_update", task_id="t-9", state="completed")["isError"]
    assert call("nope")["isError"]


def test_tools_without_walkie_say_it_is_not_running(monkeypatch):
    monkeypatch.setattr(cli, "SOCK", Path("/nonexistent/agent.sock"))
    r = call("status")
    assert r["isError"] and "没在跑" in r["content"][0]["text"]


def test_events_are_pushed_only_after_initialized_and_a_newer_taker_wins(agent):
    out = Lines()
    ch = Channel(out)
    agent(server.bridge.start_call)
    assert out.q.empty()
    ch.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    agent(lambda: server.bridge.dispatch(Dispatch("查天气", "用户想知道明天会不会下雨。"), {"handled": "dispatched"}))
    n = out.get()
    assert n["method"] == "notifications/claude/channel" and n["params"]["meta"]["kind"] == "task"
    while not server.bridge.status()["agent"]["waiting"]:
        time.sleep(0.01)
    taker = threading.Thread(target=cli.main, args=(["next", "--timeout", "0.5"],))
    taker.start()  # 另一个会话的 walkie next
    n = out.get()
    assert n["params"]["meta"] == {"kind": "superseded"} and "另一个会话接管了" in n["params"]["content"]
    taker.join()
    agent(lambda: server.bridge.summary(None, "x"))
    with pytest.raises(queue.Empty):
        out.get(0.5)  # 停了，不再抢


def test_starts_serve_detached_when_it_is_not_running(monkeypatch, tmp_path):
    marker = tmp_path / "sid"
    monkeypatch.setattr(channel, "STATE", tmp_path)
    monkeypatch.setattr(channel, "SERVE_LOG", tmp_path / "serve.log")
    monkeypatch.setattr(channel, "START_S", 0.5)
    monkeypatch.setattr(cli, "SOCK", tmp_path / "agent.sock")
    fake = "import os, sys, time; print('起来了', flush=True); open(sys.argv[1], 'w').write(str(os.getsid(0))); time.sleep(30)"
    monkeypatch.setattr(channel, "SERVE", [sys.executable, "-c", fake, str(marker)])
    assert channel.ensure_serve() is True
    while not marker.exists() or not marker.read_text():
        time.sleep(0.05)
    sid = int(marker.read_text())
    try:
        assert sid != os.getsid(0)  # 新的 session：channel 退出了它也在
        assert (tmp_path / "serve.log").stat().st_mode & 0o777 == 0o600
    finally:
        os.killpg(sid, 15)
    assert "起来了" in (tmp_path / "serve.log").read_text()


def test_does_not_start_serve_when_it_is_running(agent, monkeypatch):
    monkeypatch.setattr(channel, "SERVE", ["false"])
    assert channel.ensure_serve() is False


def test_over_stdio(agent):
    """真的起一个 channel 进程，按 Claude Code 的顺序说话；会话的事推出来，工具调得通。"""
    env = {**os.environ, "WALKIE_STATE": str(cli.SOCK.parent)}
    p = subprocess.Popen([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {SRC!r}); "
                          "from walkie.channel import main; main()"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, text=True, encoding="utf-8")

    def send(m):
        p.stdin.write(json.dumps(m, ensure_ascii=False) + "\n")
        p.stdin.flush()

    def recv():
        return json.loads(p.stdout.readline())

    try:
        send({"jsonrpc": "2.0", "id": "d", "method": "server/discover", "params": {}})
        assert recv()["error"]["code"] == -32601
        send({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
        assert recv()["result"]["capabilities"]["experimental"] == {"claude/channel": {}}
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert len(recv()["result"]["tools"]) == 5
        agent(server.bridge.start_call)
        while not server.bridge.status()["agent"]["waiting"]:
            time.sleep(0.01)
        agent(lambda: server.bridge.dispatch(Dispatch("查天气", "用户想知道明天会不会下雨。"), {"handled": "dispatched"}))
        n = recv()
        assert n["params"]["content"] == "用户想知道明天会不会下雨。" and n["params"]["meta"]["task_id"] == "t-1"
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
              "params": {"name": "task_update", "arguments": {"task_id": "t-1", "state": "completed", "say": "明天不下雨。"},
                         "_meta": {"claudecode/toolUseId": "x"}}})
        r = recv()
        assert r["id"] == 2 and not r["result"]["isError"] and "明天不下雨。" in r["result"]["content"][0]["text"]
        assert server.bridge.tasks["t-1"].state == "TASK_STATE_COMPLETED"
    finally:
        p.stdin.close()
        p.wait(5)
