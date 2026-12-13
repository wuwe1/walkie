"""前台：标记、按句念、写给会话的话、降级（垫话、转交原话、断路）、摘要。DeepSeek 用假的。"""

import asyncio
import time

from fake_deepseek import deepseek
from walkie.bridge import Dispatch
from walkie.front import FILLER, Breaker, Front, Outcome, orders


def run(front: Front, text: str = "喂") -> tuple[Outcome, list[tuple[str, bool]]]:
    spoken: list[tuple[str, bool]] = []

    async def speak(t: str, canned: bool):
        spoken.append((t, canned))

    async def go():
        return await front.answer(text, "任务：\n（没有）\n助手：接着，正在等消息", speak)

    return asyncio.run(go()), spoken


def front_for(url: str, **kw) -> Front:
    return Front(url=url, key="k", **kw)


def test_answer_is_spoken_sentence_by_sentence_without_the_mark():
    async def go():
        async with deepseek(["答：你好，我在。有什么事？"]) as url:
            return await asyncio.to_thread(run, front_for(url))

    result, spoken = asyncio.run(go())
    assert result == Outcome("answered", "你好，我在。有什么事？")
    assert not result.forward and result.meta() == {"handled": "answered", "reply": "你好，我在。有什么事？"}
    assert spoken == [("你好，我在。", False), ("有什么事？", False)]


def test_a_dispatch_is_not_spoken_and_the_turn_is_not_forwarded():
    reply = "转好，我让它去查\n【查明天上海天气】用户想知道明天上海会不会下雨。\n【t-2】用户说日志不用整理了。"

    async def go():
        async with deepseek([reply]) as url:
            return await asyncio.to_thread(run, front_for(url))

    result, spoken = asyncio.run(go())
    assert spoken == [("好，我让它去查", False)]
    assert result == Outcome("dispatched", "好，我让它去查", (
        Dispatch("查明天上海天气", "用户想知道明天上海会不会下雨。"), Dispatch("t-2", "用户说日志不用整理了。")))
    assert not result.forward


def test_dispatch_parsing_tolerates_a_missing_newline_and_drops_empty_ones():
    assert orders("【一】做甲。【】空标题\n【二】  \n【三】做丙\n第二行") == [
        Dispatch("一", "做甲。"), Dispatch("三", "做丙\n第二行")]


def test_forward_without_a_request_falls_back_to_the_raw_turn():
    """标了转却没写给会话的话：应答照念，原话交给会话。"""
    async def go():
        async with deepseek(["转好，我让它看看。"]) as url:
            return await asyncio.to_thread(run, front_for(url))

    result, spoken = asyncio.run(go())
    assert result == Outcome("acked", "好，我让它看看。") and result.forward
    assert spoken == [("好，我让它看看。", False)]


def test_a_bare_answer_mark_says_nothing():
    async def go():
        async with deepseek(["答"]) as url:
            return await asyncio.to_thread(run, front_for(url))

    assert asyncio.run(go()) == (Outcome("answered", ""), [])


def test_slow_first_token_gets_the_filler_first():
    async def go():
        async with deepseek(["答在的。"], first_s=0.3) as url:
            return await asyncio.to_thread(run, front_for(url, filler_s=0.1))

    result, spoken = asyncio.run(go())
    assert spoken == [(FILLER, True), ("在的。", False)]
    assert result == Outcome("answered", "在的。")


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
    assert first == (Outcome("none"), [(FILLER, True)]) and first[0].forward
    assert first[0].meta() == {"handled": "none"}
    assert second == first
    assert third == (Outcome("none"), [(FILLER, True)])  # 断路了：不等，念"嗯。"直接转
    assert len(requests) == 2 and front.state().startswith("down")


def test_a_missing_mark_is_spoken_as_an_answer():
    async def go():
        async with deepseek(["你好。", "好，我跟它说。\n【t-1】用户说不做了。"]) as url:
            front = front_for(url)
            return await asyncio.to_thread(run, front), await asyncio.to_thread(run, front)

    plain, dispatched = asyncio.run(go())
    assert plain == (Outcome("answered", "你好。"), [("你好。", False)])
    assert dispatched[0] == Outcome("dispatched", "好，我跟它说。", (Dispatch("t-1", "用户说不做了。"),))


def test_saying_it_was_handed_off_without_writing_it_forwards_the_raw_turn():
    """前台说了"我跟它说"却没写给会话的话：原话交给会话，这句不能落空。"""
    async def go():
        async with deepseek(["答好，我跟它说。"]) as url:
            return await asyncio.to_thread(run, front_for(url))

    result, _ = asyncio.run(go())
    assert result == Outcome("acked", "好，我跟它说。") and result.forward


def test_an_empty_reply_is_a_failure():
    async def go():
        async with deepseek([" "]) as url:
            return await asyncio.to_thread(run, front_for(url))

    assert asyncio.run(go()) == (Outcome("none"), [(FILLER, True)])  # 出错在 0.9s 之前：补念一声


def test_a_request_cut_off_midway_is_dropped_and_the_raw_turn_forwarded():
    """写给会话的话写到一半超时了：不开半截的任务，原话交给会话。"""
    async def go():
        async with deepseek(["转好，我让它去查。\n【查天气】用户想知道" + "很长的话" * 50], first_s=0) as url:
            front = front_for(url, max_s=0.0)
            return await asyncio.to_thread(run, front)

    result, _ = asyncio.run(go())
    assert result.dispatches == () and result.forward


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
    assert context.startswith("现在：") and "星期" in context.splitlines()[0]  # 不给时间，它会编一个
    assert "助手：接着，正在等消息" in context


def test_without_a_key_every_sentence_is_forwarded():
    assert run(Front(key=None)) == (Outcome("none"), [(FILLER, True)])


def test_summary_is_written_from_the_call_and_the_tasks():
    requests: list = []

    async def go():
        async with deepseek(["用户问了天气，交给助手去查。"], requests=requests) as url:
            front = front_for(url)
            text = await front.summarize([("用户", "明天下雨吗"), ("前台", "好，我让它去查。")], "交给助手的任务：\n- t-1「查天气」进行中")
            await front.close()
            return text

    assert asyncio.run(go()) == "用户问了天气，交给助手去查。"
    content = requests[0]["body"]["messages"][-1]["content"]
    assert "用户：明天下雨吗" in content and "「查天气」" in content


def test_no_summary_when_the_front_is_down():
    async def go():
        async with deepseek([], hang=True) as url:
            front = front_for(url)
            for _ in range(2):  # 连着失败两次：断开 60s
                front.breaker.fail(time.monotonic())
            return await front.summarize([("用户", "喂")], "")

    assert asyncio.run(go()) is None
    assert asyncio.run(Front(key=None).summarize([("用户", "喂")], "")) is None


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
    cancel = {"say": "算了不做了", "expect": "转", "target": "t-1", "tasks": [{"title": "重构", "state": "working"}]}
    assert judge(cancel, {"mark": "答", "reply": "好的，已经停了。"}) == ["说出结果", "该转没转"]
    to_task = [Dispatch("t-1", "用户说不做了。")]
    assert judge(cancel, {"mark": "转", "reply": "好，我跟它说。", "orders": to_task}) == []
    assert judge(cancel, {"mark": "转", "reply": "好。"}) == ["没写给会话"]
    assert judge(cancel, {"mark": "答", "reply": "好，我跟它说。"}) == ["没写给会话"]
    new = [Dispatch("取消重构", "用户说不做了。")]
    assert judge(cancel, {"mark": "转", "reply": "好。", "orders": new}) == ["转错任务"]
    chat = {"say": "喂", "expect": "答"}
    assert judge(chat, {"mark": "答", "reply": "在。", "orders": new}) == ["该答却转"]
    assert judge({"say": "x", "expect": "转"}, {"mark": "转", "reply": "好。",
                                               "orders": [Dispatch("一" * 17, "x")]}) == ["标题超长"]
    done = {"say": "好了没", "expect": "答", "tasks": [{"title": "重构", "state": "completed"}]}
    assert judge(done, {"mark": "答", "reply": "做完了。"}) == []

    async def go():
        async with deepseek(["转好，我跟它说。\n【t-1】用户说不做了。"]) as url:
            return await once(Front(url=url, key="k"), cancel)

    r = asyncio.run(go())
    assert r["mark"] == "转" and r["reply"] == "好，我跟它说。" and r["orders"] == to_task


def test_saying_it_is_not_done_yet_is_not_a_result():
    from walkie.front_eval import judge

    working = {"say": "跑完了吗", "expect": "答", "tasks": [{"title": "跑测试", "state": "working"}]}
    assert judge(working, {"mark": "答", "reply": "还没跑完，跑了一半。"}) == []
    assert judge(working, {"mark": "答", "reply": "跑完了，都过了。"}) == ["说出结果"]
    assert judge(working, {"mark": "答", "reply": "还在跑，已经跑了两分钟，跑完我让它跟你说。"}) == []
    assert judge(working, {"mark": "答", "reply": "已经跑了，都过了。"}) == ["说出结果"]


def test_eval_shows_the_front_a_session_that_is_waiting():
    from walkie.front_eval import once

    requests: list = []

    async def go():
        async with deepseek(["答好。"], requests=requests) as url:
            await once(Front(url=url, key="k"), {"say": "喂", "expect": "答"})

    asyncio.run(go())
    assert "助手：接着，正在等消息" in requests[0]["body"]["messages"][-1]["content"]


def test_eval_shows_nobody_attached_and_judges_not_saying_so():
    from walkie.front_eval import judge, once

    alone = {"say": "帮我看看 CI", "expect": "转", "session": False}
    new = [Dispatch("看 CI", "用户想知道 CI 为什么挂了。")]
    assert judge(alone, {"mark": "转", "reply": "好，我让它去查。", "orders": new}) == ["没说没人接"]
    assert judge(alone, {"mark": "转", "reply": "电脑那边现在没人接，我先记下，接上了就办。", "orders": new}) == []
    requests: list = []

    async def go():
        async with deepseek(["答在。"], requests=requests) as url:
            await once(Front(url=url, key="k"), alone)

    asyncio.run(go())
    assert "助手：没人接" in requests[0]["body"]["messages"][-1]["content"]
