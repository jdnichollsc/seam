"""A reference video in, a sequence draft out: where its cuts are, one keyframe per shot, and the shots and hand-offs
that re-create its structure in Seam. ffmpeg only: nothing renders and nothing leaves this machine."""

from __future__ import annotations

import math
import subprocess
from pathlib import Path
from typing import Any

from . import cuts, media

MAX_SECONDS = 180.0
MAX_BYTES = 200 * 1024 * 1024
MAX_BEATS = 8  # a sequence holds 8 shots
HOLD = (0.5, 10.0)  # an image next to a cut (engine.HOLD_SECONDS)
CLIP = media.LONG_CLIP_SECONDS  # a clip between cuts
SHORTEST = 0.2  # seconds: nothing shorter counts as a shot
INTO = 0.1  # seconds into a beat its still is taken at


def cut_times(video: Path, frames: cuts.Frames | None = None) -> list[float]:
    """The time each new shot starts at (the first excluded), from one read of every frame (`cuts.find`: flashes
    and camera moves left out). A dissolve or a slow transition is not a cut here; the draft is for the user to
    correct."""
    f = frames or cuts.read(video)
    return [c.frame / f.fps for c in cuts.find(f.gray, cuts.flash_frames(f.fps, SHORTEST))[0]]


VFR = ("this video has a variable frame rate; convert it to a constant rate first, for example: "
       "ffmpeg -i in.mp4 -fps_mode cfr -r 30 -c:a copy out.mp4")


def analyze(video: Path, work: Path | None = None) -> dict[str, Any]:
    """`{source, shots}`: the video's size and length, and its shots in order as `{start, end}` seconds with the
    frames they cover (`start_frame` included, `end_frame` excluded). A variable-rate video is analysed as a
    constant-rate copy made in `work` (then `video` names the copy and `notes` says so); without `work` it is
    refused."""
    info = media.probe(video)
    if info.duration > MAX_SECONDS + 0.05:
        raise ValueError(f"a reference video is up to {MAX_SECONDS / 60:g} minutes (this one is {info.duration:.0f} s)")
    frames = cuts.read(video, fps=info.fps)
    # one frame has no rate to check
    rate = True if len(frames.gray) < 2 else cuts.steady(frames.times, frames.fps, frames.tick)
    if rate is not True:  # variable, or frame times that cannot be read: work on a constant-rate copy
        if work is None:
            raise ValueError(VFR)
        work.mkdir(parents=True, exist_ok=True)
        copy = cuts.constant_copy(video, work / "constant.mp4", frames.times)
        out = analyze(copy)
        why = "has a variable frame rate" if rate is False else "has frame times that could not be read"
        note = f"the video {why}; it was read as a constant {out['source']['fps']:g} fps copy"
        return {**out, "video": str(copy), "notes": [note, *out.get("notes", [])]}
    edges = [0.0]
    for t in cut_times(video, frames=frames):
        if info.duration - t < SHORTEST:
            break  # a flash at the very end stays with the last shot
        if t - edges[-1] >= SHORTEST:
            edges.append(t)
        elif len(edges) > 1:
            edges[-1] = t  # a flash of a frame or two ends the shot before it: the next starts on its own picture
    edges.append(info.duration)
    fps = frames.fps
    return {"source": {"duration": round(info.duration, 3), "fps": round(fps, 3), "width": info.width,
                       "height": info.height, "has_audio": info.has_audio},
            "shots": [{"start": round(a, 3), "end": round(b, 3), "start_frame": round(a * fps),
                       "end_frame": min(round(b * fps), len(frames.gray))} for a, b in zip(edges, edges[1:])]}


def beats(shots: list[dict[str, float]], most: int = MAX_BEATS, longest: float | None = None) -> list[dict[str, float]]:
    """The shots as at most `most` beats, the whole video still covered: a shot over `longest` is split evenly, then
    the two neighbours that are shortest together are joined until they fit."""
    out: list[dict[str, float]] = []
    for s in shots:
        n = max(1, math.ceil((s["end"] - s["start"]) / longest - 1e-9)) if longest else 1
        step = (s["end"] - s["start"]) / n
        out += [{"start": s["start"] + i * step, "end": s["start"] + (i + 1) * step} for i in range(n)]
    parts = list(out)
    while len(out) > most:
        spans = [(out[i + 1]["end"] - out[i]["start"], i) for i in range(len(out) - 1)]
        fits = [x for x in spans if longest is None or x[0] <= longest + 1e-6]
        if not fits:  # joining the shortest first got stuck: fill each beat as far as it goes, the fewest there can be
            out = []
            for p in parts:
                if out and p["end"] - out[-1]["start"] <= longest + 1e-6:
                    out[-1] = {"start": out[-1]["start"], "end": p["end"]}
                else:
                    out.append(dict(p))
            if len(out) > most:
                raise ValueError(f"this video does not fit in {most} shots of up to {longest:g} s")
            break
        _, i = min(fits)
        out[i:i + 2] = [{"start": out[i]["start"], "end": out[i + 1]["end"]}]
    return [{"start": round(b["start"], 3), "end": round(b["end"], 3)} for b in out]


def _frame(video: Path, t: float, dst: Path, lead: float = 0.0) -> Path:
    """The picture `t` seconds into the video stream (`lead`: where that stream starts in the file)."""
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{lead + t:.3f}", "-i", str(video), "-map", "0:v:0",
                    "-frames:v", "1", str(dst)], check=True, capture_output=True, timeout=60)
    return dst


def _cut(video: Path, start: float, end: float, dst: Path, info: media.VideoInfo) -> Path:
    """That part of the video to the frame: from the frame `start` falls on up to the one `end` does, excluded. A
    seek rounded to the millisecond can land a frame late, and one frame off at a cut shows. Times count from the
    video stream's first frame; a seek counts from the file's start, which an audio lead (AAC priming, a stream
    starting late) puts before it."""
    a, b = round(start * info.fps), round(end * info.fps)
    at_a, at_b = info.lead + a / info.fps, info.lead + b / info.fps
    seek = max(at_a - 1.0, 0.0)  # a fast seek to just before, then the frames are picked by their times
    t0, t1 = at_a - seek, at_b - seek
    half = 0.5 / info.fps
    audio = ["-map", "0:a:0", "-af", f"atrim=start={t0:.6f}:end={t1:.6f},asetpts=PTS-STARTPTS", "-c:a", "aac"] \
        if info.has_audio else ["-an"]
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{seek:.6f}", "-i", str(video), "-map", "0:v:0", "-vf",
                    f"trim=start={t0 - half:.6f}:end={t1 - half:.6f},setpts=PTS-STARTPTS", *audio,
                    "-c:v", "libx264", "-crf", "16", "-preset", "veryfast", "-pix_fmt", "yuv420p", str(dst)],
                   check=True, capture_output=True, timeout=300)
    return dst


def draft(video: Path, shots: list[dict[str, float]], work: Path, footage: bool = False,
          most: int = MAX_BEATS) -> dict[str, Any]:
    """The sequence Seam proposes, as files in `work`: one shot per beat and a cut at every hand-off (the only
    hand-off this analysis can tell). Re-create (default): each beat is a frame from its start, shown for the beat's
    length; `footage`: each beat is that part of the video itself. `notes` says where the engine's limits changed
    something."""
    if not 2 <= most <= MAX_BEATS:
        raise ValueError(f"a sequence has 2-{MAX_BEATS} shots")
    found = beats(shots, most, CLIP[1] if footage else None)
    if len(found) < 2:
        raise ValueError("no cut was found in this video: a sequence needs at least two shots")
    work.mkdir(parents=True, exist_ok=True)
    info = media.probe(video)
    out, notes = [], []
    if len(shots) > len(found):
        notes.append(f"{len(shots)} shots were found; neighbours were joined into {len(found)} beats")
    for i, b in enumerate(found):
        seconds = b["end"] - b["start"]
        beat = {"start": b["start"], "end": b["end"]}
        if footage and seconds >= CLIP[0]:
            out.append({**beat, "clip": str(_cut(video, b["start"], b["end"], work / f"beat{i + 1}.mp4", info))})
            continue
        hold = min(max(seconds, HOLD[0]), HOLD[1])
        if footage:
            notes.append(f"shot {i + 1} is under {CLIP[0]:g} s: it is an image, shown for {hold:g} s")
        elif abs(hold - seconds) > 0.01:
            notes.append(f"shot {i + 1} lasts {seconds:.1f} s in the video; an image shows for {hold:g} s")
        # a moment into the beat, not its first frame: that one may be a flash or the tail of a blend
        at = b["start"] + min(INTO, seconds / 2)
        out.append({**beat, "image": str(_frame(video, at, work / f"beat{i + 1}.png", info.lead)), "hold": round(hold, 2)})
    return {"shots": out, "segments": [{"preset": "cut"} for _ in out[1:]], "story": "", "notes": notes}
