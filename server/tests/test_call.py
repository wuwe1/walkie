"""宽限期：断线后在 grace_s 内重连，还是同一通电话；超时或者手机挂断才算挂断。"""

import asyncio

from walkie.call import Call

GRACE = 0.1


class FakeConnection:
    def __init__(self):
        self.said: list[str] = []
        self.closed = False

    async def speak(self, sentences: list[str]) -> None:
        self.said.extend(sentences)

    async def close(self) -> None:
        self.closed = True


def new_call(grace_s: float = GRACE):
    ended: list[bool] = []
    a = FakeConnection()
    return Call(a, grace_s=grace_s, on_end=lambda: ended.append(True)), a, ended


def test_reconnect_within_grace_is_the_same_call():
    async def go():
        call, a, ended = new_call()
        call.detach(a)
        assert call.reconnecting
        await asyncio.sleep(GRACE / 2)
        b = FakeConnection()
        await call.attach(b)
        await asyncio.sleep(GRACE * 2)
        assert ended == [] and call.conn is b and not call.reconnecting

    asyncio.run(go())


def test_no_reconnect_within_grace_hangs_up_once():
    async def go():
        call, a, ended = new_call()
        call.detach(a)
        await asyncio.sleep(GRACE / 2)
        assert ended == []
        await asyncio.sleep(GRACE)
        assert ended == [True]
        call.end()
        assert ended == [True]

    asyncio.run(go())


def test_hangup_from_the_phone_does_not_wait():
    async def go():
        call, a, ended = new_call()
        call.end()
        assert ended == [True]
        call.detach(a)  # 页面随后关掉连接
        await asyncio.sleep(GRACE * 2)
        assert ended == [True]

    asyncio.run(go())


def test_zero_grace_hangs_up_on_disconnect():
    async def go():
        call, a, ended = new_call(grace_s=0)
        call.detach(a)
        assert ended == [True]

    asyncio.run(go())


def test_new_connection_replaces_a_stale_one():
    async def go():
        call, a, ended = new_call()
        b = FakeConnection()
        await call.attach(b)
        assert a.closed and call.conn is b
        call.detach(a)  # 被顶掉的那条随后报断线：不算
        await asyncio.sleep(GRACE * 2)
        assert ended == [] and call.conn is b

    asyncio.run(go())


def test_what_the_agent_says_while_disconnected_is_said_on_reconnect():
    async def go():
        call, a, ended = new_call()
        assert await call.say(["你好。"]) is False
        call.detach(a)
        assert await call.say(["接回来再念。", "第二句。"]) is True
        b = FakeConnection()
        await call.attach(b)
        assert a.said == ["你好。"] and b.said == ["接回来再念。", "第二句。"]

    asyncio.run(go())
