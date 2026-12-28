"""Put a sound file together with a picture or a video, as losslessly as possible.

The result always lasts as long as the sound.

- The sound is copied exactly when the container can hold it. When it can't (AMR
  voicemails, WAV in MP4…) it's re-encoded losslessly (ALAC in MP4, FLAC in MKV),
  or to AAC if asked.
- A video's picture is copied exactly: never re-encoded. A video shorter than the
  sound loops; a longer one stops where the sound does.
- A still picture is encoded once, at its own size, as H.264 at very high quality
  (or truly lossless, if asked). It changes only once every few seconds, so the
  picture costs almost nothing beyond its first frame.
"""

from __future__ import annotations

import math
import os
import threading
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Callable, Iterator

import av
from av.video.reformatter import ColorRange, Colorspace, Interpolation, VideoReformatter
from PIL import Image, ImageOps

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".jfif", ".bmp", ".gif", ".webp", ".tif", ".tiff"}
SOUND_EXTS = {".amr", ".awb", ".3ga", ".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg",
              ".oga", ".opus", ".wma", ".aif", ".aiff", ".caf", ".mka", ".ac3", ".eac3",
              ".wv", ".ape", ".mp2", ".m4b", ".qcp"}
VIDEO_EXTS = {".mp4", ".m4v", ".mkv", ".mov", ".webm", ".avi", ".wmv", ".3gp", ".ts",
              ".mts", ".m2ts", ".flv", ".mpg", ".mpeg"}

CONTAINERS = {"mp4": ("mp4", ".mp4"), "mkv": ("matroska", ".mkv")}
DEFAULT_LAYOUTS = {1: "mono", 2: "stereo", 3: "3.0", 4: "quad", 5: "5.0(side)",
                   6: "5.1(side)", 7: "6.1", 8: "7.1"}
# What MP4 players handle. FFmpeg will put more into an MP4 (PCM, FFV1…), but
# phones, TVs and Windows can't play those. MKV takes whatever FFmpeg can put in it.
# (Names are FFmpeg's decoders: its MP3 decoder is "mp3float", its AV1 "libdav1d".)
MP4_SOUND = {"aac", "mp3", "mp3float", "alac", "flac", "opus", "ac3", "eac3"}
MP4_VIDEO = {"h264", "hevc", "av1", "libdav1d", "vp9", "libvpx-vp9", "mpeg4",
             "mpeg2video", "mpeg1video"}
SIZES = {"original": None, "4k": (3840, 2160), "1080p": (1920, 1080)}

FPS = 10            # a still picture's frame rate: the video ends within 0.1 s of the sound
KEY_EVERY = 10      # seconds between full frames, so seeking stays instant
HIGH_CRF = "10"     # visually lossless, and still plays everywhere

CODEC_NAMES = {"libdav1d": "AV1", "libvpx-vp9": "VP9", "amrnb": "AMR-NB", "amrwb": "AMR-WB", "aac": "AAC", "mp3": "MP3",
               "mp3float": "MP3", "alac": "ALAC", "flac": "FLAC", "opus": "Opus",
               "vorbis": "Vorbis", "ac3": "AC-3", "eac3": "E-AC-3", "h264": "H.264",
               "hevc": "H.265", "vp9": "VP9", "vp8": "VP8", "av1": "AV1",
               "mpeg4": "MPEG-4", "wmav2": "WMA", "mjpeg": "MJPEG"}


class Cancelled(Exception):
    pass


@dataclass
class Options:
    container: str = "mp4"      # mp4 | mkv
    sound: str = "lossless"     # for sound the container can't hold: lossless | aac
    picture: str = "high"       # for a still picture: high | lossless
    size: str = "original"      # for a still picture: original | 4k | 1080p


@dataclass
class Sound:
    duration: float             # seconds
    codec: str                  # as shown to people


@dataclass
class Result:
    path: Path
    duration: float
    sound: str                  # what happened to the sound
    picture: str                # what happened to the picture
    note: str = ""


def codec_name(name: str) -> str:
    if name.startswith("pcm_"):
        return "PCM"
    return CODEC_NAMES.get(name, name.upper())


def unique(path: Path) -> Path:
    """path, or "name (2).ext", "name (3).ext"… if it's taken: never overwrite."""
    path = Path(path)
    n = 2
    candidate = path
    while candidate.exists():
        candidate = path.with_name(f"{path.stem} ({n}){path.suffix}")
        n += 1
    return candidate


def is_image(path: Path) -> bool:
    return Path(path).suffix.lower() in IMAGE_EXTS


def is_sound_file(path: Path) -> bool:
    return Path(path).suffix.lower() in SOUND_EXTS | VIDEO_EXTS


# --- Reading ----------------------------------------------------------------------

def _timed(packets: Iterator) -> Iterator:
    """A stream's packets with every pts and dts filled in, dts never going back.
    Skips empty flush packets.

    MKV leaves out the dts of the first packets of a video with B-frames: those get
    dts counted back, one frame each, from the first dts given. A packet with no
    time at all starts where the last one ended."""
    waiting: list = []      # packets still without a dts, before the first one known
    last_dts = None
    running = 0
    for packet in packets:
        if packet.size == 0:
            continue
        if packet.pts is None:
            packet.pts = packet.dts if packet.dts is not None else running
        running = packet.pts + (packet.duration or 0)
        if packet.dts is None:
            if last_dts is None:
                waiting.append(packet)
                if len(waiting) < 64:
                    continue
                for p in waiting:  # no dts anywhere: no B-frames to account for
                    p.dts = p.pts if last_dts is None else max(p.pts, last_dts + 1)
                    last_dts = p.dts
                    yield p
                waiting = []
                continue
            packet.dts = last_dts + 1
        if waiting:
            dts = packet.dts
            for p in reversed(waiting):
                dts -= max(p.duration or 0, 1)
                p.dts = dts
            yield from waiting
            waiting = []
        if last_dts is not None and packet.dts <= last_dts:
            packet.dts = last_dts + 1
        last_dts = packet.dts
        yield packet
    for p in waiting:  # a short stream whose dts never came
        p.dts = p.pts if last_dts is None else max(p.pts, last_dts + 1)
        last_dts = p.dts
        yield p


def _span(container, stream) -> tuple[int, int]:
    """First and last moment of a stream, in its own time base."""
    start = end = None
    for packet in _timed(container.demux(stream)):
        stop = packet.pts + (packet.duration or 0)
        start = packet.pts if start is None else min(start, packet.pts)
        end = stop if end is None else max(end, stop)
    if start is None:
        raise ValueError("The sound is empty")
    return start, end


def probe_sound(path: Path) -> Sound:
    with av.open(str(path)) as container:
        if not container.streams.audio:
            raise ValueError("No sound in this file")
        stream = container.streams.audio[0]
        start, end = _span(container, stream)
        return Sound(float((end - start) * stream.time_base),
                     codec_name(stream.codec_context.name))


def load_picture(path: Path, size: str = "original") -> Image.Image:
    """The picture upright, in RGB, shrunk to fit the chosen size if it's bigger.
    Transparent parts become black."""
    with Image.open(path) as image:
        image = ImageOps.exif_transpose(image)
        if image.mode in ("RGBA", "LA", "P", "PA") or "transparency" in image.info:
            rgba = image.convert("RGBA")
            image = Image.new("RGB", rgba.size, (0, 0, 0))
            image.paste(rgba, mask=rgba.getchannel("A"))
        else:
            image = image.convert("RGB")
    box = SIZES.get(size)
    if box:
        if image.height > image.width:  # a portrait picture fits a portrait box
            box = box[::-1]
        scale = min(box[0] / image.width, box[1] / image.height)
        if scale < 1:
            image = image.resize((max(round(image.width * scale), 2),
                                  max(round(image.height * scale), 2)), Image.LANCZOS)
    return image


def _even(image: Image.Image) -> Image.Image:
    """4:2:0 video needs even sides: repeat the last column or row, never scale."""
    w, h = image.size
    if w % 2 == 0 and h % 2 == 0:
        return image
    out = Image.new("RGB", (w + w % 2, h + h % 2))
    out.paste(image, (0, 0))
    if w % 2:
        out.paste(image.crop((w - 1, 0, w, h)), (w, 0))
    if h % 2:
        out.paste(out.crop((0, h - 1, w + w % 2, h)), (0, h))
    return out


# --- Making -----------------------------------------------------------------------

class _Unsupported(Exception):
    """The container can't hold the video's picture as it is."""


class _SoundRefused(Exception):
    """The container turned down the sound copied as it is, once writing began."""


def _mp4_takes(stream) -> bool:
    """Whether MP4 can hold this sound as it is. MP4 has MP3 only at 16 kHz and
    up: phone voicemails saved as 8 kHz MP3 have to be re-encoded."""
    cc = stream.codec_context
    if cc.name not in MP4_SOUND:
        return False
    return not (cc.name.startswith("mp3") and (cc.sample_rate or 0) < 16000)


def make(sound_path: Path, picture_path: Path, out_path: Path, options: Options,
         progress: Callable[[float], None] = lambda f: None,
         cancel: threading.Event | None = None) -> Result:
    """Write out_path: the picture (or video) with the sound, as long as the sound.
    The extension follows the container. A video MP4 can't hold falls back to MKV.
    An existing file is never overwritten: the new one gets " (2)" and so on."""
    cancel = cancel or threading.Event()
    container = options.container if options.container in CONTAINERS else "mp4"

    def attempt(container):
        try:
            return _make(sound_path, picture_path, out_path, options, container, progress,
                         cancel, copy_sound=True)
        except _SoundRefused:
            # Not foreseen by the checks above: re-encode the sound instead
            return _make(sound_path, picture_path, out_path, options, container, progress,
                         cancel, copy_sound=False)

    try:
        return attempt(container)
    except _Unsupported as e:
        if container == "mkv":
            raise ValueError(str(e)) from None
        result = attempt("mkv")
        result.note = f"{e}, so it's an MKV."
        return result


def _make(sound_path, picture_path, out_path, options, container, progress, cancel,
          copy_sound: bool):
    fmt, ext = CONTAINERS[container]
    out_path = Path(out_path).with_suffix(ext)
    temp = out_path.with_name(out_path.stem + ".partial" + ext)
    still = is_image(picture_path)

    sound_in = av.open(str(sound_path))
    picture_in = None
    out = None
    try:
        if not sound_in.streams.audio:
            raise ValueError("No sound in this file")
        a_in = sound_in.streams.audio[0]
        a_start, a_end = _span(sound_in, a_in)
        length = float((a_end - a_start) * a_in.time_base)
        sound_in.close()
        sound_in = av.open(str(sound_path))
        a_in = sound_in.streams.audio[0]

        out = av.open(str(temp), "w", format=fmt,
                      options={"movflags": "+faststart"} if fmt == "mp4" else {})

        # The picture first, so it's the first track
        if still:
            image = load_picture(picture_path, options.size)
            v_out, frame, picture_note = _still_stream(out, image, options.picture)
            video = _still_packets(v_out, frame, length)
        else:
            picture_in = av.open(str(picture_path))
            if not picture_in.streams.video:
                raise ValueError("No picture in the video")
            v_in = picture_in.streams.video[0]
            v_codec = v_in.codec_context.name
            try:
                if container == "mp4" and v_codec not in MP4_VIDEO:
                    raise ValueError
                v_out = out.add_stream_from_template(v_in, opaque=True)
            except ValueError:
                if container == "mkv":
                    raise ValueError(f"Can't put {codec_name(v_codec)} video in a "
                                     "file") from None
                raise _Unsupported(f"MP4 can't hold {codec_name(v_codec)} video") from None
            picture_note = f"{codec_name(v_in.codec_context.name)} copied exactly"
            picture_in.close()
            video = _copied_video(picture_path, v_out, length)

        a_name = codec_name(a_in.codec_context.name)
        copied = False
        try:
            if not copy_sound or (container == "mp4" and not _mp4_takes(a_in)):
                raise ValueError
            a_out = out.add_stream_from_template(a_in, opaque=True)
            sound_note = f"{a_name} copied exactly"
            audio = _copied_sound(sound_in, a_in, a_out, a_start)
            copied = True
        except ValueError:
            a_out, sound_note = _sound_encoder(out, a_in, options.sound, container)
            sound_note = f"{a_name} → {sound_note}"
            audio = _encoded_sound(sound_in, a_in, a_out)

        for t, packet, stream in _interleave(video, audio):
            if cancel.is_set():
                raise Cancelled
            packet.stream = stream
            try:
                out.mux(packet)
            except av.error.FFmpegError:
                if copied:
                    raise _SoundRefused from None
                raise
            if length > 0:
                progress(min(max(t / length, 0.0), 1.0))
        out.close()
        out = None
        sound_in.close()
        out_path = unique(out_path)
        os.replace(temp, out_path)
        progress(1.0)
        return Result(out_path, length, sound_note, picture_note)
    except BaseException:
        if out is not None:
            try:
                out.close()
            except Exception:
                pass
        sound_in.close()
        if picture_in is not None:
            picture_in.close()
        temp.unlink(missing_ok=True)
        raise


def _interleave(*sources: Iterator) -> Iterator:
    """Merge (seconds, packet, stream) sources in time order, for the muxer."""
    heads = []
    for source in sources:
        first = next(source, None)
        if first is not None:
            heads.append([first, source])
    while heads:
        i = min(range(len(heads)), key=lambda k: heads[k][0][0])
        item, source = heads[i]
        yield item
        following = next(source, None)
        if following is None:
            heads.pop(i)
        else:
            heads[i][0] = following


def _seconds(packet) -> float:
    ts = packet.dts if packet.dts is not None else packet.pts
    return float(ts * packet.time_base) if ts is not None else 0.0


# --- A still picture --------------------------------------------------------------

def _still_stream(out, image: Image.Image, quality: str):
    stream = out.add_stream("libx264", rate=FPS)
    cc = stream.codec_context
    if quality == "lossless":
        # Every pixel kept: full color resolution, full range, nothing quantized
        pix, rng, options = "yuv444p", 2, {"qp": "0", "preset": "veryslow"}
        note = "H.264 lossless 4:4:4"
    else:
        image = _even(image)
        pix, rng, options = "yuv420p", 1, {"crf": HIGH_CRF, "preset": "slow"}
        note = "H.264 very high quality"
    gop = FPS * KEY_EVERY
    # No B-frames and closed, fixed-length GOPs: every GOP stands alone, so they
    # can be repeated (see _still_packets)
    options |= {"tune": "stillimage", "bf": "0", "x264-params":
                f"keyint={gop}:min-keyint={gop}:scenecut=0:open-gop=0:"
                "colorprim=bt709:transfer=bt709:colormatrix=bt709"}
    cc.width, cc.height, cc.pix_fmt = image.width, image.height, pix
    cc.gop_size = gop
    cc.colorspace = cc.color_primaries = cc.color_trc = 1  # BT.709
    cc.color_range = rng
    cc.options = options
    frame = VideoReformatter().reformat(
        av.VideoFrame.from_image(image), format=pix, dst_colorspace=Colorspace.ITU709,
        interpolation=Interpolation.BICUBIC | Interpolation.ACCURATE_RND,
        src_color_range=ColorRange.JPEG, dst_color_range=ColorRange(rng),
        dst_color_trc=1, dst_color_primaries=1)
    frame.colorspace = 1
    return stream, frame, f"{note}, {image.width}×{image.height}"


def _still_packets(stream, frame, length: float):
    """The picture for the whole length of the sound.

    The picture never changes, so every GOP comes out the same: only the first two
    are encoded, then repeated with their times moved on. That makes an hour as
    quick as a few seconds. Two, not one, so neighboring IDR frames still carry
    different IDs, as H.264 asks."""
    frames = max(math.ceil(length * FPS - 1e-6), 1)
    tb = Fraction(1, FPS)
    encoded = min(frames, 2 * FPS * KEY_EVERY)
    kept = []
    for i in range(encoded + 1):
        if i < encoded:
            frame.pts, frame.time_base = i, tb
        packets = stream.encode(frame if i < encoded else None)
        for packet in packets:
            if encoded < frames:
                kept.append((bytes(packet), packet.pts, packet.duration,
                             packet.is_keyframe, packet.time_base))
            yield _seconds(packet), packet, stream
    done = encoded
    while done < frames:
        for data, pts, duration, key, ptb in kept:
            at = done + round(pts * ptb * FPS)      # frame number, in the whole video
            if at >= frames:
                return
            packet = av.Packet(data)
            packet.time_base = ptb
            packet.pts = packet.dts = round(at / (FPS * ptb))
            packet.duration, packet.is_keyframe = duration, key
            yield _seconds(packet), packet, stream
        done += encoded


# --- A video's picture, copied ----------------------------------------------------

def _copied_video(path: Path, out_stream, length: float):
    """The video's packets, untouched, looped until the sound ends and cut where it
    does. Cut in decode order, so every frame kept can still be decoded."""
    offset = 0           # where this pass starts, in the video's time base
    origin = None
    while True:
        with av.open(str(path)) as source:
            stream = source.streams.video[0]
            tb = stream.time_base
            if origin is None:
                origin = stream.start_time
            end = None
            for packet in _timed(source.demux(stream)):
                if origin is None:
                    origin = packet.pts
                stop = packet.pts + (packet.duration or 0)
                end = stop if end is None else max(end, stop)
                packet.pts += offset - origin
                packet.dts += offset - origin
                t = float(packet.dts * tb)
                if t >= length:
                    return
                yield t, packet, out_stream
            if end is None:
                raise ValueError("The video has no picture")
            span = end - origin
            if span <= 0:  # a single frame with no duration
                rate = stream.average_rate or 25
                span = max(round(1 / (rate * tb)), 1)
            offset += span


# --- The sound --------------------------------------------------------------------

def _copied_sound(source, stream, out_stream, start: int):
    for packet in _timed(source.demux(stream)):
        packet.pts -= start
        packet.dts -= start
        yield _seconds(packet), packet, out_stream


def _sound_encoder(out, stream, mode: str, container: str):
    src = stream.codec_context
    rate = src.sample_rate or stream.rate
    channels = src.layout.nb_channels if src.layout else src.channels
    # The standard layout for that many channels: WAV's "1 channels", with no
    # order given, is refused by the encoders
    layout = src.layout
    if layout is None or layout.name.endswith("channels"):
        layout = av.AudioLayout(DEFAULT_LAYOUTS.get(channels, "stereo"))
    if mode == "aac":
        enc = out.add_stream("aac", rate=rate)
        enc.codec_context.layout = layout
        enc.codec_context.format = "fltp"
        # The encoder's own ceiling at low sample rates (voicemails are 8 kHz)
        enc.codec_context.bit_rate = min(160_000 * channels, 320_000, 6 * rate * channels)
        return enc, f"AAC {enc.codec_context.bit_rate // 1000} kbps"
    name = "alac" if container == "mp4" else "flac"
    sixteen = src.format is not None and src.format.name.startswith(("s16", "u8"))
    if name == "alac":
        fmt, bits = ("s16p", 16) if sixteen else ("s32p", 24)
    else:
        fmt, bits = ("s16", 16) if sixteen else ("s32", 24)
    enc = out.add_stream(name, rate=rate)
    enc.codec_context.layout = layout
    enc.codec_context.format = fmt
    return enc, f"{name.upper()} lossless, {bits}-bit"


def _encoded_sound(source, stream, out_stream):
    rate = out_stream.codec_context.sample_rate
    tb = Fraction(1, rate)
    samples = 0
    for frame in source.decode(stream):
        # Straight on from the last frame, from zero: the sound stays continuous
        frame.pts, frame.time_base = samples, tb
        samples += frame.samples
        for packet in out_stream.encode(frame):
            yield _seconds(packet), packet, out_stream
    for packet in out_stream.encode(None):
        yield _seconds(packet), packet, out_stream
