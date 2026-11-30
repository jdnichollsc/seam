"""Where a video cuts, from one read of it: every frame small and gray, and the time each was shown.

The cut rules are reimplemented from an open shot detector (credited in the README; no code taken): a hard cut is
a large change far above the change around it, a soft cut (a jump cut or punch-in within one take) a smaller change
that stands alone; a run of changing frames is one cut, unless the picture comes back (a flash) or the change is the
camera moving (the frame before, shifted or zoomed, is the frame after). Seam's own: sharp changes a few frames
apart are judged as one event, and it is a flash only when the picture after it all is the picture before it, so a
white frame between two different dark shots is still a cut.

Known limit: three or more flashes within half a second of a cut read as animation on twos (every other frame
changing), where a cut must stand three times above the flashes; a cut no stronger than them is missed.
"""

from __future__ import annotations

import itertools
import json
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
MOVING, BURSTS, HELD_SHARE = 0.5, 4, (0.25, 0.6)  # animation on twos: >= 4 bursts of change, 25-60 % of frames
# moving (the lower bound is Seam's: two flashes near a cut are 4 bursts too, and hid the cut)
LONG = 3  # a run of changing frames longer than this is a whip or a dissolve, judged as a whole
SAME_TONES = 0.8  # a long run whose tones stay this close to the picture before is the camera moving
FLASH_FRAMES = 4  # frames a flash can last
RETURNED = 0.4  # the picture comes back: within this share of the change ...
SAME = 6.0  # ... and this close in absolute terms (Seam's rule: a white frame between two dark shots is still a cut)
IN_MOTION = 0.15  # a move: the frames either side already change by this share of the change (0.3 in the original
# rules; a jump that stands 4x above a pan rarely has neighbours at 0.3x, so the camera-move test could never apply)
ZOOMS = 0.8 + 0.025 * np.arange(19)  # 0.8 .. 1.25
SHIFTS = (6, 4)  # pixels at 64x36
STEP_SLACK = 0.0015  # seconds a frame may sit off its slot (or one tick of the time base, if coarser)


@dataclass(frozen=True)
class Frames:
    gray: np.ndarray  # (n, 36, 64) uint8 (kept small: 2.3 KB a frame)
    times: list[float | None]  # each frame's presentation time
    fps: float  # the stream's stated rate
    tick: float = 0.0  # one unit of the stream's time base


def read(video: Path, size: tuple[int, int] = SIZE, fps: float | None = None) -> Frames:
    """Every frame of the video, decoded once to small gray pictures, and the time each is shown: the video packets'
    times in display order, read without decoding; when they do not match the frames one for one (a stream-copied
    trim keeps packets it does not show), the decoded frames' own times, at the cost of a second decode."""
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
    tick, shown = _times(video, "packet=pts_time", "packets", "pts_time")
    if len(shown) == n and None not in shown:
        return Frames(gray, sorted(shown), fps, tick)  # type: ignore[arg-type]
    _, shown = _times(video, "frame=best_effort_timestamp_time", "frames", "best_effort_timestamp_time")
    return Frames(gray, shown if len(shown) == n else [None] * n, fps, tick)


def _times(video: Path, entry: str, key: str, field: str) -> tuple[float, list[float | None]]:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", f"stream=time_base:{entry}",
                          "-of", "json", str(video)], capture_output=True, text=True, check=False, timeout=600)
    try:
        d = json.loads(out.stdout or "{}")
    except ValueError:
        return 0.0, []
    num, _, den = (d.get("streams") or [{}])[0].get("time_base", "0/1").partition("/")
    tick = float(num) / float(den) if den and float(den) else 0.0
    times: list[float | None] = []
    for item in d.get(key, []):
        try:
            times.append(float(item[field]))
        except (KeyError, TypeError, ValueError):
            times.append(None)
    return tick, times


def steady(times: list[float | None], fps: float, tick: float = 0.0) -> bool | None:
    """True when frame i is shown i frames at `fps` after the first and each follows the one before by about a
    frame, False when one does not, None when the frames carry no times to tell. Times are rounded to the time base,
    so each may sit a tick off its slot; a dropped frame puts every later one a whole frame off its slot, and a
    dropped or repeated time leaves a gap of two frames or none, all outside the slack even at one tick a frame."""
    if not fps or len(times) < 2 or any(t is None for t in times):
        return None
    step = 1 / fps
    slack = min(max(STEP_SLACK, tick), 0.75 * step)
    first = times[0]
    return (all(abs(t - first - i * step) <= slack for i, t in enumerate(times))  # type: ignore[operator]
            and all(abs(b - a - step) <= min(2 * slack, 0.75 * step) for a, b in itertools.pairwise(times)))  # type: ignore[operator]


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
    bursts = int((moving & ~np.r_[False, moving[:-1]]).sum())
    if around.size and bursts >= BURSTS and HELD_SHARE[0] <= moving.mean() <= HELD_SHARE[1]:
        return max(1.0, _median(around[moving])), HELD_RATIO
    return max(1.0, _median(around)), HARD[1]


def _median(values: np.ndarray) -> float:
    """The upper middle value (0 for none), as the original rules take it."""
    return float(np.sort(values)[len(values) // 2]) if len(values) else 0.0


def _moved(before: np.ndarray, after: np.ndarray) -> float:
    """The smallest mean change left when `before` is zoomed about its centre and shifted to best match `after`."""
    h, w = before.shape
    cy, cx = (h - 1) / 2, (w - 1) / 2
    dys, dxs = np.arange(-SHIFTS[1], SHIFTS[1] + 1), np.arange(-SHIFTS[0], SHIFTS[0] + 1)
    best = float("inf")
    for s in ZOOMS:
        ys = np.clip(np.floor(cy + (np.arange(h)[None, :] - cy - dys[:, None]) / s + 0.5), 0, h - 1).astype(int)  # (dy, h)
        xs = np.clip(np.floor(cx + (np.arange(w)[None, :] - cx - dxs[:, None]) / s + 0.5), 0, w - 1).astype(int)  # (dx, w)
        warped = before[ys[:, None, :, None], xs[None, :, None, :]].astype(np.float32)  # (dy, dx, h, w)
        best = min(best, float(np.abs(warped - after.astype(np.float32)).mean(axis=(2, 3)).min()))
    return best


def _tones(a: np.ndarray, b: np.ndarray) -> float:
    """The share of their gray tones two pictures have in common (0-1), over sixteen tones. A pixel between two
    tones counts for both in proportion, so one gray level moves a sixteenth of a pixel from a tone to the next,
    never a whole pixel across an edge."""
    return float(np.minimum(_spread(a), _spread(b)).sum()) / a.size


def _spread(picture: np.ndarray) -> np.ndarray:
    at = np.clip(picture.astype(np.float32).ravel() / 16 - 0.5, 0, 15)  # where a pixel sits among the tones' centres
    low = np.floor(at).astype(int)
    return np.bincount(low, 1 - (at - low), 16) + np.bincount(np.minimum(low + 1, 15), at - low, 16)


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
        soft = (d[i] >= SOFT[0] and d[i] >= SOFT[1] * max(1.0, _median(around))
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

    def returns(c: int, e: int) -> int | None:
        """The frame, from e to a flash's length after it, where the picture before frame c is back (None: it is
        not). The last frame stands in when the video ends first."""
        back = RETURNED * float(d[c:e + 1].max())
        return next((min(e + k, n - 1) for k in range(0 if e > c else 1, FLASH_FRAMES + 1)
                     if (x := _diff(gray[c - 1], gray[min(e + k, n - 1)])) < back and x <= SAME), None)

    def past(back_at: int, start: int) -> int:
        """The first run from `start` on that is not part of a flash whose picture is back at frame `back_at`: the
        change into that frame belongs to the flash; a change right after it does not."""
        m = next((m for m in range(start, len(runs)) if runs[m][-1] >= back_at), len(runs))
        if m < len(runs) and runs[m][0] <= back_at:
            runs[m] = [f for f in runs[m] if f > back_at]
            m += not runs[m]
        return m

    i = 0
    while i < len(runs):
        c, e = runs[i][0], runs[i][-1]  # frames c..e each changed sharply from the one before
        change = float(d[c:e + 1].max())
        if len(runs[i]) > LONG:
            held = _typical(np.r_[d[max(1, c - NEIGHBOURS):c], d[e + 1:e + 1 + NEIGHBOURS]])[1] == HELD_RATIO
            if held or all(_tones(gray[c - 1], gray[k]) >= SAME_TONES for k in range(c, min(e + 2, n))):
                not_cuts.append(NotCut(c, "move"))
                i += 1
                continue
        # a flash: the picture before is back a few frames after this change, or after the changes that follow it
        # within a flash's length (a flash goes up and comes down; flashes and strobes follow each other)
        j, at = i, returns(c, e)
        while at is None and j + 1 < len(runs) and runs[j + 1][0] - runs[j][-1] <= FLASH_FRAMES:
            j += 1
            at = returns(c, runs[j][-1])
        if at is not None:
            not_cuts.append(NotCut(c, "flash"))
            i = past(at, j + 1)
            continue
        if j == i and c - 1 >= 1 and e + 1 < n and min(d[c - 1], d[e + 1]) >= IN_MOTION * change \
                and _moved(gray[c - 1], gray[e]) < RETURNED * change:
            not_cuts.append(NotCut(c, "move"))
            i += 1
            continue
        # a flash that ends in this same run of changes: the cut is where the picture before was last seen
        seen = [f for f in range(c, e) if (x := _diff(gray[c - 1], gray[f])) < RETURNED * change and x <= SAME]
        if seen:
            not_cuts.append(NotCut(c, "flash"))
            c = seen[-1] + 1
        cuts.append(Cut(c, e - c + 1, float(d[c:e + 1].max())))
        # the changes right after it: a flash of their own (its picture comes back), or still this cut settling
        # (a flash that lands on the cut), which is not a second cut
        m = i + 1
        while m <= j:
            at = returns(runs[m][0], runs[m][-1])
            if at is not None:
                not_cuts.append(NotCut(runs[m][0], "flash"))
            m = past(at, m + 1) if at is not None else m + 1
        i = max(m, j + 1)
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
    nearest its average. Each output frame shows the picture on screen at its time: a change between two slots appears at the later one,
    never before it was shown."""
    info = media.probe(video)
    rate = nearest_rate(info.fps)
    if abs(eval_rate(rate) - info.fps) > 0.001 * info.fps:
        shown = [t for t in times if t is not None]
        average = (len(shown) - 1) / (shown[-1] - shown[0]) if len(shown) > 1 and shown[-1] > shown[0] else 30.0
        rate = nearest_rate(average)
    audio = ["-map", "0:a:0", "-c:a", "aac"] if info.has_audio else ["-an"]
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-map", "0:v:0", *audio,
                    "-vf", f"fps={rate}:round=up", "-c:v", "libx264", "-crf", "16", "-preset", "veryfast",
                    "-pix_fmt", "yuv420p", str(dst)], check=True, capture_output=True, timeout=900)
    return dst
