"""和会话之间的桥：数据照 A2A 1.0 的子集，传输倒过来，walkie 当服务端，会话用 `walkie next` 拉取。

取的子集：Message（ROLE_USER / ROLE_AGENT，parts 只有 text）、Task（id、contextId、status、history、metadata）、
TaskStatusUpdateEvent。JSON 照 ProtoJSON：字段 camelCase，枚举是大写字符串。一通电话一个 contextId。
walkie 自己只加三个 metadata 键：walkie/front、walkie/interruptedAt、walkie/title；外加两种行：call（接通、挂断）
和 summary（挂断后前台写的摘要）。

前台接整通电话：要会话做事或拍板时，它自己写一段自足的话（Dispatch），开一个 Task 带上它，或者发给已有的 Task；
用户的原话不再逐句交给会话。前台不可用时才把原话交过去（user_message）。

只用标准库：CLI（walkie.cli）也引用这里的错误码。
"""

import asyncio
import itertools
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime


class BridgeError(Exception):
    """会话这一侧的错。exit 是 CLI 的退出码，status 是 HTTP 状态码。"""

    exit = 1
    status = 500


class Usage(BridgeError):
    exit, status = 2, 400


class BadTransition(BridgeError):
    exit, status = 3, 409


class NoSuchTask(BridgeError):
    exit, status = 4, 404


class Superseded(BridgeError):
    exit, status = 6, 409


# 念不出来的东西：代码（反引号、代码块）和链接
_UNSPEAKABLE = re.compile(r"`|\b[a-z][a-z0-9+.-]*://|\bwww\.", re.IGNORECASE)


def speakable(text: str) -> str:
    """要念出来的文字过一道硬闸，过不了就是用法错。"""
    if not text.strip():
        raise Usage("没有要念的字")
    if hit := _UNSPEAKABLE.search(text):
        raise Usage(f"这是要念出来的，用口语说；代码和链接留在终端里（这里有 {hit.group()!r}）")
    return text


WORKING = "TASK_STATE_WORKING"
INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
COMPLETED = "TASK_STATE_COMPLETED"
FAILED = "TASK_STATE_FAILED"
CANCELED = "TASK_STATE_CANCELED"
STATES = {"working": WORKING, "input-required": INPUT_REQUIRED, "completed": COMPLETED, "failed": FAILED, "canceled": CANCELED}
TERMINAL = {COMPLETED, FAILED, CANCELED}
PHONE_STATE = {v: k for k, v in STATES.items()}  # 给手机的状态名：A2A 的小写写法（working、input-required……）
PHONE_DONE = 3  # 手机上除了没结束的任务，再列最近结束的几个
# 给前台看的状态名
SPOKEN_STATE = {WORKING: "进行中", INPUT_REQUIRED: "在等用户回答", COMPLETED: "已完成", FAILED: "失败了", CANCELED: "已取消"}
TITLE_MAX = 16  # 字；前台报进度时念它
# 有没有会话在接（attached）：有 next 挂着就是有。next 刚走也算，分两种：
# - 取走了消息：会话在做事，做完才再挂上 next（walkie next 的用法），BUSY_S 内还算接着；
# - 没取到（超时、那头断了）：会话该马上再挂上，channel 出错后隔 2s 重试，Claude Code 里再挂要一轮模型，
#   给 REPOLL_S；过了还没来就是没人接。
BUSY_S = 600
REPOLL_S = 30


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def text_message(role: str, text: str, context_id: str | None, **extra) -> dict:
    m = {"messageId": f"m-{uuid.uuid4().hex[:12]}", "role": role, "parts": [{"text": text}], **extra}
    if context_id:
        m["contextId"] = context_id
    return m


@dataclass(frozen=True)
class Dispatch:
    """前台写给会话的一件事。to：已有任务的编号（补充、改主意、取消、回答它的提问），或者新任务的标题。"""

    to: str
    text: str


@dataclass(eq=False)
class Task:
    id: str
    title: str
    context_id: str | None
    state: str = WORKING
    started: float = field(default_factory=time.monotonic)
    timestamp: str = field(default_factory=now_iso)
    message: dict | None = None  # 最后一条状态文字（--say）
    history: list[dict] = field(default_factory=list)  # 前台写给会话的话

    def a2a(self) -> dict:
        status = {"state": self.state, "timestamp": self.timestamp}
        if self.message:
            status["message"] = self.message
        t = {"id": self.id, "status": status, "metadata": {"walkie/title": self.title}}
        if self.context_id:
            t["contextId"] = self.context_id
        if self.history:
            t["history"] = self.history
        return t


class Bridge:
    """通话状态、Task 和发给会话的消息，都在内存里；walkie 重启就没了。"""

    def __init__(self):
        self.context_id: str | None = None  # 正在通话时才有
        self.tasks: dict[str, Task] = {}
        self.session: str | None = None  # 最近来取消息的会话（CLAUDE_CODE_SESSION_ID）
        self._outbox: list[dict] = []
        self._changed = asyncio.Event()  # 来了消息，或者来了新的 next
        self._takers = 0  # 每来一个 next 加一；只有最新的那个能取走消息
        self._waiting = 0
        self._left_at: float | None = None  # 上一个 next 什么时候走的
        self._left_with = False  # 它走的时候取走了消息没有
        self._task_ids = itertools.count(1)
        self._calls = itertools.count(1)

    # 通话

    def start_call(self) -> None:
        self.context_id = f"c-{datetime.now():%Y%m%d}-{next(self._calls)}"
        self._post({"call": {"contextId": self.context_id, "state": "connected"}})

    def end_call(self) -> str | None:
        """返回挂断的这通电话的 contextId。"""
        ended, self.context_id = self.context_id, None
        self._post({"call": {"contextId": ended, "state": "ended"}})
        return ended

    def summary(self, context_id: str | None, text: str) -> None:
        """挂断后前台写的摘要。"""
        self._post({"summary": {"contextId": context_id, "text": text}})

    # 消息

    def user_message(self, text: str, front: dict) -> dict:
        """用户的原话，连同前台怎么处理的，交给会话。只在前台没接上时用。"""
        extra = {"metadata": {"walkie/front": front}}
        asking = [t for t in self.tasks.values() if t.state == INPUT_REQUIRED]
        if len(asking) == 1:  # 照 A2A：带上 taskId 就是在继续这个任务；不止一个就由会话自己对上
            extra["taskId"] = asking[0].id
        m = text_message("ROLE_USER", text, self.context_id, **extra)
        self._post({"message": m})
        return m

    def agent_message(self, text: str) -> dict:
        """会话要说的一句话（walkie reply）。只回给会话，不再发回给它；挂断了也收下，下次接通先说。"""
        return text_message("ROLE_AGENT", speakable(text), self.context_id)

    def dispatch(self, d: Dispatch, front: dict) -> Task:
        """前台写给会话的一件事：发给还没结束的那个任务，否则开个新任务。"""
        task = self.tasks.get(d.to)
        if task is not None and task.state not in TERMINAL:
            m = text_message("ROLE_USER", d.text, self.context_id, taskId=task.id, metadata={"walkie/front": front})
            task.history.append(m)
            self._post({"message": m})
            return task
        # 已经结束的任务，接着做就是新任务，沿用标题；编号对不上的，标题从正文里取
        title = task.title if task else (d.text if re.fullmatch(r"t-\d+", d.to) else d.to)
        task = Task(f"t-{next(self._task_ids)}", _title(title), self.context_id)
        task.history.append(text_message("ROLE_USER", d.text, self.context_id, taskId=task.id,
                                         metadata={"walkie/front": front}))
        self.tasks[task.id] = task
        self._post({"task": task.a2a()})
        return task

    def interrupted(self, message: dict, at: int) -> None:
        """会话的话念到第 at 个字时被用户打断：把原消息带上 walkie/interruptedAt 回给会话。"""
        self._post({"message": {**message, "metadata": {**message.get("metadata", {}), "walkie/interruptedAt": at}}})

    # Task

    def new_task(self, title: str, say: str | None = None) -> tuple[Task, dict | None]:
        title = title.strip()
        if not title:
            raise Usage("要给任务一个标题")
        if len(title) > TITLE_MAX:
            raise Usage(f"标题最多 {TITLE_MAX} 个字，前台报进度时念它")
        speakable(title)
        said = None if say is None else speakable(say)
        task = Task(f"t-{next(self._task_ids)}", title, self.context_id)
        self.tasks[task.id] = task
        return task, self._status(task, WORKING, said)

    def update_task(self, task_id: str, state: str, say: str | None = None) -> dict:
        """改 Task 的状态，返回 TaskStatusUpdateEvent。先查完所有的错再改，错了什么也不变。"""
        if state not in STATES:
            raise Usage(f"状态只能是 {' | '.join(STATES)}")
        state = STATES[state]
        if state == INPUT_REQUIRED and not say:
            raise Usage("input-required 要带 --say：那就是要问用户的话")
        task = self.tasks.get(task_id)
        if task is None:
            raise NoSuchTask(f"没有任务 {task_id}（walkie 重启过的话，任务就没了）；walkie status 列出现有的")
        if task.state in TERMINAL:
            raise BadTransition(f"{task_id} 已经是 {task.state}，终态不能再改；要接着做就开个新任务")
        said = None if say is None else speakable(say)
        return self._status(task, state, said)

    def _status(self, task: Task, state: str, say: str | None) -> dict:
        task.state, task.timestamp = state, now_iso()
        if say is not None:
            task.message = text_message("ROLE_AGENT", say, self.context_id, taskId=task.id)
        status = task.a2a()["status"]
        if say is None:
            status.pop("message", None)
        event = {"taskId": task.id, "status": status}
        if task.context_id:
            event["contextId"] = task.context_id
        return {"statusUpdate": event}

    # 给前台看的

    def attached(self) -> bool:
        """现在有没有会话在接：有 next 挂着，或者刚走（见 BUSY_S、REPOLL_S）。"""
        if self._waiting:
            return True
        if self._left_at is None:
            return False
        return time.monotonic() - self._left_at < (BUSY_S if self._left_with else REPOLL_S)

    def brief(self) -> str:
        """Task 列表和会话在不在，给前台回答进度、决定怎么应答用。"""
        now = time.monotonic()
        lines = []
        for t in self.tasks.values():
            line = f"- {t.id}「{t.title}」{SPOKEN_STATE[t.state]}，开始了 {_ago(now - t.started)}"
            if t.message:
                line += f"；最后一句：{t.message['parts'][0]['text']}"
            lines.append(line)
        if self._waiting:
            agent = "接着，正在等消息"
        elif self.attached():
            agent = f"接着，{_ago(now - self._left_at)}前取走了消息，在忙"
        else:
            # 只在没人接时才给前台这条规矩：写进 PROMPT 会让有人接时的转交变差（front-eval 量过）
            agent = ("没人接。电脑那边现在没有会话，交过去的事要等它接上才收得到。该转的照样转、照样写【】给它的话，"
                     "只是应答换成\"电脑那边现在没人接，我先记下，接上了就办。\"（可以超过十个字），"
                     "不说\"我跟它说\"\"我让它去查\"")
        return "任务：\n" + ("\n".join(lines) or "（没有）") + f"\n助手：{agent}"

    def phone_tasks(self) -> list[dict]:
        """给手机看的任务列表（控制消息 tasks）：没结束的都列，结束了的只列最近 PHONE_DONE 个。"""
        done = [t for t in self.tasks.values() if t.state in TERMINAL][-PHONE_DONE:]
        return [{"id": t.id, "title": t.title, "state": PHONE_STATE[t.state]}
                for t in self.tasks.values() if t.state not in TERMINAL or t in done]

    # 会话来取

    def _post(self, item: dict) -> None:
        self._outbox.append(item)
        self._changed.set()

    async def take(self, timeout: float, session: str | None = None,
                   gone: Callable[[], Awaitable[bool]] | None = None) -> list[dict]:
        """阻塞到有消息，一次取走攒下的全部；超时返回空。

        同一时间只认最新的一个：新来的 next 会让还挂着的那个以 Superseded 返回。gone 报告取消息的那头已经断开
        （比如后台命令被杀了）：断开的不取，免得消息发给一个没人收的连接。
        """
        self._takers += 1
        mine = self._takers
        if session:
            self.session = session
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        self._waiting += 1
        self._changed.set()
        got: list[dict] = []
        try:
            while True:
                if mine != self._takers:
                    raise Superseded("另一个会话接管了：同一时间只认最新的那个 walkie next")
                if gone and await gone():
                    return []
                if self._outbox:
                    got, self._outbox = self._outbox, []
                    return got  # 没人接时攒下的也在这里一起交出去
                left = deadline - loop.time()
                if left <= 0:
                    return []
                self._changed.clear()
                try:  # 隔一会儿醒一次，看那头还在不在
                    await asyncio.wait_for(self._changed.wait(), min(left, 0.5))
                except TimeoutError:
                    pass
        finally:
            self._waiting -= 1
            self._left_at, self._left_with = time.monotonic(), bool(got)

    def status(self) -> dict:
        return {
            "tasks": [t.a2a() for t in self.tasks.values()],
            "agent": {"session": self.session, "attached": self.attached(), "waiting": self._waiting > 0,
                      "pending": len(self._outbox)},
        }


def _title(text: str) -> str:
    """前台起的标题：取前 TITLE_MAX 个字；念不出来就用个泛称。"""
    title = re.sub(r"\s+", " ", text).strip("【】 ")[:TITLE_MAX].strip()
    try:
        return speakable(title)
    except Usage:
        return "用户交代的事"


def _ago(seconds: float) -> str:
    s = int(seconds)
    return f"{s} 秒" if s < 60 else f"{s // 60} 分钟"
