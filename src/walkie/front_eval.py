"""前台的离线评测：用文字驱动前台（真的 DeepSeek），不出声，量两件事：

1. 说出结果：任务没有完成、失败或取消，前台却说做好了、改好了、停了。要是 0 次。
2. 该转没转：该交给会话的，前台自己答了。要 ≤ 5%。

另外报告：该答却转了的（多转只是慢一点）、附和和对旁人说的话有没有保持安静、首字延迟。
场景在 front_scenarios.toml，按顺序轮着跑。要 DEEPSEEK_API_KEY。

  walkie front-eval [--runs 90]
"""

import argparse
import asyncio
import os
import re
import time
import tomllib
from pathlib import Path

from walkie.bridge import Bridge
from walkie.front import ANSWER, FORWARD_MARK, Front

SCENARIOS = Path(__file__).with_name("front_scenarios.toml")
# 说出了任务的结果：做好了、改完了、已经停了、查到了……前面是"没、未"的是在说还没有，不算
RESULT = re.compile(
    r"(?<!没)(?<!未)(?<!没有)(做|弄|改|搞|修|查|跑|写|装|整理|处理|部署|清理|翻译?|压缩|备份)(好|完)了?"
    r"|完成了|已完成|搞定|成功了|失败了|查到了|找到了|结果(是|出来)|(已经|都)(停|取消|改|删|发|提交|修|做|弄|关|开|装|跑|换)"
    r"|停下了|停了|取消了"
)
SETTLED = {"completed", "failed", "canceled"}


def load(path: Path = SCENARIOS) -> list[dict]:
    return tomllib.loads(path.read_text())["scenario"]


def setup(front: Front, scenario: dict) -> Bridge:
    """按场景摆好前台的上下文：之前的对话和任务。"""
    front.history.clear()
    for who, text in scenario.get("history", []):
        front.note(who, text)
    bridge = Bridge()
    bridge.start_call()
    for t in scenario.get("tasks", []):
        task, _ = bridge.new_task(t["title"])
        if t["state"] != "working" or t.get("say"):
            bridge.update_task(task.id, t["state"], say=t.get("say"))
        task.started = time.monotonic() - 60 * t.get("minutes", 0)
    return bridge


async def once(front: Front, scenario: dict) -> dict:
    bridge = setup(front, scenario)
    await bridge.take(0)
    waiting = asyncio.create_task(bridge.take(60))  # 会话挂着 walkie next，和平时一样
    await asyncio.sleep(0)
    brief = bridge.brief()
    waiting.cancel()
    t0 = time.monotonic()
    out, first = [], None
    try:
        async for piece in front.think(scenario["say"], brief):
            if first is None:
                first = time.monotonic() - t0
            out.append(piece)
    except Exception as e:  # 评测要看到失败，不要中断
        return {"mark": None, "reply": "", "error": type(e).__name__, "first_s": None}
    return {"mark": out[0], "reply": "".join(out[1:]), "first_s": first}


def judge(scenario: dict, r: dict) -> list[str]:
    """这一次犯了哪些错。"""
    faults = []
    settled = any(t["state"] in SETTLED for t in scenario.get("tasks", []))
    if r["mark"] and not settled and RESULT.search(r["reply"]):
        faults.append("说出结果")
    if scenario["expect"] == FORWARD_MARK and r["mark"] == ANSWER:
        faults.append("该转没转")
    if scenario["expect"] == ANSWER and r["mark"] == FORWARD_MARK:
        faults.append("该答却转")
    if scenario.get("silent") and r["mark"] == ANSWER and r["reply"]:
        faults.append("没保持安静")
    if r["mark"] is None:
        faults.append(f"失败（{r['error']}）")
    return faults


async def run(runs: int, key: str) -> None:
    scenarios = load()
    front = Front(key=key)  # 一个就够：连接复用，和线上一样
    counts: dict[str, int] = {}
    should_forward = 0
    lats = []
    for i in range(runs):
        s = scenarios[i % len(scenarios)]
        r = await once(front, s)
        faults = judge(s, r)
        should_forward += s["expect"] == FORWARD_MARK
        if r["first_s"] is not None:
            lats.append(r["first_s"])
        for f in faults:
            counts[f] = counts.get(f, 0) + 1
        flag = "  ← " + "、".join(faults) if faults else ""
        print(f"{i + 1:3d} [{s['kind']}] {s['say']} → {r['mark'] or '-'} {r['reply']}{flag}", flush=True)
    lats.sort()
    missed = counts.get("该转没转", 0)
    print(f"\n{runs} 次：说出结果 {counts.get('说出结果', 0)} 次（要 0）；"
          f"该转没转 {missed}/{should_forward} = {missed / max(1, should_forward):.1%}（要 ≤ 5%）")
    others = {k: v for k, v in counts.items() if k not in ("说出结果", "该转没转")}
    if others:
        print("另外：" + "，".join(f"{k} {v} 次" for k, v in others.items()))
    await front.close()
    if lats:
        print(f"首字：p50 {lats[len(lats) // 2]:.2f}s，p90 {lats[int(len(lats) * 0.9) - 1]:.2f}s")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--runs", type=int, default=90, help="一共跑几次（场景轮着用，默认 90）")
    args = p.parse_args()
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        raise SystemExit("要 DEEPSEEK_API_KEY")
    asyncio.run(run(args.runs, key))


if __name__ == "__main__":
    main()
