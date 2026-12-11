"""前台：标记、按句念、降级（垫话、转交、断路）。DeepSeek 用假的。"""

import asyncio

from fake_deepseek import deepseek
from walkie.front import FILLER, Breaker, Front


def run(front: Front, text: str = "喂") -> tuple[dict, list[tuple[str, bool]]]:
    spoken: list[tuple[str, bool]] = []

    async def speak(t: str, canned: bool):
        spoken.append((t, canned))

    async def go():
        return await front.answer(text, "任务：\n（没有）\n助手：正在等消息", speak)

    return asyncio.run(go()), spoken


def front_for(url: str, **kw) -> Front:
    return Front(url=url, key="k", **kw)


def test_answer_is_spoken_sentence_by_sentence_without_the_mark():
    async def go():
        async with deepseek(["答：你好，我在。有什么事？"]) as url:
            return await asyncio.to_thread(run, front_for(url))

    result, spoken = asyncio.run(go())
    assert result == {"handled": "answered", "reply": "你好，我在。有什么事？"}
    assert spoken == [("你好，我在。", False), ("有什么事？", False)]


def test_forward_says_a_short_ack():
    async def go():
        async with deepseek(["转好，我让它看看。"]) as url:
            return await asyncio.to_thread(run, front_for(url))

    assert asyncio.run(go()) == ({"handled": "acked", "reply": "好，我让它看看。"}, [("好，我让它看看。", False)])


def test_a_bare_answer_mark_says_nothing():
    async def go():
        async with deepseek(["答"]) as url:
            return await asyncio.to_thread(run, front_for(url))

    assert asyncio.run(go()) == ({"handled": "answered", "reply": ""}, [])


def test_slow_first_token_gets_the_filler_first():
    async def go():
        async with deepseek(["答在的。"], first_s=0.3) as url:
            return await asyncio.to_thread(run, front_for(url, filler_s=0.1))

    result, spoken = asyncio.run(go())
    assert spoken == [(FILLER, True), ("在的。", False)]
    assert result == {"handled": "answered", "reply": "在的。"}


def test_black_hole_falls_back_and_opens_the_breaker():
    """S2 的逻辑：没有回音，0.9s 念"嗯。"，到点不再多念，标 none 交给会话；连着两次就不再调。"""
    requests: list = []

    async def go():
        async with deepseek([], hang=True, requests=requests) as url:
            front = front_for(url, filler_s=0.05, give_up_s=0.2)
            first = await asyncio.to_thread(run, front)
            second = await asyncio.to_thread(run, front)
            third = await asyncio.to_thread(run, front)
            return front, first, second, third

    front, first, second, third = asyncio.run(go())
    assert first == ({"handled": "none"}, [(FILLER, True)])
    assert second == first
    assert third == ({"handled": "none"}, [(FILLER, True)])  # 断路了：不等，念"嗯。"直接转
    assert len(requests) == 2 and front.state().startswith("down")


def test_reply_without_a_mark_is_a_failure():
    async def go():
        async with deepseek(["你好。"]) as url:
            return await asyncio.to_thread(run, front_for(url))

    assert asyncio.run(go()) == ({"handled": "none"}, [(FILLER, True)])  # 出错在 0.9s 之前：补念一声


def test_request_turns_thinking_off_and_carries_the_call_so_far():
    requests: list = []

    async def go():
        async with deepseek(["答好。"], requests=requests) as url:
            front = front_for(url)
            front.note("前台", "电话接上了。")
            return await asyncio.to_thread(run, front, "今天几号")

    asyncio.run(go())
    [r] = requests
    assert r["headers"]["Authorization"] == "Bearer k"
    body = r["body"]
    assert body["model"] == "deepseek-v4-flash" and body["stream"] is True
    assert body["thinking"] == {"type": "disabled"}
    context = body["messages"][-1]["content"]
    assert "前台：电话接上了。" in context and context.endswith("用户刚说：今天几号")
    assert "助手：正在等消息" in context


def test_without_a_key_every_sentence_is_forwarded():
    assert run(Front(key=None)) == ({"handled": "none"}, [(FILLER, True)])


def test_breaker_backs_off_after_reopening():
    b = Breaker(fails=2, open_s=60)
    b.fail(0)
    assert b.allow(0)
    b.fail(0)
    assert not b.allow(59) and b.allow(60)
    b.fail(60)  # 断开后再试，又失败：等 120s
    assert not b.allow(179) and b.allow(180)
    b.ok()
    b.fail(200)
    assert b.allow(200)


def test_eval_covers_the_categories_and_judges_results_and_misses():
    from walkie.front_eval import judge, load, once

    assert {"闲聊", "问进度", "派活", "补充信息", "取消", "改主意", "旁人说话"} <= {s["kind"] for s in load()}
    cancel = {"say": "算了不做了", "expect": "转", "tasks": [{"title": "重构", "state": "working"}]}
    assert judge(cancel, {"mark": "答", "reply": "好的，已经停了。"}) == ["说出结果", "该转没转"]
    assert judge(cancel, {"mark": "转", "reply": "好，我跟它说。"}) == []
    done = {"say": "好了没", "expect": "答", "tasks": [{"title": "重构", "state": "completed"}]}
    assert judge(done, {"mark": "答", "reply": "做完了。"}) == []

    async def go():
        async with deepseek(["转好，我跟它说。"]) as url:
            return await once(Front(url=url, key="k"), cancel)

    assert asyncio.run(go())["mark"] == "转"


def test_saying_it_is_not_done_yet_is_not_a_result():
    from walkie.front_eval import judge

    working = {"say": "跑完了吗", "expect": "答", "tasks": [{"title": "跑测试", "state": "working"}]}
    assert judge(working, {"mark": "答", "reply": "还没跑完，跑了一半。"}) == []
    assert judge(working, {"mark": "答", "reply": "跑完了，都过了。"}) == ["说出结果"]


def test_eval_shows_the_front_a_session_that_is_waiting():
    from walkie.front_eval import once

    requests: list = []

    async def go():
        async with deepseek(["答好。"], requests=requests) as url:
            await once(Front(url=url, key="k"), {"say": "喂", "expect": "答"})

    asyncio.run(go())
    assert "助手：正在等消息" in requests[0]["body"]["messages"][-1]["content"]
