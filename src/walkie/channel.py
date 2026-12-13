"""`walkie channel`：stdio 上的 MCP 服务端，把电话这边的事推进 Claude Code 会话（channel），会话用工具回话。

.mcp.json 里配 `bin/walkie channel`，用 `claude --dangerously-load-development-channels server:walkie` 启动会话。
传输是 MCP 的 stdio：每行一个 JSON-RPC 2.0 消息，stdout 只走协议，诊断写 stderr。只做用得到的：initialize、
tools/list、tools/call、ping；不认识的请求回 -32601（Claude Code 先发的 server/discover 也是，它会退回 initialize）。
声明 experimental["claude/channel"]，事件用 notifications/claude/channel 推（content + meta）；
meta 的键只能是字母、数字、下划线，别的 Claude Code 会悄悄丢掉，所以统一经 notification() 换掉。

事件和 `walkie next` 从同一个地方来：长轮询 agent.sock 的 /next，同一时间只认最新的一个取消息的。
别的会话的 `walkie next` 或者另一个 channel 接管了，这里推一条 kind=superseded 就停，不再抢。
起来时 walkie serve 没在跑，就在后台拉起 `bin/walkie serve`：新的 session，这个进程退出了它也接着跑，
输出进 $WALKIE_STATE/serve.log（serve 的日志里没有通话内容）。

只用标准库。
"""

import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from walkie import STATE
from walkie.cli import fetch

PROTOCOL = "2025-06-18"
WALKIE = Path(__file__).resolve().parents[2] / "bin" / "walkie"
SERVE = [str(WALKIE), "serve"]
SERVE_LOG = STATE / "serve.log"
START_S = 180  # 拉起 serve 后最多等它这么久（加载模型）
POLL_S = 60
STATES = ["working", "input-required", "completed", "failed", "canceled"]

INSTRUCTIONS = """walkie 把用户的手机电话接到这个会话。电话由前台（另一个模型）接：闲聊、问进度它自己答；要你做事或拍板时，它把用户的意思写成一段自足的话推给你。事件是 <channel source="walkie"> 消息，看 kind：
- task：前台开的任务（task_id、title），正文是要你做的事。前台已经跟用户说交给你了，不用再应一声，直接做。做完 task_update(state="completed", say="一句结论")；做不成 state="failed"；要用户拍板 state="input-required", say="要问的话"。
- message：用户对 task_id 那个任务的补充、改主意、取消，或者对你提问的回答。取消就停手，置 canceled。
- turn：前台没接上时用户的原话（front 是前台怎么处理的，front_said 是它已经说了的）。要回就 reply。
- interrupted：你说的话念到第 interrupted_at 个字被用户打断了。
- summary：挂断后前台写的通话摘要。看一眼就好，不用回。
- superseded：别的会话接管了电话，这里不再收事件。
say 和 reply 的话原样念给用户：口语，一两句，先说结论；代码、反引号、链接会被拒，留在终端里。通话中马上念，挂断了就留到下次接通先说，所以要写成单独听也懂的话。
前台只照任务状态报进度，结果只能由你说：有了结论就用 say 带上。你不能主动打电话给用户，别说"有结果打给你"。"""

TOOLS = [
    {
        "name": "reply",
        "description": "原样念给电话那头的用户听。挂断了就留到下次接通先说。",
        "inputSchema": {"type": "object", "properties": {
            "text": {"type": "string", "description": "口语，一两句，先说结论；不能有代码、反引号、链接"}},
            "required": ["text"]},
    },
    {
        "name": "task_update",
        "description": "报任务的状态；带 say 就把这句念给用户。input-required 必须带 say（要问的话）。终态不能再改。",
        "inputSchema": {"type": "object", "properties": {
            "task_id": {"type": "string", "description": "比如 t-1"},
            "state": {"type": "string", "enum": STATES},
            "say": {"type": "string", "description": "念给用户的一句话：完成时是结论，input-required 时是问题"}},
            "required": ["task_id", "state"]},
    },
    {
        "name": "task_new",
        "description": "自己开一个任务（进行中）。前台开的任务不用再开；这是给你主动要做、要让前台能报进度的事。",
        "inputSchema": {"type": "object", "properties": {
            "title": {"type": "string", "description": "不超过 16 个字，前台报进度时念它"},
            "say": {"type": "string", "description": "顺便念给用户的一句话"}},
            "required": ["title"]},
    },
    {
        "name": "status",
        "description": "通话、任务、当前音色和可选音色。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "voice",
        "description": "换音色，通话中立刻生效。",
        "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    },
]


def notification(content: str, **meta) -> dict:
    """一条 channel 事件。meta 的键换成只有字母、数字、下划线的，值都是字符串，None 的不要。"""
    clean = {re.sub(r"[^A-Za-z0-9_]", "_", k): str(v) for k, v in meta.items() if v is not None}
    return {"jsonrpc": "2.0", "method": "notifications/claude/channel", "params": {"content": content, "meta": clean}}


def _text(message: dict) -> str:
    return "".join(p.get("text", "") for p in message.get("parts", []))


def event_notification(event: dict) -> dict | None:
    """`walkie next` 的一行变成一条 channel 事件。接通、挂断不推：前台接着电话，会话不用管。"""
    if task := event.get("task"):
        request = (task.get("history") or [{}])[0]
        front = request.get("metadata", {}).get("walkie/front", {})
        return notification(_text(request) or task["metadata"]["walkie/title"], kind="task", task_id=task["id"],
                            title=task["metadata"]["walkie/title"], context_id=task.get("contextId"),
                            front_said=front.get("reply"))
    if m := event.get("message"):
        meta = m.get("metadata", {})
        common = {"task_id": m.get("taskId"), "context_id": m.get("contextId")}
        if "walkie/interruptedAt" in meta:
            return notification(_text(m), kind="interrupted", interrupted_at=meta["walkie/interruptedAt"], **common)
        front = meta.get("walkie/front", {})
        if front.get("handled") == "dispatched":
            return notification(_text(m), kind="message", **common)
        return notification(_text(m), kind="turn", front=front.get("handled"), front_said=front.get("reply") or None,
                            **common)
    if s := event.get("summary"):
        return notification(s["text"], kind="summary", context_id=s.get("contextId"))
    if "call" in event:
        return None
    return notification(json.dumps(event, ensure_ascii=False), kind="event")


class ToolError(Exception):
    pass


def api(method: str, path: str, body: dict | bytes | None = None) -> dict:
    """调 agent.sock，返回 JSON；错误变成 ToolError，正文是给会话看的原因。"""
    headers = {}
    if isinstance(body, dict):
        body, headers = json.dumps(body, ensure_ascii=False).encode(), {"Content-Type": "application/json"}
    try:
        status, data = fetch(method, path, body, headers=headers)
    except OSError:
        raise ToolError("walkie 没在跑，或者还在加载模型；过一会儿再试") from None
    if status >= 400:
        try:
            raise ToolError(json.loads(data)["error"])
        except (ValueError, KeyError):
            raise ToolError(data) from None
    return json.loads(data)


def _spoken(result: dict, text: str | None) -> str:
    if not text:
        return ""
    return f"；挂断了，留到下次接通先说：{text}" if result.get("held") else f"；念给用户：{text}"


def call_tool(name: str, args: dict) -> str:
    """执行一个工具，返回给会话看的结果。要念的话原样写进结果，留在会话记录里。"""
    if name == "reply":
        text = args.get("text", "")
        r = api("POST", "/reply", text.encode())
        return ("挂断了，留到下次接通先说：" if r.get("held") else "念给用户：") + text
    if name == "task_update":
        say = args.get("say")
        r = api("POST", f"/task/{args.get('task_id', '')}", {"state": args.get("state", ""), "say": say})
        return f"{r['statusUpdate']['taskId']} 现在是 {args['state']}" + _spoken(r, say)
    if name == "task_new":
        say = args.get("say")
        r = api("POST", "/task", {"title": args.get("title", ""), "say": say})
        return f"开了 {r['task']['id']}「{r['task']['metadata']['walkie/title']}」" + _spoken(r, say)
    if name == "status":
        return json.dumps(api("GET", "/status"), ensure_ascii=False, indent=1)
    if name == "voice":
        return f"换成了 {api('POST', '/voice', args.get('name', '').encode())['voice']}"
    raise ToolError(f"没有工具 {name}")


def reachable() -> bool:
    try:
        return fetch("GET", "/status", timeout=5)[0] == 200
    except OSError:
        return False


def ensure_serve() -> bool:
    """walkie serve 没在跑就拉起来，等它能连上。返回是不是这里拉起的。

    拿着一把文件锁拉起、等待：同时起来的几个 channel 只拉一次。
    """
    if reachable():
        return False
    STATE.mkdir(parents=True, exist_ok=True)
    STATE.chmod(0o700)
    with open(STATE / "serve.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if reachable():
            return False
        log = os.open(SERVE_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            # 新的 session：Claude Code 退出时杀这个进程组，杀不到它
            subprocess.Popen(SERVE, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                             cwd=WALKIE.parent.parent)
        finally:
            os.close(log)
        print(f"walkie serve 没在跑，拉起来了，日志在 {SERVE_LOG}", file=sys.stderr)
        deadline = time.monotonic() + START_S
        while not reachable() and time.monotonic() < deadline:
            time.sleep(1)
        return True


class Channel:
    def __init__(self, out=None):
        self._out = out or sys.stdout
        self._lock = threading.Lock()
        self._listening = False
        self.session = os.environ.get("CLAUDE_CODE_SESSION_ID") or "walkie channel"

    def send(self, obj: dict) -> None:
        with self._lock:
            self._out.write(json.dumps(obj, ensure_ascii=False) + "\n")
            self._out.flush()

    def handle(self, msg: dict) -> dict | None:
        """处理一条收到的消息，返回要回的（通知不回）。"""
        method, rid = msg.get("method"), msg.get("id")
        if method is None:  # 对方回我们的，用不上
            return None
        if rid is None:
            if method == "notifications/initialized":
                self.start()
            return None
        params = msg.get("params") or {}
        if method == "initialize":
            result = {
                "protocolVersion": PROTOCOL,
                "capabilities": {"experimental": {"claude/channel": {}}, "tools": {}},
                "serverInfo": {"name": "walkie", "version": "0.1.0"},
                "instructions": INSTRUCTIONS,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            try:
                text, error = call_tool(params.get("name", ""), params.get("arguments") or {}), False
            except ToolError as e:
                text, error = str(e), True
            result = {"content": [{"type": "text", "text": text}], "isError": error}
        else:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"不支持 {method}"}}
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def start(self) -> None:
        """会话准备好了才开始取消息：之前推的通知会被丢掉。"""
        if not self._listening:
            self._listening = True
            threading.Thread(target=self.listen, daemon=True).start()

    def listen(self) -> None:
        ensure_serve()
        headers = {"X-Walkie-Session": self.session}
        while True:
            try:
                status, data = fetch("GET", f"/next?timeout={POLL_S}", timeout=POLL_S + 10, headers=headers)
            except OSError:  # walkie 停了或者在重启：等它回来
                time.sleep(2)
                continue
            if status >= 400:
                try:
                    err = json.loads(data)
                except ValueError:
                    err = {"error": data, "exit": 1}
                if err.get("exit") == 6:
                    self.send(notification(f"{err['error']}。这个会话不再收电话的事。", kind="superseded"))
                    return
                time.sleep(2)
                continue
            for line in data.splitlines():
                if n := event_notification(json.loads(line)):
                    self.send(n)

    def serve(self, lines) -> None:
        for line in lines:
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "不是 JSON"}})
                continue
            if (reply := self.handle(msg)) is not None:
                self.send(reply)


def main() -> None:
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    Channel().serve(sys.stdin)


if __name__ == "__main__":
    main()
