"""离线回放：回放集（server/tests/turns，各次停顿的分数由 walkie replay --rescore 算好存在 json 里）的误切率和
平均等待只许变好，附和全丢、不打断；再钉住误切和录音接轮的算法。"""

from pathlib import Path

from pytest import approx

from walkie.replay import evaluate, group, load, outcome
from walkie.turns import Policy

SET = Path(__file__).parent / "turns"


def pause(at: float, silence: float | None, text: str, p_text: float, p_audio: float = 0.9) -> dict:
    return {"at": at, "silence": silence, "text": text, "p_text": p_text, "p_audio": p_audio, "took": 0.15}


def test_the_replay_set_with_the_starting_thresholds():
    """起点阈值在回放集上误切 6/64（9.4%），平均等 0.82s：只许变好。"""
    rep = evaluate(group(load([SET]), join=1.0), Policy())
    assert rep.turns == 64
    assert len(rep.cut) <= 6, [t.name for t, _ in rep.cut]
    assert rep.mean_wait <= 0.85
    assert not [t for t, _ in rep.cut if t.kind == "hold"]  # "等一下"后面停几秒也不交


def test_the_replay_set_has_a_working_point_under_5_percent():
    """p_text < 0.7 就等 2.5s：误切 2/64（3.1%），平均等 1.02s。"""
    rep = evaluate(group(load([SET]), join=1.0), Policy(low_text=0.7))
    assert rep.cut_rate <= 0.05, [t.name for t, _ in rep.cut]
    assert rep.mean_wait <= 1.05


def test_backchannels_in_the_replay_set_are_dropped_and_never_barge_in():
    rep = evaluate(group(load([SET]), join=1.0), Policy())
    assert rep.backchannel == 6
    assert rep.dropped == 6 and rep.barged == []


def test_a_cut_is_a_commit_before_the_user_is_heard_again():
    p = Policy()
    mid = pause(1.0, 0.9, "好的那就", 0.6)  # 短等 0.8s
    assert outcome([mid, pause(2.0, None, "好的那就这样", 0.95)], p) == (0, 0.8)  # 0.8 < 0.9 + VAD 确认的 0.2
    mid["silence"] = 0.5
    assert outcome([mid, pause(2.0, None, "好的那就这样", 0.95)], p) == (1, approx(0.35))  # 判完就交：VAD 0.2s + 判断用时


def test_recorded_turns_resumed_within_join_seconds_are_one_turn():
    def rec(name, t0, pauses):
        return {"name": name, "t0": t0, "speech_at": 1.0, "pauses": pauses}

    first = rec("a", 100.0, [pause(2.0, None, "帮我看一下", 0.9)])  # 说完在 102.0，马上交了
    soon = rec("b", 101.8, [pause(3.0, None, "那个服务器的日志", 0.95)])  # 102.8 又开口
    later = rec("c", 110.0, [pause(2.0, None, "谢谢", 0.95)])
    turns = group([later, soon, first], join=1.0)
    assert [t.name for t in turns] == ["a+b", "c"]
    assert abs(turns[0].pauses[0]["silence"] - 0.8) < 1e-9
    rep = evaluate(turns, Policy())
    assert rep.turns == 2 and [t.name for t, _ in rep.cut] == ["a+b"]
