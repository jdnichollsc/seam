"""Where a video cuts, from one read of it: every frame small and gray, and the time each was shown.

The cut rules are reimplemented from an open shot detector (credited in the README; no code taken): a hard cut is
a large change far above the change around it, a soft cut (a jump cut or punch-in within one take) a smaller change
that stands alone; a run of changing frames is one cut, unless the picture comes back (a flash) or the change is the
camera moving (the frame before, shifted or zoomed, is the frame after). Seam counts a flash only when the picture
after it is the picture before it, so a white frame between two different dark shots is still a cut.
"""

from __future__ import annotations

import itertools
import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import media

SIZE = (64, 36)  # the size frames are compared at
NEIGHBOURS = 12  # frames each side a change is compared with
HARD = (12.0, 4.0)  # mean gray change (0-255) a hard cut reaches, and times the typical change around it
HELD_RATIO = 3.0  # ... for animation on twos (most frames repeat), whose typical change is taken over moving frames
SOFT = (10.0, 8.0, 4.0)  # a soft cut: level, times the median around it, times the largest around it
MOVING, BURSTS, HELD_SHARE = 0.5, 4, 0.6  # animation on twos: >= 4 bursts of change, at most 60 % of frames moving
LONG = 3  # a run of changing frames longer than this is a whip or a dissolve, judged as a whole
SAME_TONES = 0.8  # a long run whose tones stay this close to the picture before is the camera moving
FLASH_FRAMES = 4  # frames a flash can last
RETURNED = 0.4  # the picture comes back: within this share of the change ...
SAME = 6.0  # ... and this close in absolute terms (Seam's rule: a white frame between two dark shots is still a cut)
IN_MOTION = 0.15  # a move: the frames either side already change by this share of the change (0.3 in the original
# rules; a jump that stands 4x above a pan rarely has neighbours at 0.3x, so the camera-move test could never apply)
ZOOMS = np.arange(0.8, 1.25 + 1e-9, 0.025)
SHIFTS = (6, 4)  # pixels at 64x36
STEP_SLACK = 0.0015  # seconds: frame times are printed to the microsecond, rounded by the time base

@dataclass(frozen=True)
class Frames:
    gray: np.ndarray  # (n, 36, 64) uint8 (kept small: 2.3 KB a frame)
    times: list[float | None]  # each frame's presentation time
    fps: float  # the stream's stated rate


def read(video: Path, size: tuple[int, int] = SIZE, fps: float | None = None) -> Frames:
    """Every frame of the video, decoded once to small gray pictures, and the time each is shown: the video packets'
    times in display order, read without decoding (None for all when they do not match the frames one for one)."""
    media._ensure_ffmpeg()
    fps = fps or media.probe(video).fps
    w, h = size
    run = subprocess.run(["ffmpeg", "-v", "error", "-i", str(video), "-map", "0:v:0", "-vf",
                          f"scale={w}:{h}:flags=area,format=gray", "-fps_mode", "passthrough", "-f", "rawvideo", "-"],
                         capture_output=True, check=False, timeout=600)
    if run.returncode:
        raise ValueError("not a readable video")
    n = len(run.stdout) // (w * h)
    gray = np.frombuffer(run.stdout[: n * w * h], np.uint8).reshape(n, h, w).copy()
    packets = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time",
                              "-of", "csv=p=0", str(video)], capture_output=True, text=True, check=False, timeout=120)
    shown = []
    for line in packets.stdout.split():
        try:
            shown.append(float(line.strip(",")))
        except ValueError:
            shown = []
            break
    times: list[float | None] = sorted(shown) if len(shown) == n else [None] * n
    return Frames(gray, times, fps)


def steady(times: list[float | None], fps: float, slack: float = STEP_SLACK) -> bool | None:
    """True when every frame follows the one before by one frame at `fps`, False when one does not, None when the
    frames carry no times to tell."""
    if not fps or len(times) < 2 or any(t is None for t in times):
        return None
    step = 1 / fps
    return all(abs((b - a) - step) <= slack for a, b in itertools.pairwise(times))  # type: ignore[operator]


def _changes(gray: np.ndarray) -> np.ndarray:
    d = np.zeros(len(gray), np.float32)  # d[i]: frame i-1 to frame i, a frame at a time to keep memory flat
    for i in range(1, len(gray)):
        d[i] = _diff(gray[i - 1], gray[i])
    return d


def _diff(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.abs(a.astype(np.float32) - b.astype(np.float32)).mean())


def _typical(around: np.ndarray) -> tuple[float, float]:
    """The change a cut is measured against, and how many times above it a hard cut is."""
    moving = around >= MOVING
    bursts = int((moving[1:] & ~moving[:-1]).sum()) if around.size > 1 else 0
    if bursts >= BURSTS and moving.mean() <= HELD_SHARE:
        return max(1.0, float(np.median(around[moving]))), HELD_RATIO
    return max(1.0, float(np.median(around)) if around.size else 1.0), HARD[1]


def _moved(before: np.ndarray, after: np.ndarray) -> float:
    """The smallest mean change left when `before` is zoomed about its centre and shifted to best match `after`."""
    h, w = before.shape
    cy, cx = (h - 1) / 2, (w - 1) / 2
    dys, dxs = np.arange(-SHIFTS[1], SHIFTS[1] + 1), np.arange(-SHIFTS[0], SHIFTS[0] + 1)
    best = float("inf")
    for s in ZOOMS:
        ys = np.clip(np.rint(cy + (np.arange(h)[None, :] - cy - dys[:, None]) / s), 0, h - 1).astype(int)  # (dy, h)
        xs = np.clip(np.rint(cx + (np.arange(w)[None, :] - cx - dxs[:, None]) / s), 0, w - 1).astype(int)  # (dx, w)
        warped = before[ys[:, None, :, None], xs[None, :, None, :]].astype(np.float32)  # (dy, dx, h, w)
        best = min(best, float(np.abs(warped - after.astype(np.float32)).mean(axis=(2, 3)).min()))
    return best


def _tones(a: np.ndarray, b: np.ndarray) -> float:
    ha = np.bincount((np.clip(a, 0, 255).astype(np.uint8) >> 4).ravel(), minlength=16)
    hb = np.bincount((np.clip(b, 0, 255).astype(np.uint8) >> 4).ravel(), minlength=16)
    return float(np.minimum(ha, hb).sum()) / a.size


@dataclass(frozen=True)
class Cut:
    frame: int  # the first frame of the new shot
    frames: int  # how many frames the change took
    change: float


@dataclass(frozen=True)
class NotCut:
    frame: int
    kind: str  # "flash" or "move"


def find(gray: np.ndarray) -> tuple[list[Cut], list[NotCut]]:
    """The cuts in a run of small gray frames, and the large changes that are not cuts."""
    n = len(gray)
    d = _changes(gray)
    hits = []
    for i in range(1, n):
        around = np.r_[d[max(1, i - NEIGHBOURS):i], d[i + 1:i + 1 + NEIGHBOURS]]
        typical, ratio = _typical(around)
        hard = d[i] >= HARD[0] and d[i] >= ratio * typical
        biggest = float(around.max()) if around.size else 0.0
        soft = (d[i] >= SOFT[0] and d[i] >= SOFT[1] * max(1.0, float(np.median(around)) if around.size else 1.0)
                and d[i] >= SOFT[2] * max(1.0, biggest))
        if hard or soft:
            hits.append(i)
    runs: list[list[int]] = []
    for i in hits:
        if runs and i == runs[-1][-1] + 1:
            runs[-1].append(i)
        else:
            runs.append([i])
    cuts, not_cuts = [], []
    for run in runs:
        c, e = run[0], run[-1]  # frames c..e each changed sharply from the one before
        change = float(d[c:e + 1].max())
        if len(run) > LONG:
            held = _typical(np.r_[d[max(1, c - NEIGHBOURS):c], d[e + 1:e + 1 + NEIGHBOURS]])[1] == HELD_RATIO
            if held or all(_tones(gray[c - 1], gray[k]) >= SAME_TONES for k in range(c, e + 1)):
                not_cuts.append(NotCut(c, "move"))
                continue
            cuts.append(Cut(c, len(run), change))
            continue
        back = RETURNED * change
        flash = any(e + k < n and (x := _diff(gray[c - 1], gray[e + k])) < back and x <= SAME
                    for k in range(1, FLASH_FRAMES + 1))
        if flash:
            not_cuts.append(NotCut(c, "flash"))
            continue
        moving = (c - 1 >= 1 and d[c - 1] >= IN_MOTION * change and e + 1 < n and d[e + 1] >= IN_MOTION * change)
        if moving and _moved(gray[c - 1], gray[e]) < back:
            not_cuts.append(NotCut(c, "move"))
            continue
        cuts.append(Cut(c, len(run), change))
    return cuts, not_cuts


def nearest_rate(fps: float) -> str:
    """The standard frame rate closest to `fps`, as ffmpeg writes it."""
    rates = {"24000/1001": 24000 / 1001, "24": 24.0, "25": 25.0, "30000/1001": 30000 / 1001, "30": 30.0, "50": 50.0,
             "60000/1001": 60000 / 1001, "60": 60.0}
    return min(rates, key=lambda r: abs(rates[r] - fps))


def eval_rate(rate: str) -> float:
    num, _, den = rate.partition("/")
    return float(num) / float(den or 1)


def constant_copy(video: Path, dst: Path, times: list[float | None]) -> Path:
    """A constant-rate copy of a variable-rate video, with its sound: at the stream's stated rate when that is a
    standard one (dropped frames lower the average, not the rate the video was made at), else at the standard rate
    nearest its average. Each output frame shows the picture on screen at its time, so cuts keep their times."""
    info = media.probe(video)
    rate = nearest_rate(info.fps)
    if abs(eval_rate(rate) - info.fps) > 0.001 * info.fps:
        shown = [t for t in times if t is not None]
        average = (len(shown) - 1) / (shown[-1] - shown[0]) if len(shown) > 1 and shown[-1] > shown[0] else 30.0
        rate = nearest_rate(average)
    audio = ["-map", "0:a:0", "-c:a", "aac"] if info.has_audio else ["-an"]
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-map", "0:v:0", *audio,
                    "-vf", f"fps={rate}:round=down", "-c:v", "libx264", "-crf", "16", "-preset", "veryfast",
                    "-pix_fmt", "yuv420p", str(dst)], check=True, capture_output=True, timeout=900)
    return dst
