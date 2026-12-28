"""python -m pytest tests"""

from __future__ import annotations

import threading
from fractions import Fraction
from pathlib import Path

import av
import numpy as np
import pytest
from PIL import Image

from dubber import engine
from dubber.engine import Options


# --- Fixtures -----------------------------------------------------------------------

def wav(path: Path, seconds: float, rate: int = 44100) -> Path:
    t = np.arange(int(seconds * rate)) / rate
    samples = (np.sin(2 * np.pi * 440 * t) * 12000).astype(np.int16)
    with av.open(str(path), "w") as out:
        s = out.add_stream("pcm_s16le", rate=rate)
        s.codec_context.layout = "mono"
        for i in range(0, len(samples), 1024):
            chunk = samples[i:i + 1024].reshape(1, -1)
            frame = av.AudioFrame.from_ndarray(chunk, format="s16", layout="mono")
            frame.sample_rate, frame.pts = rate, i
            for p in s.encode(frame):
                out.mux(p)
        for p in s.encode(None):
            out.mux(p)
    return path


def mp3(path: Path, seconds: float, rate: int = 44100) -> Path:
    source = wav(path.with_suffix(".src.wav"), seconds, rate)
    with av.open(str(source)) as inp, av.open(str(path), "w") as out:
        s = out.add_stream("libmp3lame", rate=rate)
        s.codec_context.layout = "mono"
        for frame in inp.decode(audio=0):
            frame.pts = None
            for p in s.encode(frame):
                out.mux(p)
        for p in s.encode(None):
            out.mux(p)
    return path


def video(path: Path, seconds: float, fps: int = 25, codec: str = "libx264") -> Path:
    """A video with B-frames and its own sound (which should be replaced)."""
    with av.open(str(path), "w") as out:
        v = out.add_stream(codec, rate=fps)
        v.width, v.height, v.pix_fmt = 64, 48, "yuv420p"
        if codec == "libx264":
            v.codec_context.options = {"bf": "2", "g": "12"}
        a = out.add_stream("aac", rate=44100)
        for i in range(int(seconds * fps)):
            img = np.full((48, 64, 3), (i * 9) % 256, np.uint8)
            frame = av.VideoFrame.from_ndarray(img, format="rgb24").reformat(format="yuv420p")
            frame.pts = i
            for p in v.encode(frame):
                out.mux(p)
        for p in v.encode(None):
            out.mux(p)
        silence = av.AudioFrame.from_ndarray(np.zeros((1, 1024), np.float32),
                                             format="fltp", layout="mono")
        silence.sample_rate = 44100
        for p in a.encode(silence):
            out.mux(p)
        for p in a.encode(None):
            out.mux(p)
    return path


def picture(path: Path, size=(101, 75), mode="RGBA") -> Path:
    Image.new(mode, size, (200, 40, 90, 255)[:len(mode)]).save(path)
    return path


def streams(path: Path):
    with av.open(str(path)) as c:
        return {s.type: (s.codec_context.name, s.codec_context.format.name
                         if s.type == "audio" else s.codec_context.pix_fmt,
                         s.codec_context.width if s.type == "video" else None,
                         s.codec_context.height if s.type == "video" else None)
                for s in c.streams}


def end_of(path: Path, kind: str) -> float:
    with av.open(str(path)) as c:
        s = c.streams.video[0] if kind == "video" else c.streams.audio[0]
        return max(float((p.pts + (p.duration or 0)) * s.time_base)
                   for p in c.demux(s) if p.size)


def samples(path: Path) -> np.ndarray:
    with av.open(str(path)) as c:
        return np.concatenate([f.to_ndarray().reshape(-1) for f in c.decode(audio=0)])


def payloads(path: Path, kind: str) -> list[bytes]:
    with av.open(str(path)) as c:
        s = c.streams.video[0] if kind == "video" else c.streams.audio[0]
        return [bytes(p) for p in c.demux(s) if p.size]


# --- A still picture ------------------------------------------------------------------

def test_wav_becomes_bit_exact_alac(tmp_path):
    sound = wav(tmp_path / "a.wav", 2.3)
    r = engine.make(sound, picture(tmp_path / "p.png"), tmp_path / "out", Options())
    assert r.path.suffix == ".mp4" and r.path.exists()
    info = streams(r.path)
    assert info["audio"][:2] == ("alac", "s16p")
    assert info["video"] == ("h264", "yuv420p", 102, 76)  # padded to even, not scaled
    assert np.array_equal(samples(r.path), samples(sound))
    assert 2.3 <= end_of(r.path, "video") <= 2.3 + 1 / engine.FPS + 1e-6
    assert not list(tmp_path.glob("*.partial.*"))


def test_mp3_is_copied_exactly(tmp_path):
    sound = mp3(tmp_path / "a.mp3", 1.5)
    r = engine.make(sound, picture(tmp_path / "p.png"), tmp_path / "out", Options())
    assert "copied" in r.sound
    assert payloads(r.path, "audio") == payloads(sound, "audio")


def test_mkv_keeps_pcm_as_is(tmp_path):
    sound = wav(tmp_path / "a.wav", 1.0)
    r = engine.make(sound, picture(tmp_path / "p.png"), tmp_path / "out",
                    Options(container="mkv"))
    assert r.path.suffix == ".mkv" and "copied" in r.sound
    assert np.array_equal(samples(r.path), samples(sound))


def test_aac_when_asked(tmp_path):
    r = engine.make(wav(tmp_path / "a.wav", 1.0), picture(tmp_path / "p.png"),
                    tmp_path / "out", Options(sound="aac"))
    assert streams(r.path)["audio"][0] == "aac"


def test_lossless_picture(tmp_path):
    r = engine.make(wav(tmp_path / "a.wav", 1.0), picture(tmp_path / "p.png"),
                    tmp_path / "out", Options(picture="lossless"))
    _, pix, w, h = streams(r.path)["video"]
    assert pix in ("yuv444p", "yuvj444p") and (w, h) == (101, 75)  # odd sizes are fine
    with av.open(str(r.path)) as c:
        frame = next(c.decode(video=0)).to_ndarray(format="rgb24").astype(int)
    assert np.abs(frame - (200, 40, 90)).max() <= 2


def test_size_fits_inside_and_keeps_portrait(tmp_path):
    sound = wav(tmp_path / "a.wav", 0.5)
    r = engine.make(sound, picture(tmp_path / "wide.png", (4000, 3000), "RGB"),
                    tmp_path / "wide", Options(size="1080p"))
    assert streams(r.path)["video"][2:] == (1440, 1080)
    r = engine.make(sound, picture(tmp_path / "tall.png", (3000, 4000), "RGB"),
                    tmp_path / "tall", Options(size="1080p"))
    assert streams(r.path)["video"][2:] == (1080, 1440)


def test_cancel_leaves_nothing(tmp_path):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(engine.Cancelled):
        engine.make(wav(tmp_path / "a.wav", 1.0), picture(tmp_path / "p.png"),
                    tmp_path / "out", Options(), cancel=cancel)
    assert not list(tmp_path.glob("out*"))


# --- A video --------------------------------------------------------------------------

def test_short_video_loops_untouched(tmp_path):
    clip = video(tmp_path / "v.mp4", 1.0)
    r = engine.make(wav(tmp_path / "a.wav", 2.5), clip, tmp_path / "out", Options())
    assert "copied" in r.picture
    out, src = payloads(r.path, "video"), payloads(clip, "video")
    assert out[:len(src)] == src and out[len(src):2 * len(src)] == src
    assert 2.5 <= end_of(r.path, "video") <= 2.5 + 0.2
    with av.open(str(r.path)) as c:
        assert sum(1 for _ in c.decode(video=0)) >= 62  # every frame decodes
    assert streams(r.path)["audio"][0] == "alac"  # its own sound replaced


def test_long_video_stops_with_the_sound(tmp_path):
    clip = video(tmp_path / "v.mkv", 4.0)
    r = engine.make(wav(tmp_path / "a.wav", 1.5), clip, tmp_path / "out", Options())
    assert 1.5 <= end_of(r.path, "video") <= 1.5 + 0.2
    out = payloads(r.path, "video")
    assert out == payloads(clip, "video")[:len(out)]


def test_video_mp4_cant_hold_falls_back_to_mkv(tmp_path):
    clip = video(tmp_path / "v.mkv", 0.5, codec="ffv1")
    r = engine.make(wav(tmp_path / "a.wav", 0.5), clip, tmp_path / "out", Options())
    assert r.path.suffix == ".mkv" and "MKV" in r.note
    src = payloads(clip, "video")
    assert payloads(r.path, "video")[:len(src)] == src


def test_long_still_repeats_gops_cleanly(tmp_path):
    """Past two GOPs the encoded packets are repeated; every frame must still decode."""
    seconds = 2 * engine.KEY_EVERY + 7.25
    r = engine.make(wav(tmp_path / "a.wav", seconds, rate=8000), picture(tmp_path / "p.png"),
                    tmp_path / "out", Options())
    with av.open(str(r.path)) as c:
        s = c.streams.video[0]
        packets = [p for p in c.demux(s) if p.size]
        pts = [p.pts for p in packets]
        keys = sum(p.is_keyframe for p in packets)
        end = float((packets[-1].pts + packets[-1].duration) * s.time_base)
    assert pts == sorted(set(pts))
    assert len(packets) == round(seconds * engine.FPS + 0.5 - 1e-9)
    assert keys == 3
    assert seconds <= end <= seconds + 1 / engine.FPS
    with av.open(str(r.path)) as c:
        frames = [f.to_ndarray(format="rgb24").astype(int) for f in c.decode(video=0)]
    assert len(frames) == len(packets)
    assert np.abs(frames[-1] - frames[0]).mean() < 1


def test_never_overwrites(tmp_path):
    sound, pic = wav(tmp_path / "a.wav", 0.5), picture(tmp_path / "p.png")
    first = engine.make(sound, pic, tmp_path / "a", Options())
    second = engine.make(sound, pic, tmp_path / "a", Options())
    assert (first.path.name, second.path.name) == ("a.mp4", "a (2).mp4")


def test_8khz_mp3_is_reencoded_losslessly_for_mp4(tmp_path):
    """Phone voicemails saved as 8 kHz MP3: MP4 only has MP3 at 16 kHz and up."""
    sound = mp3(tmp_path / "vm.mp3", 2.0, rate=8000)
    r = engine.make(sound, picture(tmp_path / "p.png"), tmp_path / "out", Options())
    assert r.path.suffix == ".mp4" and r.sound.startswith("MP3 → ALAC")
    decoded = samples(sound)
    got = samples(r.path) / 2**31  # ALAC 24-bit, decoded as 32-bit integers
    assert len(got) == len(decoded)
    assert np.abs(got - decoded).max() < 1e-6  # 24-bit: as exact as the decoder
    r = engine.make(sound, picture(tmp_path / "p.png"), tmp_path / "out",
                    Options(container="mkv"))
    assert "copied" in r.sound
