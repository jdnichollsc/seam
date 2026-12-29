"""Where a video cuts, from one read of it: every frame small and gray, and the time each was shown.

The cut rules are reimplemented from an open shot detector (credited in the README; no code taken): a hard cut is
a large change far above the change around it, a soft cut (a jump cut or punch-in within one take) a smaller change
that stands alone. Seam's own rules for what comes and goes around a cut:

- Two pictures closer than SAME are the same picture: SAME is the smallest change that can be a cut.
- A flash lasts less than the shortest shot: 4 frames at 24 fps, 11 at 60 (`flash_frames`).
- Changes of SAME or more that also change the picture's tones, at most a flash apart, are taken together (a
  picture that keeps its tones while it changes is moving, and does not link them). Of these, the ones up to the
  last frame that still shows the picture before them, and the ones after the first frame that then shows the
  picture they end on, came and went (a flash, a glitch, a strobe), with every change between them: they are not
  cuts, and not motion either, so they neither hide a cut next to them nor read as animation on twos.
- Of what is left, the changes that stand out (hard or soft): a long run of changing frames that keeps its gray
  tones is the camera moving (a whip), and joins nothing. The others, each at most a flash from the next, are one
  event. It is not a cut when it leaves the picture that was there before it, as it was (some frame up to a
  flash's length after it) or as the camera's own movement left it (the frame before, shifted or zoomed, explains
  the frame it ends on while the picture was already moving: a jump in a pan, a flash over one). Otherwise it is
  one cut, after the last of its frames that still shows the picture before; at its first change when none does
  (a white frame between two shots starts the new one).

Beyond the cuts: `spans` finds where a shot seems to change picture gradually (a dissolve, a whip, smoke): hints
only, since it takes some camera moves for one; `own_frame` keeps a shot's still out of the flashes and gradual changes found in it.

Known limits: cuts less than a flash apart are one cut, a chain of them (or of jumps that stand out like cuts)
one event, and so are the cuts under a strobe that runs across several shots; a loop between two pictures is a
strobe, and where it stops on the other picture is a cut; a stretch in which every frame changes its tones (flat
colours, a strobe-lit scene) that returns to the very picture before it is a glitch, however long; a flash over
a picture that moves further than the shift search reaches (a tenth of the frame) between the frames either side
of it is a cut; a whip in which the exposure of half the picture moves by seven gray levels or more is a cut.
From the original rules: a change is measured against the median change of the
half second around it, so a cut into or out of footage that moves fast is missed when it does not stand four
times above that motion, a cut whose own glitch and its neighbours' fill half of that half second can land on
a later frame of the glitch, and a glitch whose pictures each last two frames reads as animation on twos.
"""

from __future__ import annotations

import itertools
import json
import math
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
FLASH_FRAMES = 4  # frames a flash can last at 24 fps (`flash_frames` for another rate): sharp changes this close
# together are one event
SAME = SOFT[0]  # two pictures closer than this are the same picture: no smaller change can be a cut
EXPLAINED = 0.4  # a move: the frame before, shifted or zoomed, comes within this share of the change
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


def _moved(before: np.ndarray, after: np.ndarray, coarse: bool = False) -> float:
    """The smallest mean change left when `before` is zoomed about its centre and shifted to best match `after`.
    `coarse`: searched at half the size, a twelfth of the work, for a test run on every stretch of a video."""
    reach = SHIFTS
    if coarse:
        before, after = (x.astype(np.float32).reshape(x.shape[0] // 2, 2, x.shape[1] // 2, 2).mean(axis=(1, 3)) for x in (before, after))
        reach = (SHIFTS[0] // 2, SHIFTS[1] // 2)
    h, w = before.shape
    cy, cx = (h - 1) / 2, (w - 1) / 2
    dys, dxs = np.arange(-reach[1], reach[1] + 1), np.arange(-reach[0], reach[0] + 1)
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


def flash_frames(fps: float, shortest: float) -> int:
    """The most frames a flash can last at `fps`: one fewer than the shortest shot (`shortest` seconds) takes, so a
    picture shown for less than a shot is a flash at any frame rate (4 frames at 24 fps, 5 at 30, 11 at 60)."""
    return max(1, math.ceil(shortest * fps - 1e-6) - 1)


def _transient(gray: np.ndarray, d: np.ndarray, flash: int) -> np.ndarray:
    """The changes that are a flash, a glitch or a strobe rather than a change of picture. Changes of SAME or more
    that also change the picture's tones (a picture that keeps its tones while it changes is moving), at most a
    flash apart, are taken together, with the picture before them and the picture they end on: the ones up to the
    last frame that still shows the first (looked for a flash's length past them, for one that fades), and the ones
    after the first frame that then shows the second, came and went."""
    n = len(gray)
    gone = np.zeros(n, bool)
    sharp = [j for j in np.flatnonzero(d >= SAME).tolist() if _tones(gray[j - 1], gray[j]) < SAME_TONES]
    group: list[int] = []
    for j in [*sharp, n + flash + 1]:  # the last one closes the group before it
        if group and j - group[-1] > flash:
            c, e = group[0], group[-1]
            old = max((f for f in range(c, min(e + flash, n - 1) + 1) if _diff(gray[c - 1], gray[f]) < SAME), default=c - 1)
            new = next((f for f in range(old + 1, e + 1) if _diff(gray[e], gray[f]) < SAME), e)
            for f in range(c, e + 1):  # every change in between, the ones that keep their tones too
                gone[f] = d[f] >= SAME and (f <= old or f > new)
            group = []
        group.append(j)
    return gone


@dataclass(frozen=True)
class Cut:
    frame: int  # the first frame of the new shot
    frames: int  # how many frames the change took
    change: float


@dataclass(frozen=True)
class NotCut:
    frame: int
    kind: str  # "flash" or "move"


def find(gray: np.ndarray, flash: int = FLASH_FRAMES) -> tuple[list[Cut], list[NotCut]]:
    """The cuts in a run of small gray frames, and the large changes that are not cuts. `flash`: the most frames a
    flash lasts at the video's frame rate (`flash_frames`)."""
    n = len(gray)
    d = _changes(gray)
    gone = _transient(gray, d, flash)
    quiet = np.where(gone, 0.0, d)  # what came and went is not motion: the rest is measured against this
    hits = []
    for i in np.flatnonzero((d >= SAME) & ~gone).tolist():
        around = np.r_[quiet[max(1, i - NEIGHBOURS):i], quiet[i + 1:i + 1 + NEIGHBOURS]]
        typical, ratio = _typical(around)
        hard = d[i] >= HARD[0] and d[i] >= ratio * typical
        soft = (d[i] >= SOFT[0] and d[i] >= SOFT[1] * max(1.0, _median(around))
                and d[i] >= SOFT[2] * max(1.0, float(around.max()) if around.size else 0.0))
        if hard or soft:
            hits.append(i)
    flashes = np.flatnonzero(gone).tolist()
    not_cuts = [NotCut(j, "flash") for k, j in enumerate(flashes) if not k or j - flashes[k - 1] > flash]
    runs: list[list[int]] = []  # hits on consecutive frames
    for i in hits:
        if runs and i - runs[-1][-1] == 1:
            runs[-1].append(i)
        else:
            runs.append([i])
    events: list[list[int]] = []  # the rest, each at most a flash from the next, are one event: one cut at most
    for run in runs:
        c, e = run[0], run[-1]
        if len(run) > LONG:  # a long run in which every frame changes: a whip, a dissolve
            held = _typical(np.r_[quiet[max(1, c - NEIGHBOURS):c], quiet[e + 1:e + 1 + NEIGHBOURS]])[1] == HELD_RATIO
            if held or all(_tones(gray[c - 1], gray[k]) >= SAME_TONES for k in range(c, min(e + 2, n))):
                not_cuts.append(NotCut(c, "move"))  # the camera moving: it joins nothing to anything
                continue
        if events and c - events[-1][-1] <= flash:
            events[-1] += run
        else:
            events.append(run)
    cuts = []
    for hit in events:
        c, e = hit[0], hit[-1]
        before = gray[c - 1]
        # it leaves the picture that was there before it: some frame from its last change to a flash's length after
        back = any(_diff(before, gray[k]) < SAME for k in range(e, min(e + flash, n - 1) + 1))
        # or the camera's own movement explains what it leaves (a jump in a pan, a flash over one): the picture was
        # already moving either side, and the frame before, shifted or zoomed, is the frame after
        net = min(_diff(before, gray[e]), float(d[hit].max()))
        moved = (not back and c >= 2 and e + 1 < n and min(quiet[c - 1], quiet[e + 1]) >= IN_MOTION * net
                 and _moved(before, gray[e]) < EXPLAINED * net)
        if back or moved:
            not_cuts.append(NotCut(c, "move" if moved and len(hit) == 1 else "flash"))
            continue
        # one cut, after the last frame of the event that still shows the picture before (a glitch longer than a
        # flash, then the shot for a frame or two, then the cut)
        seen = [f for f in range(c, e) if _diff(before, gray[f]) < SAME]
        if seen:
            not_cuts.append(NotCut(c, "flash"))
            c = seen[-1] + 1
        cuts.append(Cut(c, e - c + 1, float(d[c:e + 1].max())))
    return cuts, sorted(not_cuts, key=lambda x: x.frame)


STEADY_SECONDS = 0.5  # a picture that is still itself this much later is steady
SPAN_SECONDS = 5.0  # a hand-off lasts this long at most: a longer stretch between two steady pictures is a shot
FLARE_SECONDS = 2.0  # a burst of light the picture comes back from lasts this long at most
JOIN_SECONDS = 1.0  # two hand-offs with less than this of steady picture between them are one (smoke that hangs)
HANDOFF = 2 * SOFT[0]  # the pictures either side of a hand-off are this far apart: under it, something in the shot moved
LIT = SOFT[0] / 2  # two pictures this close once brightness and contrast are taken out differ in light only
EDGE = 3.0  # a hand-off starts at the first frame this far from the steady picture before it, and ends likewise
BLEND = 0.25  # a dissolve: every frame of it is a mix of the two pictures to within this share of their difference


@dataclass(frozen=True)
class Span:
    start: int  # the first frame of the hand-off
    end: int  # the first frame after it
    kind: str  # "dissolve" (every frame a mix of the two pictures) or "transition" (anything else)
    change: float  # how far apart the pictures either side are


def _alike(a: np.ndarray, b: np.ndarray) -> bool:
    """The same picture: as it was, as the camera's own movement left it (a pan, a push-in), or lit differently."""
    change = _diff(a, b)
    return change < SAME or _lit(a, b) < LIT or _moved(a, b, coarse=True) < EXPLAINED * change


def _lit(a: np.ndarray, b: np.ndarray) -> float:
    """How far apart two pictures are once each one's brightness and contrast are taken out."""
    x, y = a.astype(np.float32), b.astype(np.float32)
    spread = (float(x.std()) + float(y.std())) / 2
    if spread < 1.0:
        return _diff(a, b)  # two flat pictures: nothing to tell a change of light from a change of picture
    x, y = (x - x.mean()) / max(float(x.std()), 1.0), (y - y.mean()) / max(float(y.std()), 1.0)
    return float(np.abs(x - y).mean()) * spread


def _along(picture: np.ndarray, first: np.ndarray, step: np.ndarray) -> float:
    """How far `picture` is on the way from `first` to `first + step`: 0 at one, 1 at the other."""
    return float(((picture - first) * step).sum() / (step * step).sum())


def _camera(gray: np.ndarray, i: int, near: int, limit: int) -> bool:
    """Whether the camera's movement explains how the picture changes from frame `i` on: looked at over `near`
    frames, or over as many more (`limit` at most) as a slow move takes to change the picture enough to tell; failing
    that over `limit` frames, where a move of a fraction of a pixel a frame has gone far enough to follow."""
    m = min(near, limit)
    while m < limit and _diff(gray[i], gray[i + m]) < EDGE:
        m = min(2 * m, limit)
    for reach in dict.fromkeys((m, limit)):
        change = _diff(gray[i], gray[i + reach])
        if change >= EDGE and _moved(gray[i], gray[i + reach], coarse=True) < EXPLAINED * change:
            return True
    return False


def spans(gray: np.ndarray, fps: float, cut_frames: list[int] | tuple[int, ...] = (), brief: int = FLASH_FRAMES + 1) -> list[Span]:
    """The gradual hand-offs between the cuts: a stretch of at most SPAN_SECONDS with a steady picture either side
    of it (the same picture half a second on; a pan or a push-in, where the frame a moment later is this one
    shifted or zoomed, is steady too), the two pictures different. A shot's first and last frames count as steady
    when the picture holds for `brief` frames (the shortest shot), so a hand-off that starts a moment after a cut,
    or after the video's first frame, is found.
    Looked for only between two cuts, so a cut is never a hand-off."""
    n = len(gray)
    k = max(2, round(STEADY_SECONDS * fps))
    stride = max(1, k // 3)
    near = max(1, stride // 2)
    out: list[Span] = []
    for a, b in itertools.pairwise([0, *cut_frames, n]):
        if b - a <= 2 * brief:
            continue
        steady = np.zeros(n, bool)
        for i in range(a, b - k, stride):
            if _diff(gray[i], gray[i + k]) < SAME or _lit(gray[i], gray[i + k]) < LIT:
                steady[i:i + k + 1] = True  # the same picture half a second on
                continue
            if _camera(gray, i, near, k):  # it moves, and the camera's movement explains it: a pan, a push-in
                steady[i:i + stride + 1] = True
        if _diff(gray[a], gray[a + brief - 1]) < SAME:
            steady[a] = True
        if _diff(gray[b - 1], gray[b - brief]) < SAME:
            steady[b - 1] = True
        at = (np.flatnonzero(steady[a:b]) + a).tolist()
        gaps = [[p, q] for p, q in itertools.pairwise(at) if q - p >= 2]  # the last steady frame before, the first after
        i = 0
        while i < len(gaps) - 1:  # a picture that holds for a moment between two gaps
            (p, q), (p2, q2) = gaps[i], gaps[i + 1]
            if q2 - p <= FLARE_SECONDS * fps and _alike(gray[p], gray[q2]):
                del gaps[i:i + 2]  # out to it and back: a flare, a burst of light
            elif p2 - q < JOIN_SECONDS * fps and q2 - p <= SPAN_SECONDS * fps and not _alike(gray[p], gray[q2]):
                gaps[i:i + 2] = [[p, q2]]  # on to a third picture: one hand-off (smoke that hangs for a moment)
            else:
                i += 1
        seeds = [(p, q, False) for p, q in gaps]
        runs = np.flatnonzero(np.diff(np.r_[False, steady[a:b], False].astype(np.int8))) + a
        bounds = [(int(u), int(v) - 1) for u, v in zip(runs[::2], runs[1::2])]  # each steady stretch, first and last frame
        seeds += [(u, v, True) for u, v in bounds if v - u > k]  # a dissolve too slow to leave a gap
        for p, q, slow in sorted(seeds):
            if _diff(gray[p], gray[q]) < HANDOFF or _alike(gray[p], gray[q]):
                continue  # movement inside one shot, a flare that returns
            if slow and sum(_camera(gray, f, near, q - f) for f in (p, p + (q - p) // 3, p + 2 * (q - p) // 3)) >= 2:
                continue  # a slow camera move over a soft picture, which looks like a mix of its two ends
            first, last = p, q
            lo = max([u for u, v in bounds if u <= p <= v] or [p])  # how far back the picture before is steady
            hi = min([v for u, v in bounds if u <= q <= v] or [q])
            while True:  # the steady frames next to the gap may be the hand-off's own first and last: step out of it
                x, y = gray[p].astype(np.float32), gray[q].astype(np.float32)
                step = y - x
                if p - k >= lo and _along(gray[p - k], x, step) < -0.05:
                    p -= k
                elif q + k <= hi and _along(gray[q + k], x, step) > 1.05:
                    q += k
                else:
                    break
            change = _diff(gray[p], gray[q])
            way = [_along(gray[f], x, step) for f in range(p, q + 1)]
            start = p + max(i for i, t in enumerate(way) if t < 0.04) + 1  # after the last frame that is still the first
            end = p + min(i for i in range(len(way)) if min(way[i:]) > 0.96)  # the first from which it is the second
            mixed = max((float(np.abs(gray[f] - (x + min(max(way[f - p], 0.0), 1.0) * step)).mean()) for f in range(start, end)),
                        default=change)
            kind = "dissolve" if mixed < BLEND * change else "transition"
            if kind == "transition":  # not a mix of the two: from where it leaves the first picture to where it is the second
                if slow:
                    continue
                start = next(f for f in range(first + 1, last + 1) if _diff(gray[first], gray[f]) >= EDGE)
                end = next(f for f in range(last - 1, first - 1, -1) if _diff(gray[last], gray[f]) >= EDGE) + 1
            if end <= start or end - start > SPAN_SECONDS * fps or any(o.start < end and start < o.end for o in out):
                continue
            out.append(Span(start, end, kind, change))
    return sorted(out, key=lambda o: o.start)


def handoffs(gray: np.ndarray, fps: float, shortest: float) -> tuple[list[Cut], list[Span], list[NotCut]]:
    """Where one shot hands off to the next: the cuts (as `find` gives them), the gradual hand-offs between them,
    and the large changes that are neither. A burst of light that fades back is a cut here, as before: told apart
    from a cut to a shot that fades or dissolves back, an object that leaves the frame, or a fade to black and up,
    only by guesswork."""
    flash = flash_frames(fps, shortest)
    found, not_cuts = find(gray, flash)
    return found, spans(gray, fps, [c.frame for c in found], flash + 1), not_cuts


def own_frame(gray: np.ndarray, start: int, end: int, at: int, skip: list[tuple[int, int]] | tuple[()] = (),
              ahead: int = 0) -> int:
    """The frame of `start`..`end` (excluded) to show a shot by: `at`, or the first frame after it (failing that,
    before it) outside `skip` (frame ranges, end excluded: the flashes and gradual changes found in the shot) with
    at least half the contrast of the shot's sharpest frames and about the contrast of the `ahead` frames after it.
    A flat frame (black, a white flash) is not the shot's picture, and one still gaining contrast is a fade in.
    The steadiest frame is not looked for: in a shot that moves it is a fade, a blend or a held leftover."""
    if end - start < 1:
        return start
    at = min(max(at, start), end - 1)
    spread = np.array([gray[f].std() for f in range(start, end)])
    shown = spread[spread > 1]  # frames that show a picture at all: a long black tail must not lower the bar
    flat = float(np.percentile(shown, 90)) / 2 if shown.size else 0.0
    order = [*range(at, end), *range(at - 1, start - 1, -1)]
    free = [f for f in order if not any(a <= f < b for a, b in skip)] or order
    full = [f for f in free if spread[f - start] >= flat]

    def risen(f: int) -> bool:  # half the contrast is the middle of a fade in: wait until it stops rising
        after = spread[f - start + 1:f - start + 1 + ahead]
        return not after.size or spread[f - start] >= 0.95 * float(np.median(after))

    return next((f for f in full if risen(f)), (full or free)[0])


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
