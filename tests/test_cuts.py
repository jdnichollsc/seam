"""Cuts from one read of a video: hard and soft cuts, flashes, camera moves, dissolves, and frame times."""

from __future__ import annotations

import itertools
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
    assert cuts.steady([0, 0.04, 0.12, 0.16], 25.0, 0.04) is False  # a dropped frame, one tick a frame (AVI)
    assert cuts.steady([i * 0.04 for i in range(50)], 25.0, 0.04) is True
    for num, den in ((24000, 1001), (30000, 1001), (60000, 1001), (24, 1), (25, 1), (60, 1)):  # rounded times
        for digits in (3, 2):  # a time base of 1 ms, 10 ms
            times = [round(i * den / num, digits) for i in range(600)]
            assert cuts.steady(times, num / den, 10.0 ** -digits) is True
        dropped = [round(i * den / num, 3) for i in range(600) if i != 300]
        assert cuts.steady(dropped, num / den, 0.001) is False
    assert cuts.steady([i / 29.97 for i in range(3000)], 30.0) is False  # not the rate it states: frames drift
    coarse = [round(0.0049 + i * 1001 / 60000, 2) for i in range(600)]
    assert cuts.steady(coarse, 60000 / 1001, 0.01) is True
    coarse[10] = coarse[9]  # two frames at one time
    assert cuts.steady(coarse, 60000 / 1001, 0.01) is False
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


# -- found in review -----------------------------------------------------------------------------
@pytest.mark.parametrize("length", [1, 2, 3, 4])
def test_a_flash_of_up_to_four_frames_leaves_no_cut_on_the_way_back(length: int):
    found, not_cuts = cuts.find(_flat((30, 30), (250, length), (30, 30)))
    assert found == [] and {n.kind for n in not_cuts} == {"flash"}


def test_a_flash_that_returns_on_the_last_frame_is_not_a_cut():
    assert cuts.find(_flat((30, 30), (250, 2), (30, 1)))[0] == []


def test_a_ramp_into_a_flash_does_not_hide_the_cut_under_it():
    levels = [(0, 30), *[(v, 1) for v in (9, 18, 27, 36, 45, 54)], (255, 1), (18, 30)]  # 18 was seen 5 frames before
    assert [c.frame for c in cuts.find(_flat(*levels))[0]] == [36]


def test_a_flash_that_settles_on_another_picture_is_a_cut():
    found, _ = cuts.find(_flat((0, 30), (255, 1), (0, 1), (40, 30)))  # back to black for a frame, then a new shot
    assert [c.frame for c in found] == [32]
    found, _ = cuts.find(_flat((0, 30), (255, 2), (40, 30)))  # no frame of black in between: the cut is under the flash
    assert [c.frame for c in found] == [30]


def test_a_single_frame_is_not_called_variable_rate(tmp_path: Path):
    clip = tmp_path / "one.mp4"
    _ffmpeg("-f", "lavfi", "-i", "color=c=red:s=160x96:r=30", "-frames:v", "1", "-pix_fmt", "yuv420p", str(clip))
    assert len(remake.analyze(clip)["shots"]) == 1


def test_animation_on_twos_is_measured_against_its_moving_frames():
    levels = [100, 110, 110, 120, 120, 140, 150, 150, 160, 160]  # every other frame repeats; one step is twice the rest
    assert cuts.find(_flat(*[(v, 1) for v in levels]))[0] == []


@pytest.mark.parametrize("fps", [24, 25, 30, 60])
def test_a_hard_cut_is_on_its_frame_at_any_rate(tmp_path: Path, fps: int):
    clip = tmp_path / "two.mp4"
    _ffmpeg("-f", "lavfi", "-i", f"testsrc=s=160x96:r={fps}:d=1", "-f", "lavfi", "-i", f"testsrc2=s=160x96:r={fps}:d=1",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0", "-pix_fmt", "yuv420p", str(clip))
    shots = remake.analyze(clip)["shots"]
    assert [(s["start_frame"], s["end_frame"]) for s in shots] == [(0, fps), (fps, 2 * fps)]


def _three_shots(dst: Path, frames: list[int]) -> Path:
    colours = ("black", "white", "navy")
    inputs = [x for i, n in enumerate(frames) for x in ("-f", "lavfi", "-i", f"color=c={colours[i]}:s=160x96:r=30:d={n / 30}")]
    _ffmpeg(*inputs, "-f", "lavfi", "-i", f"sine=d={sum(frames) / 30}", "-filter_complex",
            "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]", "-map", "[v]", "-map", "3:a", "-pix_fmt", "yuv420p", "-c:a", "aac", str(dst))
    return dst


def test_footage_is_cut_to_the_frame_when_the_picture_starts_after_the_sound(tmp_path: Path):
    frames = [31, 46, 60]
    plain = _three_shots(tmp_path / "plain.mp4", frames)
    late = tmp_path / "late.mp4"  # the same picture, half a second after the file (and its sound) starts
    _ffmpeg("-itsoffset", "0.5", "-i", str(plain), "-i", str(plain), "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", str(late))
    assert media.probe(late).lead == pytest.approx(0.5, abs=0.05)
    made = remake.draft(late, remake.analyze(late)["shots"], tmp_path / "work", footage=True)
    for shot, n, level in zip(made["shots"], frames, (16, 235, 30)):
        gray = cuts.read(Path(shot["clip"])).gray
        means = gray.reshape(len(gray), -1).mean(axis=1)
        assert len(gray) == n and means.max() - means.min() < 3 and abs(means.mean() - level) < 25  # one colour only


def test_a_constant_copy_never_shows_a_picture_before_it_was_shown(tmp_path: Path):
    clip = tmp_path / "offgrid.mkv"  # white from 1.020 s: between two slots at 30 fps
    _ffmpeg("-f", "lavfi", "-i", "color=c=black:s=160x96:r=30:d=1", "-f", "lavfi", "-i", "color=c=white:s=160x96:r=30:d=1",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0,setpts='PTS+if(gte(N,30),0.020/TB,0)'",
            "-fps_mode", "passthrough", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip))
    f = cuts.read(clip)
    assert cuts.steady(f.times, f.fps, f.tick) is False
    copy = cuts.constant_copy(clip, tmp_path / "copy.mp4", f.times)
    g = cuts.read(copy)
    first_white = int(np.argmax(g.gray.reshape(len(g.gray), -1).mean(axis=1) > 128))
    assert first_white == 31  # the slot at 1.033 s, not the one at 1.000 s


def test_frame_times_are_read_from_the_frames_when_packets_do_not_match(tmp_path: Path):
    src = tmp_path / "src.mp4"
    _ffmpeg("-f", "lavfi", "-i", "testsrc=s=160x96:r=30:d=4", "-c:v", "libx264", "-g", "60", "-pix_fmt", "yuv420p", str(src))
    trimmed = tmp_path / "trimmed.mp4"  # a stream copy from mid-GOP keeps packets it does not show
    _ffmpeg("-ss", "1.3", "-i", str(src), "-c", "copy", str(trimmed))
    f = cuts.read(trimmed)
    assert None not in f.times and cuts.steady(f.times, f.fps, f.tick) is True


def test_a_strobe_of_several_levels_is_not_a_cut():
    assert cuts.find(_flat((30, 30), (250, 1), (100, 1), (250, 1), (100, 2), (30, 30)))[0] == []
    assert cuts.find(_flat((30, 30), (250, 2), (100, 1), (250, 1), (100, 1), (250, 1), (30, 30)))[0] == []


def test_a_cut_right_after_a_flash_is_kept():
    found, _ = cuts.find(_flat((30, 30), (250, 2), (30, 1), (120, 30)))  # back for one frame, then a new shot
    assert [c.frame for c in found] == [33]


def test_two_flashes_before_a_cut_do_not_hide_it():
    found, _ = cuts.find(_flat((20, 25), (255, 4), (20, 4), (70, 9), (255, 2), (70, 30)))
    assert [c.frame for c in found] == [33]


def test_flashes_back_to_back_and_at_the_very_end_are_not_cuts():
    assert cuts.find(_flat((30, 30), (250, 1), (30, 1), (150, 3), (30, 30)))[0] == []
    assert cuts.find(_flat((30, 30), (250, 1), (30, 1)))[0] == []


def test_a_cut_followed_at_once_by_a_flash_keeps_the_cut():
    found, _ = cuts.find(_flat((30, 30), (120, 1), (250, 1), (120, 30)))
    assert [c.frame for c in found] == [30]


SHOTS, FLASHES = (20, 70, 120, 170), (0, 45, 95, 145, 220, 255)  # every flash is 25 levels or more from every shot


def _disturbance(rng: np.random.Generator, shot: int, on_cut: bool = False) -> list[tuple[int, int]]:
    """Frames that are not the shot: a flash (one picture, up to 4 frames), a glitch (2-4 pictures, or 5-6, longer
    than a flash; a frame each) or, inside a shot only, a strobe (a flash that alternates with the shot)."""
    kind = str(rng.choice(["flash", "glitch", "long glitch", "strobe"], p=[0.6, 0.3, 0.1, 0] if on_cut else [0.45, 0.25, 0.1, 0.2]))
    if kind == "flash":
        return [(int(rng.choice(FLASHES)), int(rng.integers(1, 5)))]
    if kind != "strobe":
        pictures = int(rng.integers(5, 7)) if kind == "long glitch" else int(rng.integers(2, 5))
        return [(int(v), 1) for v in rng.choice(FLASHES, pictures, replace=False)]
    flash, out = int(rng.choice(FLASHES)), []
    for _ in range(int(rng.integers(2, 5))):
        out += [(flash, int(rng.integers(1, 3))), (shot, int(rng.integers(1, 3)))]
    return out[:-1]  # ends on the flash: the shot comes back after it


def test_random_shots_with_flashes_glitches_and_strobes_give_one_cut_per_change_of_shot():
    """Flat shots, each held for 5-30 frames and then disturbed up to three times (a frame or more of the shot after
    each), with something on four cuts in ten: one cut per change of shot, where the old picture stops, and no
    other. The one exception is the original rules': where half or more of the frames within NEIGHBOURS of a cut
    change, it is measured against those changes and can land on a later frame of its own glitch."""
    rng = np.random.default_rng(7)
    for _ in range(600):
        parts: list[tuple[int, int]] = []
        want: list[int] = []
        level = int(rng.choice(SHOTS))
        for shot in range(int(rng.integers(2, 6))):
            if shot:
                level = int(rng.choice([v for v in SHOTS if v != level]))
                want.append(sum(n for _, n in parts))  # the old picture stops here, whatever is on the cut
                if rng.random() < 0.4:
                    parts += _disturbance(rng, level, on_cut=True)
            parts.append((level, int(rng.integers(5, 31))))  # the shot, held for longer than a flash
            for _ in range(int(rng.integers(0, 4))):
                parts += [*_disturbance(rng, level), (level, int(rng.integers(1, 11)))]
        gray = _flat(*parts)
        changes = np.flatnonzero(np.diff(gray[:, 0, 0].astype(int))) + 1
        got = [c.frame for c in cuts.find(gray)[0]]
        assert len(got) == len(want), (parts, want, got)
        for g, w in zip(got, want):
            crowded = int(((changes != w) & (abs(changes - w) <= cuts.NEIGHBOURS)).sum()) >= cuts.NEIGHBOURS
            assert g == w or (crowded and w < g <= w + 6), (parts, want, got)


# -- what comes and goes -------------------------------------------------------------------------
def test_a_cut_after_a_strobe_is_where_the_old_picture_was_last_seen():
    found, not_cuts = cuts.find(_flat((30, 30), (250, 2), (100, 1), (250, 1), (100, 1), (30, 1), (120, 30)))
    assert [c.frame for c in found] == [36] and [(n.frame, n.kind) for n in not_cuts] == [(30, "flash")]


def test_what_a_flash_leaves_is_judged_like_any_other_change():
    assert cuts.find(_flat((30, 30), (250, 1), (38, 30)))[0] == []  # 8 levels on: under the smallest cut
    assert [c.frame for c in cuts.find(_flat((30, 30), (250, 1), (41, 30)))[0]] == [30]  # 11 levels on: a cut


@pytest.mark.parametrize("end", [33, 36, 40, 41, 42, 43, 46, 47, 48, 49, 52])
def test_a_flicker_is_judged_by_what_it_leaves_not_by_where_a_tone_ends(end: int):
    found = cuts.find(_flat((32, 30), (47, 1), (32, 1), (47, 1), (32, 1), (47, 1), (end, 30)))[0]
    assert [c.frame for c in found] == ([] if end - 32 < 10 else [34])


@pytest.mark.parametrize(("parts", "cut"), [  # flashes a few frames before and after a plain cut, found by search
    ([(70, 20), (255, 2), (70, 3), (255, 3), (70, 3), (170, 1), (0, 4), (170, 5), (0, 4), (170, 22)], 31),
    ([(20, 20), (255, 2), (20, 1), (255, 3), (20, 4), (120, 3), (255, 4), (120, 2), (255, 3), (120, 24)], 30),
    ([(20, 20), (255, 1), (20, 4), (255, 2), (20, 3), (255, 4), (20, 5), (120, 23)], 39),
    ([(70, 20), (255, 2), (70, 4), (255, 4), (70, 1), (255, 3), (70, 2), (170, 21)], 36),
])
def test_flashes_next_to_a_cut_neither_hide_it_nor_move_it(parts: list[tuple[int, int]], cut: int):
    assert [c.frame for c in cuts.find(_flat(*parts))[0]] == [cut]


def test_a_strobe_with_a_cut_inside_it_gives_that_cut():
    parts = [(20, 30)] + [(255, 2), (20, 2)] * 3 + [(255, 2), (120, 2)] * 3 + [(120, 30)]
    assert [c.frame for c in cuts.find(_flat(*parts))[0]] == [42]  # after the last frame of the old picture


def test_a_glitch_before_a_cut_does_not_hide_it():
    parts = [(120, 24), (255, 1), (0, 1), (95, 2), (120, 9), (45, 1), (255, 2), (95, 2), (145, 2), (120, 4), (170, 30)]
    assert [c.frame for c in cuts.find(_flat(*parts))[0]] == [48]


def test_a_cutaway_to_busy_footage_and_back_is_two_cuts():
    """A dark picture that is still, a bright one that pans fast enough for every frame to change by SAME or more,
    the dark one again: what lies between is a shot, not something that came and went."""
    dark, bright = _texture(0, 60, 400) * 0.4, 150 + _texture(5, 60, 400) * 0.4
    still = dark[10:46, 10:74]
    for length in (12, 24):
        busy = [bright[10:46, 10 + 5 * i:74 + 5 * i] for i in range(length)]
        assert min(float(np.abs(a - b).mean()) for a, b in itertools.pairwise(busy)) >= cuts.SAME
        gray = np.stack([still] * 30 + busy + [still] * 30).astype(np.uint8)
        assert [c.frame for c in cuts.find(gray)[0]] == [30, 30 + length]


# -- tones ---------------------------------------------------------------------------------------
def _plain(level: int) -> np.ndarray:
    return np.full((36, 64), level, np.uint8)


def test_tones_have_no_edges():
    shared = [cuts._tones(_plain(100), _plain(100 + k)) for k in range(40)]
    assert shared[0] == pytest.approx(1.0) and shared[-1] == pytest.approx(0.0)
    assert all(-1e-6 <= a - b <= 1 / 16 + 1e-6 for a, b in itertools.pairwise(shared))  # a level moves a sixteenth
    assert cuts._tones(_plain(47), _plain(48)) > 0.9  # either side of what was the edge between two tones
    assert shared[3] >= cuts.SAME_TONES > shared[4]


@pytest.mark.parametrize("dark", [(46, 47), (47, 48), (48, 49)])
def test_a_whip_keeps_its_tones_when_the_exposure_moves_a_level(dark: tuple[int, int]):
    """Stripes panned 3 px a frame for 5 frames, their dark half one level brighter from the third frame on: the
    same scene moving, whether or not that level crosses from one tone to the next."""
    def stripes(shift: int, level: int) -> np.ndarray:
        return np.tile(np.where((np.arange(64) + shift) % 16 < 8, level, 200).astype(np.uint8), (36, 1))

    shifts = [0] * 20 + [3, 6, 9, 12, 15] + [15] * 20
    gray = np.stack([stripes(s, dark[0] if i < 22 else dark[1]) for i, s in enumerate(shifts)])
    found, not_cuts = cuts.find(gray)
    assert found == [] and [(n.frame, n.kind) for n in not_cuts] == [(20, "move")]


# -- the length of a flash -----------------------------------------------------------------------
def test_a_flash_lasts_less_than_the_shortest_shot_at_any_rate():
    assert [cuts.flash_frames(fps, 0.2) for fps in (12, 24, 25, 30, 50, 60)] == [2, 4, 4, 5, 9, 11]
    assert cuts.flash_frames(24000 / 1001, 0.2) == 4 and cuts.flash_frames(60000 / 1001, 0.2) == 11


@pytest.mark.parametrize("fps", [24, 30, 50, 60])
def test_a_tenth_of_a_second_of_white_is_a_flash_at_any_rate(tmp_path: Path, fps: int):
    """A tenth of a second of white in a gray shot is one shot; three tenths of it is a shot of its own."""
    def clip(name: str, white: int) -> Path:
        gray = f"color=c=0x1e1e1e:s=160x96:r={fps}:d=2"
        _ffmpeg("-f", "lavfi", "-i", gray, "-f", "lavfi", "-i", f"color=c=0xfafafa:s=160x96:r={fps}:d={white / fps}",
                "-f", "lavfi", "-i", gray, "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0",
                "-pix_fmt", "yuv420p", str(tmp_path / name))
        return tmp_path / name

    assert len(remake.analyze(clip("flash.mp4", round(0.1 * fps)))["shots"]) == 1
    assert len(remake.analyze(clip("insert.mp4", round(0.3 * fps)))["shots"]) == 3


# -- a flash over a moving picture ---------------------------------------------------------------
@pytest.mark.parametrize("speed", [1, 2])
@pytest.mark.parametrize("flash", [1, 2, 3])
def test_a_flash_over_a_moving_picture_is_not_a_cut_but_a_cut_under_it_is(speed: int, flash: int):
    """A picture panned at a steady speed with white frames in the middle of the pan: no cut. The same pan with
    the picture changed for another under the white frames: one cut."""
    one, other = _texture(0, 60, 400), _texture(5, 60, 400)
    pan = [one[10:46, 10 + speed * i:74 + speed * i] for i in range(60)]
    over = np.stack(pan).astype(np.uint8)
    over[30:30 + flash] = 250
    found, not_cuts = cuts.find(over)
    assert found == [] and [(n.frame, n.kind) for n in not_cuts] == [(30, "flash")]
    white = [np.full((36, 64), 250.0)] * flash
    under = np.stack(pan[:30] + white + [other[10:46, 10 + speed * i:74 + speed * i] for i in range(30)]).astype(np.uint8)
    assert [c.frame for c in cuts.find(under)[0]] == [30]


# -- found in review of the four fixes -----------------------------------------------------------
@pytest.mark.parametrize("parts", [[(0, 1), (10, 1)], [(0, 2), (10, 2)], [(255, 1), (245, 1)], [(0, 1), (11, 1)]])
def test_a_flash_of_two_pictures_with_the_same_tones_is_not_a_cut(parts: list[tuple[int, int]]):
    """The change between the two pictures of the flash keeps its tones: it came and went with the rest."""
    assert cuts.find(_flat((100, 30), *parts, (100, 30)))[0] == []


def _stripes(low: int, high: int, shift: int) -> np.ndarray:
    return np.tile(np.where((np.arange(64) + shift) % 16 < 8, low, high).astype(np.uint8), (36, 1))


@pytest.mark.parametrize("flash", [4, 9, 11])
@pytest.mark.parametrize("middle", [12, 16, 24])
def test_camera_moves_do_not_join_the_two_cuts_of_a_cutaway(flash: int, middle: int):
    """A pan, a cut, a shot with a pan of its own, a cut back: the pans are within a flash of the cuts at 50 and
    60 fps, and joined them into one event that left the picture it started on."""
    pan = (3, 6, 9, 12, 15)
    one = [_stripes(48, 200, 0)] * 30 + [_stripes(48, 200, s) for s in pan] + [_stripes(48, 200, 15)] * 5
    other = [_stripes(20, 100, 0)] * (middle - 10) + [_stripes(20, 100, s) for s in pan] + [_stripes(20, 100, 15)] * 5
    found = cuts.find(np.stack(one + other + [_stripes(48, 200, 0)] * 60), flash)[0]
    assert [c.frame for c in found] == [40, 40 + middle]


def _wide(shift: float) -> np.ndarray:
    """Stripes 16 px wide, shifted by a fraction of a pixel."""
    x = (np.arange(64) + shift) % 32
    low = np.floor(x)
    level = lambda k: np.where(k % 32 < 16, 40.0, 160.0)
    return np.tile(np.rint((1 - (x - low)) * level(low) + (x - low) * level(low + 1)).astype(np.uint8), (36, 1))


def test_a_pan_that_speeds_up_for_two_frames_is_not_a_cut():
    """What two frames of a jump leave is twice what either changes: the pan around it is measured against one."""
    speed = [0.5] * 30 + [2, 2] + [0.5] * 38
    assert cuts.find(np.stack([_wide(s) for s in np.cumsum(speed)]))[0] == []


def test_a_cut_between_two_moving_shots_is_kept_when_the_second_comes_close_to_the_first():
    """The second shot pans the other way and, four frames on, is nearly where the first one was: what the cut is
    compared with is the frame it lands on, not the closest one after."""
    second = []
    for i in range(40):
        frame = _wide(43 - 3 * i)
        frame[:, 24:32] += 20
        second.append(frame)
    assert [c.frame for c in cuts.find(np.stack([_wide(i) for i in range(30)] + second))[0]] == [30]


# -- gradual hand-offs ---------------------------------------------------------------------------
def _view(picture: np.ndarray, x: float = 10, zoom: float = 1.0) -> np.ndarray:
    """A 64x36 window of a wide picture, `x` pixels in, zoomed about its centre."""
    ys = np.clip(np.rint(30 + (np.arange(36) - 17.5) / zoom), 0, picture.shape[0] - 1).astype(int)
    xs = np.clip(np.rint(x + 32 + (np.arange(64) - 31.5) / zoom), 0, picture.shape[1] - 1).astype(int)
    return picture[np.ix_(ys, xs)].astype(np.float32)


def _dissolve(one: np.ndarray, other: np.ndarray, hold: int, length: int) -> np.ndarray:
    mix = [(1 - t) * one + t * other for t in (np.arange(1, length + 1) / (length + 1))]
    return np.rint(np.stack([one] * hold + mix + [other] * hold)).astype(np.uint8)


@pytest.mark.parametrize("fps", [24, 30, 60])
@pytest.mark.parametrize("seconds", [0.5, 1.0, 2.0, 4.0])
def test_a_dissolve_is_a_hand_off_found_to_the_frame(fps: int, seconds: float):
    one, other = _view(_texture(0, 60, 400)), _view(_texture(5, 60, 400))
    length = round(seconds * fps)
    found, spans, _ = cuts.handoffs(_dissolve(one, other, 2 * fps, length), fps, 0.2)
    assert found == [] and [s.kind for s in spans] == ["dissolve"]
    near = max(3, round(0.05 * length))  # the first and last frames of a slow one are the pictures themselves
    assert abs(spans[0].start - 2 * fps) <= near and abs(spans[0].end - (2 * fps + length)) <= near


def test_a_dissolve_between_two_pictures_close_in_tone_is_found():
    one = _view(_texture(0, 60, 400))
    other = np.clip(one[:, ::-1] + 40, 0, 255)
    spans = cuts.handoffs(_dissolve(one, other, 48, 48), 24, 0.2)[1]
    assert [s.kind for s in spans] == ["dissolve"]


@pytest.mark.parametrize("fps", [24, 60])
def test_a_pan_a_push_in_and_a_change_of_light_are_not_hand_offs(fps: int):
    wide = _texture(0, 60, 400)
    n = 6 * fps
    pan = np.stack([_view(wide, 10 + 48 * i / fps) for i in range(n)])  # 2 px a frame at 24 fps
    push = np.stack([_view(wide, 100, 1 + 0.5 * i / n) for i in range(n)])
    light = np.stack([np.clip(_view(wide, 100) * (0.5 + i / n), 0, 255) for i in range(n)])
    for name, clip in (("pan", pan), ("push-in", push), ("light", light)):
        found, spans, _ = cuts.handoffs(np.rint(clip).astype(np.uint8), fps, 0.2)
        assert (found, spans) == ([], []), name


def test_a_cut_is_not_a_hand_off_and_a_hand_off_needs_a_picture_either_side():
    one, other = _view(_texture(0, 60, 400)), _view(_texture(5, 60, 400))
    cut = np.rint(np.stack([one] * 48 + [other] * 48)).astype(np.uint8)
    found, spans, _ = cuts.handoffs(cut, 24, 0.2)
    assert [c.frame for c in found] == [48] and spans == []
    moving = np.stack([_view(_texture(0, 60, 400), 10 + 9 * i) for i in range(30)])  # footage, never still
    opens = np.rint(np.concatenate([moving, np.stack([other] * 48)])).astype(np.uint8)
    assert cuts.handoffs(opens, 24, 0.2)[1] == []


def test_a_burst_of_light_the_picture_comes_back_from_is_told_as_find_tells_it():
    """Not dropped as a flare: a cut where `find` puts one (its fade back from white is at most a hint)."""
    one = _view(_texture(0, 60, 400))
    white = np.full_like(one, 245.0)
    out = [(1 - t) * one + t * white for t in (0.3, 0.6, 0.9)]
    back = [(1 - t) * white + t * one for t in np.linspace(0.05, 0.95, 16)]
    clip = np.rint(np.stack([one] * 48 + out + [white] * 14 + back + [one] * 48)).astype(np.uint8)
    found, spans, _ = cuts.handoffs(clip, 24, 0.2)
    assert found == cuts.find(clip, cuts.flash_frames(24, 0.2))[0]
    assert all(found[-1].frame <= g.start for g in spans) if found else spans == []


def test_handoffs_keeps_every_cut_find_gives() -> None:
    """Found in review: a cut whose picture comes back within two seconds was dropped as a burst of light. So were
    a fade to black and up again, a shot that dissolves back, and an object that leaves the frame after a cut."""
    rng = np.random.default_rng(3)
    background = np.full((36, 64), 30.0)
    leaving = []
    for i in range(72):
        frame = background.copy()
        frame[:, min(64, 32 + i):min(64, 48 + i)] = 120
        leaving.append(frame)
    one, other = _view(_texture(0, 60, 400)), _view(_texture(1, 60, 400))
    clips = {
        "object leaves": [background] * 48 + leaving,
        "dissolves back": [one] * 48 + [other] * 12 + [(1 - t) * other + t * one for t in np.linspace(0, 1, 12)] + [one] * 48,
        "black and up": [one] * 48 + [one * 0] * 14 + [one * t for t in np.linspace(0, 1, 12)] + [one] * 48,
    }
    for name, frames in clips.items():
        clip = np.clip(np.rint(np.stack(frames) + rng.normal(0, 0.5, (len(frames), 36, 64))), 0, 255).astype(np.uint8)
        found = cuts.find(clip, cuts.flash_frames(24, 0.2))[0]
        assert found and cuts.handoffs(clip, 24, 0.2)[0] == found, name


def test_the_still_is_the_shots_own_picture_not_a_flash_or_black() -> None:
    """Found in review: the still of a shot was the middle of a white flash, or the black it fades to."""
    pan = [_wide(i / 4) for i in range(96)]
    flash = [*pan[:30], *[np.full((36, 64), 250.0)] * 4, *pan[34:]]
    fade = [*pan[:60], *[pan[59] * t for t in np.linspace(1, 0, 12)], *[pan[0] * 0] * 24]
    for name, frames in {"flash": flash, "fade to black": fade}.items():
        clip = np.rint(np.stack(frames)).astype(np.uint8)
        for at in (2, 32, 70, 90):  # a moment in, inside the flash, late in the fade, in the black
            f = cuts.own_frame(clip, 0, len(clip), at)
            assert clip[f].std() > 20, (name, at, f)
    assert cuts.own_frame(np.rint(np.stack(pan)).astype(np.uint8), 0, 96, 2) == 2  # nothing in the way: the moment asked for


def test_a_cut_between_two_moving_shots_is_not_a_burst_of_light() -> None:
    """Found in review: the second shot pans past where the first one stood, and the cut was dropped as a flare."""
    second = []
    for i in range(40):
        frame = _wide(43 - 3 * i)
        frame[:, 24:32] += 20
        second.append(frame)
    found, gradual, not_cuts = cuts.handoffs(np.stack([_wide(i) for i in range(30)] + second), 24, 0.2)
    assert [c.frame for c in found] == [30] and not gradual and not not_cuts


@pytest.mark.parametrize("fps", [24, 60])
@pytest.mark.parametrize("speed", [0.5, 1, 2, 3])
def test_a_pan_between_two_held_pictures_is_not_a_hand_off(fps: int, speed: float) -> None:
    """Found in review: held for 2 s, panned for 4 s (`speed` pixels a frame at 24 fps), held for 2 s."""
    wide = _texture(0, 60, 400)
    step = speed * 24 / fps
    xs = [10.0] * (2 * fps) + [10 + step * i for i in range(4 * fps)] + [10 + step * 4 * fps] * (2 * fps)
    pan = np.rint(np.stack([_view(wide, x) for x in xs])).astype(np.uint8)
    assert cuts.handoffs(pan, fps, 0.2) == ([], [], [])


def test_a_cut_back_to_a_view_the_moving_shot_passed_is_a_cut() -> None:
    """Found in review: the cut lands on the picture of a quarter second before it. Nothing burst: not a flare."""
    clip = np.stack([_wide(i) for i in range(30)] + [_wide(23)] * 40)
    found, gradual, not_cuts = cuts.handoffs(clip, 24, 0.2)
    assert [c.frame for c in found] == [30] and not gradual and not not_cuts


@pytest.mark.parametrize("fps", [24, 30, 60])
@pytest.mark.parametrize("speed", [0.25, 0.5, 1, 2])
def test_a_pan_over_a_soft_picture_is_not_a_hand_off(fps: int, speed: float) -> None:
    """Found in review: a picture without fine detail changes too little in a frame or two to follow the camera,
    and a slow move over it looks like a mix of its two ends."""
    ys, xs = np.mgrid[0:61, 0:200]
    soft = np.rint(128 + 36 * np.sin(xs / 20) + 32 * np.sin(xs / 55) + 24 * np.sin(xs / 95 + ys / 7))
    step = speed * 24 / fps
    at = [0.0] * (2 * fps) + [step * i for i in range(4 * fps)] + [step * 4 * fps] * (2 * fps)
    pan = np.stack([_view(soft, x) for x in at]).astype(np.uint8)
    assert cuts.handoffs(pan, fps, 0.2) == ([], [], [])


def test_a_moving_insert_the_picture_cuts_back_from_is_not_a_burst_of_light() -> None:
    """Found by measurement: a held picture, a second of a fast pan over another, the first again. The cut back is
    missed beside the motion; the cut out must not then be dropped."""
    one, other = _view(_texture(0, 60, 400), 100), _texture(1, 60, 400)
    clip = np.stack([one] * 48 + [_view(other, 10 + 3 * i) for i in range(24)] + [one] * 48).astype(np.uint8)
    found = cuts.handoffs(clip, 24, 0.2)[0]
    assert 48 in [c.frame for c in found]


def test_the_still_is_not_taken_from_a_flash_that_keeps_some_of_the_picture() -> None:
    """Found in review: a flash that keeps 60 % of a moving picture changes less than the motion around it."""
    frames = [_wide(i) for i in range(48)]
    for j in range(36, 40):
        frames[j] = 0.6 * frames[j] + 0.4 * 250
    clip = np.rint(np.stack(frames)).astype(np.uint8)
    flash = cuts.flash_frames(24, 0.2)
    _, _, passing = cuts.handoffs(clip, 24, 0.2)
    skip = [(x.frame - 1, x.frame + flash + 1) for x in passing]
    assert cuts.own_frame(clip, 0, len(clip), 37, skip) >= 40  # the first frame after it


def test_the_still_of_a_short_shot_or_one_that_ends_in_black_shows_the_picture() -> None:
    """Found in review: a five-frame shot whose inside is a flash took the flash, and a shot that is mostly black after
    a fade took black, since the contrast bar was measured over black frames."""
    clip = np.rint(np.stack([_wide(i) for i in range(40)])).astype(np.uint8)
    assert cuts.own_frame(clip, 30, 35, 32, [(31, 34)]) in (30, 34)
    pic = [_wide(i) for i in range(8)]
    fade = [pic[-1] * t for t in np.linspace(1, 0, 16)]
    clip = np.rint(np.stack(pic + fade + [pic[0] * 0] * 240)).astype(np.uint8)
    assert clip[cuts.own_frame(clip, 0, len(clip), 100)].std() > 20


def test_the_still_of_a_shot_that_fades_in_waits_for_the_fade() -> None:
    """Found in review: half the contrast is the middle of a fade in, from black or from white."""
    picture = np.random.default_rng(0).integers(0, 256, (36, 64)).astype(float)
    for base in (0.0, 255.0):
        clip = np.rint(np.stack([base + (picture - base) * min(f / 48, 1) for f in range(120)])).astype(np.uint8)
        assert cuts.own_frame(clip, 0, 120, 2, (), 24) >= 44  # nine tenths of a 2 s fade at 24 fps
    steady = np.stack([picture.astype(np.uint8)] * 60)
    assert cuts.own_frame(steady, 0, 60, 2, (), 24) == 2  # nothing rises: the moment asked for
