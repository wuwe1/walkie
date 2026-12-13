"""bench 的量法：第一声按 1x 播放算，不按到达时间算。"""

import numpy as np

from walkie.bench import first_sound, lead

R = 16000


def chunk(seconds: float, loud: bool = False) -> np.ndarray:
    return np.full(int(seconds * R), 1000 if loud else 0, dtype=np.int16)


def test_first_sound_counts_from_the_first_frame_at_1x():
    # 说完 1s 后第一帧到；它的前 0.5s 是静音，所以第一声在 1.5s，哪怕有声音的那块早早就到了
    frames = [(11.0, chunk(0.5), R), (11.01, chunk(0.2, loud=True), R)]
    assert first_sound(frames, said_at=10.0) == (1.0, 1.5)


def test_no_reply_or_only_silence():
    assert first_sound([], said_at=0.0) == (None, None)
    assert first_sound([(1.0, chunk(0.2), R)], said_at=0.0) == (1.0, None)


def test_lead_is_how_far_audio_runs_ahead_of_real_time():
    burst = [(0.0, chunk(0.2), R), (0.0, chunk(0.2), R), (0.0, chunk(0.2), R)]
    assert lead(burst) == 0.4
    real_time = [(0.0, chunk(0.2), R), (0.2, chunk(0.2), R), (0.4, chunk(0.2), R)]
    assert lead(real_time) == 0.0
    assert lead([]) == 0.0


def test_check_pairs_what_was_said_with_the_front_and_the_session():
    from walkie.bench import REPLY, check
    from walkie.front import FILLER

    heard = [{"metadata": {"walkie/front": {"handled": "acked", "reply": "好，我让它看看。"}}}]
    page = [{"heard": "问"}, {"say": FILLER}, {"say": "好，我让它看看。"}, {"say": REPLY}]
    assert check(heard, page, 1) == []
    assert check(heard, page[:-1], 1) != []  # 会话的话没念
    assert check(heard, page, 2) != []  # 少了一句
