"""会话这一侧的命令：next / reply / task / status / voice。走 agent.sock，输出 JSON lines。

退出码：0 成功；2 用法错或者没过硬闸；3 状态迁移不合法；4 没有这个任务；5 walkie 没在跑；6 这个 next 被另一个会话的 next 顶掉了。
只用标准库，起得快。
"""

import argparse
import http.client
import json
import os
import socket
import sys

from walkie import STATE

SOCK = STATE / "agent.sock"
USAGE = """用法:
  walkie next [--timeout 秒]          等用户的话，一次输出攒下的全部；超时什么也不输出
  walkie reply <文字>                 原样念给用户听
  walkie task new <标题> [--say 文字]  开一个任务（进行中）
  walkie task <id> --state working|input-required|completed|failed|canceled [--say 文字]
  walkie status                      通话、任务、音色
  walkie voice <音色>                 换音色，通话中立刻生效"""


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("walkie", timeout=timeout)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def fetch(method: str, path: str, body: bytes | None = None, *, timeout: float = 30, headers=None) -> tuple[int, str]:
    """发一个请求到 agent.sock，返回 (HTTP 状态码, 正文)。walkie 没在跑就抛 OSError。"""
    conn = UnixConnection(str(SOCK), timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        return r.status, r.read().decode()
    finally:
        conn.close()


def request(method: str, path: str, body: bytes | None = None, *, timeout: float = 30, headers=None) -> int:
    try:
        status, data = fetch(method, path, body, timeout=timeout, headers=headers)
    except (FileNotFoundError, ConnectionRefusedError):
        print(f"walkie 没在跑（连不上 {SOCK}）", file=sys.stderr)
        return 5
    if status >= 400:
        try:
            err = json.loads(data)
            print(err["error"], file=sys.stderr)
            return err["exit"]
        except (ValueError, KeyError):
            print(data, file=sys.stderr)
            return 1
    sys.stdout.write(data if data.endswith("\n") or not data else data + "\n")
    return 0


def post_json(path: str, obj: dict) -> int:
    return request("POST", path, json.dumps(obj, ensure_ascii=False).encode(), headers={"Content-Type": "application/json"})


def usage(msg: str) -> int:
    print(f"{msg}\n{USAGE}", file=sys.stderr)
    return 2


def task(args: list[str]) -> int:
    p = argparse.ArgumentParser(prog="walkie task", add_help=False)
    p.add_argument("--say")
    if args[:1] == ["new"]:
        p.add_argument("title", nargs="+")
        a, extra = p.parse_known_args(args[1:])
        if extra:
            return usage(f"多余的参数：{' '.join(extra)}")
        return post_json("/task", {"title": " ".join(a.title), "say": a.say})
    p.add_argument("id")
    p.add_argument("--state", required=True)
    a, extra = p.parse_known_args(args)
    if extra:
        return usage(f"多余的参数：{' '.join(extra)}")
    return post_json(f"/task/{a.id}", {"state": a.state, "say": a.say})


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    cmd, args = (argv[0], argv[1:]) if argv else ("", [])
    try:
        if cmd == "next":
            p = argparse.ArgumentParser(prog="walkie next")
            p.add_argument("--timeout", type=float, default=600)
            a = p.parse_args(args)
            session = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
            return request("GET", f"/next?timeout={a.timeout}", timeout=a.timeout + 10,
                           headers={"X-Walkie-Session": session})
        if cmd == "reply":
            if not args:
                return usage("要念的话呢？")
            if args[0].startswith("-"):  # 误打的选项（如 --help）会被当成话念给用户听
                return usage(f"reply 没有选项，{args[0]!r} 不会念出去；要念的话直接写在 reply 后面")
            return request("POST", "/reply", " ".join(args).encode())
        if cmd == "task":
            if not args:
                return usage("task 后面要 new <标题> 或者 <id> --state 状态")
            return task(args)
        if cmd == "status" and not args:
            return request("GET", "/status")
        if cmd == "voice" and len(args) == 1:
            return request("POST", "/voice", args[0].encode())
    except SystemExit as e:  # argparse 的用法错，退出码就是 2
        return int(e.code or 0)
    return usage(f"不认识 {' '.join(argv)!r}" if argv else "")


if __name__ == "__main__":
    sys.exit(main())
