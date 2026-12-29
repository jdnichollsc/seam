"""Remake from a video: the cuts it finds, the beats they become, and the sequence draft."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from seam import media, remake
from seam.engine import Engine

COLORS = ("black", "white", "navy", "yellow", "darkred", "cyan", "darkgreen", "pink", "purple", "orange", "maroon", "lightgray")  # dark, bright, dark, ...
FPS = 24


def _video(dst: Path, lengths: list[float]) -> Path:
    """Flat colours, one per shot, cut hard at the given lengths."""
    try:
        media._ensure_ffmpeg()
    except RuntimeError:
        pytest.skip("ffmpeg not installed")
    inputs: list[str] = []
    for i, sec in enumerate(lengths):
        inputs += ["-f", "lavfi", "-i", f"color=c={COLORS[i % len(COLORS)]}:s=320x180:r={FPS}:d={sec}"]
    graph = "".join(f"[{i}:v]" for i in range(len(lengths))) + f"concat=n={len(lengths)}:v=1:a=0"
    subprocess.run(["ffmpeg", "-v", "error", "-y", *inputs, "-filter_complex", graph, "-pix_fmt", "yuv420p", str(dst)], check=True)
    return dst


def test_five_cuts_give_six_shots_within_a_frame(tmp_path: Path) -> None:
    lengths = [2.0, 1.5, 3.0, 0.75, 2.5, 1.25]
    found = remake.analyze(_video(tmp_path / "ref.mp4", lengths))
    assert found["source"]["width"] == 320 and abs(found["source"]["duration"] - sum(lengths)) < 0.05
    assert len(found["shots"]) == 6
    at = 0.0
    for shot, sec in zip(found["shots"], lengths):
        assert abs(shot["start"] - at) <= 1 / FPS + 1e-3
        at += sec
    assert abs(found["shots"][-1]["end"] - sum(lengths)) <= 1 / FPS + 1e-3


def test_a_flash_of_one_frame_is_not_a_shot(tmp_path: Path) -> None:
    from PIL import Image

    video = _video(tmp_path / "ref.mp4", [2.0, 1 / FPS, 2.0, 1 / FPS])  # black, a white frame, navy, a yellow frame
    shots = remake.analyze(video)["shots"]
    assert [(s["start"], s["end"]) for s in shots] == [(0.0, 2.0), (2.0, 4.083)]  # a flash ends the shot before it
    d = remake.draft(video, shots, tmp_path / "work")
    r, g, b = Image.open(d["shots"][1]["image"]).convert("RGB").getpixel((10, 10))
    assert b > 80 and r < 40 and g < 40  # the second shot's still is its own picture (navy), not the white flash


def test_a_dissolve_is_told_and_does_not_split_its_shot(tmp_path: Path) -> None:
    try:
        media._ensure_ffmpeg()
    except RuntimeError:
        pytest.skip("ffmpeg not installed")
    video = tmp_path / "dissolve.mp4"  # colour bars for 2 s, a 1 s dissolve, a colour chart for 2 s, a cut, navy for 2 s
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"smptebars=s=320x180:r={FPS}:d=3", "-f", "lavfi", "-i",
                    f"rgbtestsrc=s=320x180:r={FPS}:d=3", "-f", "lavfi", "-i", f"color=c=navy:s=320x180:r={FPS}:d=2",
                    "-filter_complex", "[0:v][1:v]xfade=transition=fade:duration=1:offset=2[x];[x][2:v]concat=n=2:v=1:a=0",
                    "-pix_fmt", "yuv420p", str(video)], check=True)
    found = remake.analyze(video)
    (one, other), (gone,) = found["shots"], found["handoffs"]
    assert gone["kind"] == "dissolve" and abs(gone["start"] - 2.0) <= 0.13 and abs(gone["end"] - 3.0) <= 0.13
    assert (one["start"], one["end"], other["start"], other["end"]) == (0.0, 5.0, 5.0, 7.0)  # split at the cut only
    assert one["start"] <= one["still"] < one["end"] and other["start"] <= other["still"] < other["end"]
    d = remake.draft(video, found["shots"], tmp_path / "work", handoffs=found["handoffs"])
    assert [s["preset"] for s in d["segments"]] == ["cut"] and d["handoffs"] == found["handoffs"]
    assert any(n.startswith("shot 1 seems to hold a dissolve of ") for n in d["notes"])
    alone = remake.analyze(_video(tmp_path / "one.mp4", [3.0]))
    with pytest.raises(ValueError, match="1 gradual change"):
        remake.draft(video, alone["shots"], tmp_path / "none", handoffs=found["handoffs"])


def test_the_still_of_a_moving_shot_is_not_in_a_fade_a_dissolve_or_leftover_frames(tmp_path: Path) -> None:
    """Found in review: the steadiest frame of a shot that keeps moving was the middle of a fade or of a dissolve the
    detector does not find, or one of a few frames of the next shot left at the end of the file."""
    try:
        media._ensure_ffmpeg()
    except RuntimeError:
        pytest.skip("ffmpeg not installed")
    size = "s=640x360:r=24"
    graphs = {
        # scrolls for 5 s and fades to black from 3 s; a cut
        "fade": f"testsrc2={size}:d=5,scroll=horizontal=0.01,fade=t=out:st=3:d=2[a];rgbtestsrc={size}:d=2[b];[a][b]concat=n=2:v=1:a=0",
        # two scrolling pictures dissolve from 3 s to 4 s; a cut at 7 s
        "dissolve": f"smptebars={size}:d=4,scroll=horizontal=0.03[a];mandelbrot={size},trim=duration=4,scroll=horizontal=0.03[b];"
                    f"[a][b]xfade=transition=fade:duration=1:offset=3,settb=1/24[x];rgbtestsrc={size}:d=2,settb=1/24[y];"
                    "[x][y]concat=n=2:v=1:a=0",
        # a cut at 2 s, a scrolling shot to 5 s, then four frames of another picture
        "tail": f"rgbtestsrc={size}:d=2[a];smptebars={size}:d=3,scroll=horizontal=0.01[b];"
                f"color=c=navy:{size}:d=0.1666,drawbox=x=200:y=100:w=200:h=150:color=orange:t=fill[c];[a][b][c]concat=n=3:v=1:a=0",
    }
    stills = {}
    for name, graph in graphs.items():
        video = tmp_path / f"{name}.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-filter_complex", graph, "-c:v", "libx264", "-crf", "18",
                        "-pix_fmt", "yuv420p", str(video)], check=True)
        stills[name] = [s["still"] for s in remake.analyze(video)["shots"]]
    assert stills["fade"][0] < 3.0 and stills["dissolve"][0] < 3.0, stills
    assert 2.0 <= stills["tail"][-1] < 5.0, stills


def test_the_still_of_a_shot_that_fades_in_is_past_the_fade(tmp_path: Path) -> None:
    """Found in review: the first frame with half the contrast of a shot that fades in is the middle of the fade."""
    try:
        media._ensure_ffmpeg()
    except RuntimeError:
        pytest.skip("ffmpeg not installed")
    size = "s=640x360:r=24"
    graphs = {
        # fades in from black over 1 s and scrolls for 5 s; a cut
        "black": f"smptebars={size}:d=5,scroll=horizontal=0.01,fade=t=in:st=0:d=1[a];rgbtestsrc={size}:d=2[b];[a][b]concat=n=2:v=1:a=0",
        # a cut at 2 s, then a scrolling shot that fades in from white over 0.6 s
        "white": f"rgbtestsrc={size}:d=2[a];smptebars={size}:d=4,scroll=horizontal=0.01,fade=t=in:st=0:d=0.6:color=white[b];"
                 "[a][b]concat=n=2:v=1:a=0",
    }
    stills = {}
    for name, graph in graphs.items():
        video = tmp_path / f"{name}.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-filter_complex", graph, "-c:v", "libx264", "-crf", "18",
                        "-pix_fmt", "yuv420p", str(video)], check=True)
        stills[name] = [s["still"] for s in remake.analyze(video)["shots"]]
    assert 0.9 <= stills["black"][0] < 5.0, stills  # nine tenths of the way through the fade, or later
    assert 2.54 <= stills["white"][-1] < 6.0, stills


def test_draft_is_a_sequence_the_engine_accepts(tmp_path: Path) -> None:
    video = _video(tmp_path / "ref.mp4", [2.0, 12.0, 0.25, 3.0])
    shots = remake.analyze(video)["shots"]
    d = remake.draft(video, shots, tmp_path / "work")
    assert [s["hold"] for s in d["shots"]] == [2.0, 10.0, 0.5, 3.0] and all(Path(s["image"]).is_file() for s in d["shots"])
    assert d["segments"] == [{"preset": "cut"}] * 3 and d["story"] == ""
    assert any("shot 2 lasts 12.0 s" in n for n in d["notes"]) and any("shot 3" in n for n in d["notes"])
    Engine._check_shots(d["shots"], [True] * 3)

    f = remake.draft(video, shots, tmp_path / "footage", footage=True)
    assert ["clip" in s for s in f["shots"]] == [True, True, False, True]  # the 0.25 s shot can only be an image
    assert abs(media.probe(Path(f["shots"][1]["clip"])).duration - 12.0) < 0.1 and f["shots"][2]["hold"] == 0.5
    Engine._check_shots(f["shots"], [True] * 3)


def test_more_shots_than_a_sequence_holds_become_eight_beats(tmp_path: Path) -> None:
    lengths = [1.0, 0.5, 2.0, 0.5, 0.5, 3.0, 1.0, 1.0, 2.0, 0.75, 1.5]
    video = _video(tmp_path / "ref.mp4", lengths)
    shots = remake.analyze(video)["shots"]
    assert len(shots) == 11
    d = remake.draft(video, shots, tmp_path / "work")
    assert len(d["shots"]) == 8 and "11 shots were found" in d["notes"][0]
    assert d["shots"][0]["start"] == 0 and abs(d["shots"][-1]["end"] - sum(lengths)) < 0.05  # the whole video is covered
    assert all(abs(a["end"] - b["start"]) < 1e-6 for a, b in zip(d["shots"], d["shots"][1:]))
    assert len(remake.draft(video, shots, tmp_path / "three", most=3)["shots"]) == 3


def _frames(video: Path) -> int:
    run = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                          "stream=nb_read_frames", "-of", "csv=p=0", str(video)], capture_output=True, text=True, check=True)
    return int(run.stdout.strip())


def test_a_cut_between_two_dark_shots_is_found_and_fast_motion_is_not_one(tmp_path: Path) -> None:
    """Two dark greys (a cut ffmpeg's scene score missed in a real video), then a shot whose every frame changes
    (noise): the first cut is found and no frame of the noise is taken for one."""
    media._ensure_ffmpeg()
    dst = tmp_path / "dark.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0x202020:s=320x180:r=30:d=2",
                    "-f", "lavfi", "-i", "color=c=0x3a3a3a:s=320x180:r=30:d=2",
                    "-f", "lavfi", "-i", "color=c=gray:s=320x180:r=30:d=3,noise=alls=80:allf=t",
                    "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0", "-pix_fmt", "yuv420p", str(dst)], check=True)
    shots = remake.analyze(dst)["shots"]
    assert [round(s["start"], 2) for s in shots] == [0.0, 2.0, 4.0]


def test_footage_beats_are_cut_to_the_frame_and_keep_every_frame(tmp_path: Path) -> None:
    """30 fps, cuts on frames 31 and 77 (times a millisecond seek rounds past), sound shorter than the picture: each
    clip holds exactly its frames, and storing it pads the sound instead of cutting the picture."""
    media._ensure_ffmpeg()
    dst = tmp_path / "ref.mp4"
    frames = [31, 46, 60]
    inputs = [x for i, n in enumerate(frames) for x in ("-f", "lavfi", "-i", f"color=c={COLORS[i]}:s=320x180:r=30:d={n / 30}")]
    subprocess.run(["ffmpeg", "-v", "error", "-y", *inputs, "-f", "lavfi", "-i", "sine=d=4.5",
                    "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]", "-map", "[v]", "-map", "3:a",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", str(dst)], check=True)
    assert _frames(dst) == sum(frames)
    shots = remake.analyze(dst)["shots"]
    f = remake.draft(dst, shots, tmp_path / "work", footage=True)
    assert [_frames(Path(s["clip"])) for s in f["shots"]] == frames
    kept = media.normalize_clip(Path(f["shots"][2]["clip"]), tmp_path / "kept.mp4")
    assert _frames(kept) == frames[2]  # its sound ended 0.07 s before the picture: the picture stays whole


def test_beats_split_what_is_too_long_and_join_the_shortest_neighbours() -> None:
    assert remake.beats([{"start": 0, "end": 150}], longest=60) == [
        {"start": 0, "end": 50}, {"start": 50, "end": 100}, {"start": 100, "end": 150}]
    joined = remake.beats([{"start": 0, "end": 5}, {"start": 5, "end": 6}, {"start": 6, "end": 7}, {"start": 7, "end": 12}], most=3)
    assert joined == [{"start": 0, "end": 5}, {"start": 5, "end": 7}, {"start": 7, "end": 12}]
    forty = [{"start": 0, "end": 40}, {"start": 40, "end": 60}, {"start": 60, "end": 80}, {"start": 80, "end": 120}]
    assert remake.beats(forty, most=2, longest=60) == [{"start": 0, "end": 60}, {"start": 60, "end": 120}]
    with pytest.raises(ValueError, match="does not fit"):
        remake.beats([{"start": i * 50.0, "end": (i + 1) * 50.0} for i in range(4)], most=3, longest=60)


def test_a_video_without_a_cut_or_too_long_is_refused(tmp_path: Path) -> None:
    one = _video(tmp_path / "one.mp4", [3.0])
    shots = remake.analyze(one)["shots"]
    assert len(shots) == 1
    with pytest.raises(ValueError, match="no cut was found"):
        remake.draft(one, shots, tmp_path / "work")
    with pytest.raises(ValueError, match="up to 3 minutes"):
        remake.analyze(_video(tmp_path / "long.mp4", [181.0]))
    (tmp_path / "junk.mp4").write_bytes(b"not a video")
    with pytest.raises(Exception):  # noqa: B017, PT011 — ffprobe's own error
        remake.analyze(tmp_path / "junk.mp4")


from test_sequence import _drain, seam  # noqa: E402, F401 — the fixture


def _post(c, video: Path, **params):
    with video.open("rb") as f:
        return c.post("/api/remakes", params=params, files={"file": (video.name, f, "video/mp4")})


def test_api_draft_makes_a_sequence_and_queues_nothing(seam) -> None:  # noqa: F811
    c, e, tmp = seam
    video = _video(tmp / "ref.mp4", [2.0, 1.5, 3.0])
    r = _post(c, video)
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["found"] == 3 and [b["start"] for b in out["beats"]] == [0, 2.0, 3.5] and not out["footage"]
    assert [s["hold"] for s in out["draft"]["shots"]] == [2.0, 1.5, 3.0] and all(Path(p).is_file() for p in out["files"])
    assert _drain(e) == [] and e.store.list(limit=-1) == []  # analysing renders nothing
    folder = e.settings.data_dir / "remakes" / out["id"]
    assert [p.name for p in folder.iterdir()] == ["remake.json"]  # the reference itself is not kept
    assert c.get(f"/api/remakes/{out['id']}").json() == out
    assert c.get("/api/remakes/r00000000000").status_code == 404 and c.get("/api/remakes/nope").status_code == 404
    made = c.post("/api/sequences", json=out["draft"])
    assert made.status_code == 201, made.text
    assert made.json()["segments"] == [None, None] and len(made.json()["shots"]) == 3  # all cuts: no take

    clips = _post(c, video, footage=True, max_beats=2).json()
    assert len(clips["draft"]["shots"]) == 2 and all("clip" in s for s in clips["draft"]["shots"]) and clips["notes"]
    assert c.post("/api/sequences", json=clips["draft"]).status_code == 201

    # each beat's shot is what the web form keeps: the same body as the draft, built the way the web builds it
    for got in (out, clips):
        ups = [b["shot"] for b in got["beats"]]
        uploads = e.settings.uploads_dir
        assert all((uploads / u[k].removeprefix("/uploads/")).is_file()
                   for u in ups for k in ("url", "clip_url", "first_url", "last_url") if k in u)
        body = [{"clip": u["clip"], "first": u["first"], "last": u["last"]} if u.get("clip") else {"image": u["id"], "hold": u["hold"]}
                for u in ups]
        assert body == got["draft"]["shots"]
    assert all(u["width"] and u["height"] for u in (b["shot"] for b in clips["beats"]))
    assert [b["shot"]["clip_seconds"] for b in clips["beats"]] == pytest.approx([3.5, 3.0], abs=0.05)

    # the holds reach the rough cut, and an edited one changes its pacing (every hand-off a cut: no cards)
    cuts = out["draft"]["segments"]
    rough = c.post("/api/rough-cut", json={"shots": out["draft"]["shots"], "segments": cuts}).json()
    assert rough["seconds"] == pytest.approx(2.0 + 1.5 + 3.0, abs=0.15)
    edited = [{**out["draft"]["shots"][0], "hold": 4.0}, *out["draft"]["shots"][1:]]
    assert c.post("/api/rough-cut", json={"shots": edited, "segments": cuts}).json()["seconds"] == pytest.approx(8.5, abs=0.15)
    assert [s.get("hold") for s in c.post("/api/sequences", json={**out["draft"], "shots": edited}).json()["shots"]] == [4.0, 1.5, 3.0]


def test_api_refuses_what_is_not_a_usable_reference(seam) -> None:  # noqa: F811
    c, e, tmp = seam
    no_cut = _post(c, _video(tmp / "one.mp4", [2.0]))
    assert no_cut.status_code == 400 and "no cut was found" in no_cut.text
    assert _post(c, _video(tmp / "two.mp4", [1.0, 1.0]), max_beats=9).status_code == 400
    (tmp / "junk.mp4").write_bytes(b"not a video")
    assert _post(c, tmp / "junk.mp4").status_code == 400
    with (tmp / "two.mp4").open("rb") as f:
        assert c.post("/api/remakes", files={"file": ("x.png", f, "image/png")}).status_code == 400
    remakes = e.settings.data_dir / "remakes"
    assert not remakes.exists() or not any(remakes.iterdir())  # a refused reference leaves nothing behind


def test_mcp_create_sequence_passes_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from seam import mcp_server

    sent = {}

    async def upload(path, role):
        return {"id": f"{path}.png"} if path != "c" else {"id": "c.png", "clip": "c.mp4", "first": "f.png", "last": "l.png"}

    async def req(method, path, **kw):
        sent.update(kw["json"])
        return {}

    monkeypatch.setattr(mcp_server, "_upload", upload)
    monkeypatch.setattr(mcp_server, "_req", req)
    monkeypatch.setattr(mcp_server, "_seq_brief", lambda seq: seq)
    cuts = [{"preset": "cut"}] * 2
    asyncio.run(mcp_server.create_sequence(["a", "b", "c"], cuts, holds=[3.5, None, None]))
    assert sent["shots"] == [{"image": "a.png", "hold": 3.5}, {"image": "b.png"}, {"clip": "c.mp4", "first": "f.png", "last": "l.png"}]
    with pytest.raises(ValueError, match="one entry per shot"):
        asyncio.run(mcp_server.create_sequence(["a", "b"], cuts[:1], holds=[1.0]))
