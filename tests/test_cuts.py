"""Cuts from one read of a video: hard and soft cuts, flashes, camera moves, dissolves, and frame times."""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import pytest

from seam import cuts, media, remake


def _flat(*levels_and_counts: tuple[float, int]) -> np.ndarray:
    return np.concatenate([np.full((n, 36, 64), v, np.float32) for v, n in levels_and_counts])


def _texture(seed: int = 0, h: int = 60, w: int = 160) -> np.ndarray:
    """A smooth picture larger than a frame, so it can be panned and zoomed."""
    rng = np.random.default_rng(seed)
    small = rng.uniform(0, 255, (h // 10 + 2, w // 10 + 2))
    ys, xs = np.linspace(0, small.shape[0] - 1.001, h), np.linspace(0, small.shape[1] - 1.001, w)
    y0, x0 = ys.astype(int), xs.astype(int)
    fy, fx = (ys - y0)[:, None], (xs - x0)[None, :]
    a, b = small[y0][:, x0], small[y0][:, x0 + 1]
    c, d = small[y0 + 1][:, x0], small[y0 + 1][:, x0 + 1]
    return ((a * (1 - fx) + b * fx) * (1 - fy) + (c * (1 - fx) + d * fx) * fy).astype(np.float32)


def _ffmpeg(*args: str) -> None:
    try:
        media._ensure_ffmpeg()
    except RuntimeError:
        pytest.skip("ffmpeg not installed")
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True, capture_output=True)


# -- the rules -----------------------------------------------------------------------------------
def test_a_hard_cut_is_found_on_its_frame():
    found, _ = cuts.find(_flat((40, 30), (160, 30)))
    assert [c.frame for c in found] == [30]


def test_a_small_change_that_stands_alone_is_a_soft_cut():
    found, _ = cuts.find(_flat((100, 30), (111, 30)))  # 11 levels: under a hard cut, alone in a still shot
    assert [c.frame for c in found] == [30]


def test_a_flash_that_returns_is_not_a_cut_but_one_between_two_shots_is():
    found, not_cuts = cuts.find(_flat((30, 30), (250, 1), (30, 30)))
    assert found == [] and [(n.frame, n.kind) for n in not_cuts] == [(30, "flash")]
    found, _ = cuts.find(_flat((0, 30), (255, 1), (15, 30)))  # black, a white frame, navy: a cut under the flash
    assert [c.frame for c in found] == [30]


def test_a_dissolve_is_not_a_cut():
    ramp = np.linspace(50, 146, 26)[1:-1]
    gray = np.concatenate([_flat((50, 30)), np.stack([np.full((36, 64), v, np.float32) for v in ramp]), _flat((146, 30))])
    assert cuts.find(gray)[0] == []


def test_a_camera_move_is_not_a_cut_but_a_punch_in_from_a_still_is():
    big = _texture()
    xs = [*range(12), 17, *range(18, 30)]  # a pan of 1 px a frame that jumps 6 px once
    found, not_cuts = cuts.find(np.stack([big[10:46, 10 + x:74 + x] for x in xs]))
    assert found == [] and [(n.frame, n.kind) for n in not_cuts] == [(12, "move")]
    still = big[10:46, 10:74]
    moved = big[12:48, 13:77]  # 3 px right, 2 down
    assert cuts._moved(still, moved) < 0.2 * cuts._diff(still, moved)  # explained, up to the new edges
    tight = np.kron(still[9:27, 16:48], np.ones((2, 2), np.float32))  # the middle, twice as big
    found, _ = cuts.find(np.concatenate([np.repeat(still[None], 20, 0), np.repeat(tight[None], 20, 0)]))
    assert [c.frame for c in found] == [20]  # a punch-in out of a still picture stays a cut


def test_steady_times():
    assert cuts.steady([i / 30 for i in range(90)], 30.0) is True
    assert cuts.steady([round(i / 30, 4) for i in range(90)], 30.0) is True  # printed to a few digits
    assert cuts.steady([i / 30 + (0.02 if i > 40 else 0) for i in range(90)], 30.0) is False
    assert cuts.steady([0.0, None, 2 / 30], 30.0) is None
    assert cuts.nearest_rate(29.9) == "30000/1001" and cuts.nearest_rate(24.2) == "24"


# -- reading a file ------------------------------------------------------------------------------
def test_read_gives_every_frame_and_its_time(tmp_path: Path):
    clip = tmp_path / "cfr.mp4"
    _ffmpeg("-f", "lavfi", "-i", "testsrc=duration=2:size=160x96:rate=30", "-c:v", "libx264", "-bf", "3",
            "-pix_fmt", "yuv420p", str(clip))
    f = cuts.read(clip)
    assert f.gray.shape == (60, 36, 64) and f.fps == 30 and cuts.steady(f.times, f.fps) is True


def test_a_variable_rate_video_is_read_as_a_constant_copy(tmp_path: Path):
    clip = tmp_path / "vfr.mp4"
    _ffmpeg("-f", "lavfi", "-i", "color=c=black:s=160x96:r=30:d=2", "-f", "lavfi", "-i", "color=c=white:s=160x96:r=30:d=2",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0,select='not(between(n,20,25))'",
            "-fps_mode", "passthrough", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip))
    assert cuts.steady(cuts.read(clip).times, media.probe(clip).fps) is False
    with pytest.raises(ValueError, match="variable frame rate"):
        remake.analyze(clip)
    found = remake.analyze(clip, tmp_path / "work")
    assert Path(found["video"]).is_file() and "variable frame rate" in found["notes"][0]
    assert len(found["shots"]) == 2 and abs(found["shots"][1]["start"] - 2.0) <= 1.5 / 30  # the white starts at 2 s in both
    copy = Path(found["video"])
    assert cuts.steady(cuts.read(copy).times, media.probe(copy).fps) is True


def test_shots_carry_their_frames(tmp_path: Path):
    clip = tmp_path / "two.mp4"
    _ffmpeg("-f", "lavfi", "-i", "color=c=black:s=160x96:r=24:d=1", "-f", "lavfi", "-i", "color=c=white:s=160x96:r=24:d=1.5",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0", "-pix_fmt", "yuv420p", str(clip))
    shots = remake.analyze(clip)["shots"]
    assert [(s["start_frame"], s["end_frame"]) for s in shots] == [(0, 24), (24, 60)]
