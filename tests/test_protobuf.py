"""通话页手写的 protobuf 和 Pipecat 的定义对得上：Pipecat 改了字段号或帧的处理，这里先红。"""

import asyncio
import json
from pathlib import Path

import pipecat.frames.protobufs.frames_pb2 as pb
from pipecat.frames.frames import (
    InputAudioRawFrame,
    InputTransportMessageFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    OutputTransportMessageUrgentFrame,
)
from pipecat.serializers.protobuf import ProtobufFrameSerializer

from walkie.transport import PhoneSerializer

V = json.loads((Path(__file__).parent / "protobuf_vectors.json").read_text())


def pcm(samples: list[int]) -> bytes:
    return b"".join(x.to_bytes(2, "little", signed=True) for x in samples)


def test_field_numbers_match_pipecat():
    frame = pb.Frame.DESCRIPTOR.fields_by_name
    audio = pb.AudioRawFrame.DESCRIPTOR.fields_by_name
    assert V["fields"] == {
        "frameAudio": frame["audio"].number,
        "frameMessage": frame["message"].number,
        "frameInterruption": frame["interruption"].number,
        "audioData": audio["audio"].number,
        "audioSampleRate": audio["sample_rate"].number,
        "audioChannels": audio["num_channels"].number,
        "messageData": pb.MessageFrame.DESCRIPTOR.fields_by_name["data"].number,
    }


def test_server_reads_what_the_page_sends():
    up = V["upstream"]
    ser = ProtobufFrameSerializer()
    audio = asyncio.run(ser.deserialize(bytes.fromhex(up["audio"]["hex"])))
    assert isinstance(audio, InputAudioRawFrame)
    assert (audio.audio, audio.sample_rate, audio.num_channels) == (
        pcm(up["audio"]["pcm"]),
        up["audio"]["sample_rate"],
        up["audio"]["num_channels"],
    )
    msg = asyncio.run(ser.deserialize(bytes.fromhex(up["message"]["hex"])))
    assert isinstance(msg, InputTransportMessageFrame)
    assert msg.message == up["message"]["data"]


def test_server_still_sends_what_the_page_reads():
    """downstream 的字节是 1.8.1 录下来的；现在序列化出来的帧，去掉每次都变的 id、name 后应该一样。"""
    down = V["downstream"]
    ser = ProtobufFrameSerializer()

    async def now():
        return (
            await ser.serialize(
                OutputAudioRawFrame(audio=pcm(down["audio"]["pcm"]), sample_rate=24000, num_channels=1)
            ),
            await ser.serialize(InterruptionFrame()),
            await ser.serialize(OutputTransportMessageUrgentFrame(message=down["message"]["data"])),
        )

    def strip(raw: bytes) -> pb.Frame:
        f = pb.Frame.FromString(raw)
        inner = getattr(f, f.WhichOneof("frame"))
        for name in ("id", "name"):
            if name in inner.DESCRIPTOR.fields_by_name:
                inner.ClearField(name)
        return f

    for got, key in zip(asyncio.run(now()), ("audio", "interruption", "message"), strict=True):
        assert strip(got) == strip(bytes.fromhex(down[key]["hex"])), key


def test_control_messages_skip_the_pipeline():
    got = []

    async def on_message(msg: dict):
        got.append(msg)

    ser = PhoneSerializer(on_message)
    up = V["upstream"]
    assert asyncio.run(ser.deserialize(bytes.fromhex(up["message"]["hex"]))) is None
    assert got == [up["message"]["data"]]
    assert isinstance(asyncio.run(ser.deserialize(bytes.fromhex(up["audio"]["hex"]))), InputAudioRawFrame)
