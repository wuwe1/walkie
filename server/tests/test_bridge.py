"""桥：A2A 子集的形状、Task 状态机、硬闸、next 的取法。"""

import asyncio

import pytest

from walkie.bridge import BadTransition, Bridge, Dispatch, NoSuchTask, Superseded, Usage, speakable
from walkie.floor import Utterance, sentences


@pytest.mark.parametrize("text", ["看 `main.py`", "```\nls\n```", "见 https://example.com", "打开 www.example.com"])
def test_unspeakable_text_is_refused_with_a_hint(text):
    with pytest.raises(Usage, match="口语") as e:
        speakable(text)
    assert e.value.exit == 2


def test_plain_speech_passes():
    assert speakable("看了，端口是 22 和 443。") == "看了，端口是 22 和 443。"


def test_sentences_keep_every_character():
    text = "好。 我看看！\n\n然后呢"
    got = sentences(text, Utterance())
    assert "".join(s.text for s in got) == text
    assert [s.offset for s in got] == [0, 2, 2 + len(" 我看看！\n\n")]


def bridge_in_call() -> Bridge:
    b = Bridge()
    b.start_call()
    return b


def test_task_lifecycle_and_exit_codes():
    b = bridge_in_call()
    task, event = b.new_task("改配置")
    assert task.a2a()["status"]["state"] == "TASK_STATE_WORKING"
    assert task.a2a()["metadata"] == {"walkie/title": "改配置"}
    assert event["statusUpdate"]["taskId"] == task.id and "message" not in event["statusUpdate"]["status"]
    with pytest.raises(Usage):
        b.update_task(task.id, "input-required")  # 要问的话呢
    with pytest.raises(Usage):
        b.update_task(task.id, "done")
    ev = b.update_task(task.id, "input-required", say="用 A 还是 B？")["statusUpdate"]
    assert ev["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    assert ev["status"]["message"]["role"] == "ROLE_AGENT" and ev["status"]["message"]["taskId"] == task.id
    b.update_task(task.id, "working")
    b.update_task(task.id, "completed", say="改好了。")
    with pytest.raises(BadTransition) as e:
        b.update_task(task.id, "working")
    assert e.value.exit == 3
    with pytest.raises(NoSuchTask) as e:
        b.update_task("t-99", "working")
    assert e.value.exit == 4


def test_title_is_short_and_speakable():
    b = bridge_in_call()
    b.new_task("把登录页的按钮全部改成绿色")  # 13 字
    with pytest.raises(Usage):
        b.new_task("把登录页和注册页的按钮全部改成绿色的")  # 18 字
    with pytest.raises(Usage):
        b.new_task("`fix`")


def test_the_session_can_speak_after_the_call_ended():
    """挂断了也收下会话的话（留到下次接通先说，见 server），只是不带 contextId。"""
    b = Bridge()
    task, _ = b.new_task("改配置")
    ev = b.update_task(task.id, "completed", say="好了。")["statusUpdate"]
    assert ev["status"]["message"]["parts"] == [{"text": "好了。"}] and "contextId" not in ev["status"]["message"]
    assert "contextId" not in b.agent_message("你好。")
    with pytest.raises(Usage):
        b.agent_message("看 `x`")  # 硬闸照旧


def test_a_dispatch_opens_a_task_carrying_the_request():
    async def go():
        b = bridge_in_call()
        await b.take(0)
        front = {"handled": "dispatched", "reply": "好，我让它去查。"}
        task = b.dispatch(Dispatch("查明天上海天气", "用户想知道明天上海会不会下雨。"), front)
        [event] = await b.take(0)
        t = event["task"]
        assert t["id"] == task.id and t["contextId"] == b.context_id
        assert t["status"]["state"] == "TASK_STATE_WORKING" and t["metadata"] == {"walkie/title": "查明天上海天气"}
        [m] = t["history"]
        assert m["role"] == "ROLE_USER" and m["taskId"] == task.id
        assert m["parts"] == [{"text": "用户想知道明天上海会不会下雨。"}] and m["metadata"] == {"walkie/front": front}

    asyncio.run(go())


def test_a_dispatch_to_an_open_task_is_a_message_on_it():
    async def go():
        b = bridge_in_call()
        task, _ = b.new_task("部署预发")
        await b.take(0)
        assert b.dispatch(Dispatch(task.id, "用户说部署前先跑数据库迁移。"), {"handled": "dispatched"}) is task
        [event] = await b.take(0)
        assert event["message"]["taskId"] == task.id and event["message"]["role"] == "ROLE_USER"
        assert task.a2a()["history"] == [event["message"]]

    asyncio.run(go())


def test_a_dispatch_to_a_finished_or_unknown_task_opens_a_new_one():
    b = bridge_in_call()
    done, _ = b.new_task("改样式")
    b.update_task(done.id, "completed")
    again = b.dispatch(Dispatch(done.id, "用户想再改深一点。"), {})
    assert again is not done and again.title == "改样式" and again.state == "TASK_STATE_WORKING"
    ghost = b.dispatch(Dispatch("t-99", "用户要把日志整理成表格发给他看一下。"), {})
    assert ghost.id != "t-99" and ghost.title == "用户要把日志整理成表格发给他看一下"[:16]


def test_front_titles_are_cut_to_length_and_kept_speakable():
    b = bridge_in_call()
    long = b.dispatch(Dispatch("把登录页和注册页的按钮全部改成绿色的", "x"), {})
    assert len(long.title) == 16
    assert b.dispatch(Dispatch("看 `main.py`", "x"), {}).title == "用户交代的事"


def test_hangup_returns_the_call_and_the_summary_follows():
    async def go():
        b = bridge_in_call()
        ctx = b.context_id
        await b.take(0)
        assert b.end_call() == ctx and b.context_id is None
        b.summary(ctx, "聊了天气。")
        got = await b.take(0)
        assert got == [{"call": {"contextId": ctx, "state": "ended"}}, {"summary": {"contextId": ctx, "text": "聊了天气。"}}]

    asyncio.run(go())


def test_the_answer_to_the_only_open_question_carries_its_task_id():
    async def go():
        b = bridge_in_call()
        t1, _ = b.new_task("一")
        t2, _ = b.new_task("二")
        b.update_task(t1.id, "input-required", say="用 A 还是 B？")
        assert b.user_message("用 A", {"handled": "none"})["taskId"] == t1.id
        b.update_task(t2.id, "input-required", say="要不要备份？")
        assert "taskId" not in b.user_message("要", {"handled": "none"})  # 两个都在问：会话自己对上

    asyncio.run(go())


def test_next_takes_everything_and_a_new_one_supersedes_the_old():
    async def go():
        b = Bridge()
        assert await b.take(0.05) == []
        b.start_call()
        m = b.user_message("喂", {"handled": "answered", "reply": "在。"})
        got = await b.take(1)
        assert [list(e) for e in got] == [["call"], ["message"]]
        assert got[1] == {"message": m}
        assert m["role"] == "ROLE_USER" and m["parts"] == [{"text": "喂"}] and m["contextId"] == b.context_id
        old = asyncio.create_task(b.take(5))
        await asyncio.sleep(0.05)
        new = asyncio.create_task(b.take(5, session="s2"))
        with pytest.raises(Superseded) as e:
            await asyncio.wait_for(old, 1)
        assert e.value.exit == 6
        b.end_call()
        assert (await asyncio.wait_for(new, 1))[0]["call"]["state"] == "ended"
        assert b.status()["agent"]["session"] == "s2"

    asyncio.run(go())


def test_a_waiter_whose_caller_is_gone_takes_nothing():
    async def go():
        b = Bridge()
        gone = False

        async def is_gone():
            return gone

        waiter = asyncio.create_task(b.take(5, gone=is_gone))
        await asyncio.sleep(0.05)
        gone = True
        assert await asyncio.wait_for(waiter, 1.5) == []
        b.start_call()
        assert (await b.take(1))[0]["call"]["state"] == "connected"  # 消息还在，留给下一个

    asyncio.run(go())


def test_brief_tells_the_front_task_states_and_whether_the_session_is_there():
    b = bridge_in_call()
    task, _ = b.new_task("整理日志")
    b.update_task(task.id, "working", say="一半了。")
    brief = b.brief()
    assert "「整理日志」进行中" in brief and "最后一句：一半了。" in brief and "助手：没人接" in brief


def test_attached_means_a_next_is_waiting_or_just_left(monkeypatch):
    """#17：有 next 挂着算接着；取走了消息的在忙，BUSY_S 内还算；空手走的，REPOLL_S 内不再来就是没人接。"""
    import walkie.bridge as bridge

    monkeypatch.setattr(bridge, "REPOLL_S", 0.1)
    monkeypatch.setattr(bridge, "BUSY_S", 0.3)

    async def go():
        b = Bridge()
        assert not b.attached() and b.status()["agent"]["attached"] is False
        waiter = asyncio.create_task(b.take(5))
        await asyncio.sleep(0.05)
        assert b.attached() and "助手：接着，正在等消息" in b.brief()
        b.start_call()
        await waiter
        assert b.attached() and "在忙" in b.brief()  # 取走了消息
        await asyncio.sleep(0.15)
        assert b.attached()
        await asyncio.sleep(0.2)
        assert not b.attached() and "助手：没人接" in b.brief()
        await b.take(0.01)  # 空手走的
        assert b.attached()
        await asyncio.sleep(0.15)
        assert not b.attached()

    asyncio.run(go())


def test_what_was_dispatched_with_nobody_attached_is_delivered_when_a_session_comes():
    async def go():
        b = bridge_in_call()
        assert not b.attached()
        task = b.dispatch(Dispatch("查天气", "用户想知道明天会不会下雨。"), {"handled": "dispatched"})
        b.dispatch(Dispatch(task.id, "用户补充：是上海。"), {"handled": "dispatched"})
        got = await b.take(1)
        assert [list(e) for e in got] == [["call"], ["task"], ["message"]]
        assert got[1]["task"]["id"] == task.id and got[2]["message"]["taskId"] == task.id

    asyncio.run(go())


def test_the_phone_sees_open_tasks_and_the_last_few_finished():
    b = bridge_in_call()
    for i in range(6):
        b.new_task(f"任务{i}")
    for i in (1, 2, 3, 4, 5):
        b.update_task(f"t-{i}", "completed" if i != 4 else "canceled")
    assert b.phone_tasks() == [
        {"id": "t-3", "title": "任务2", "state": "completed"},
        {"id": "t-4", "title": "任务3", "state": "canceled"},
        {"id": "t-5", "title": "任务4", "state": "completed"},
        {"id": "t-6", "title": "任务5", "state": "working"},
    ]
