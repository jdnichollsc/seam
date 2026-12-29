"""Swapping the person in one shot of a remake, end to end against a stand-in ComfyUI: which shots are offered, what is
sent, what is kept, and what happens when it is cancelled, fails or restarts."""

from __future__ import annotations

import itertools
import os
import subprocess
import threading
import time
import types
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from seam import backend as backends, cuts, doctor, downloads, media, models as model_status, remake, server, swap, swaprun
from seam import swapframes as sf
from seam.config import Settings
from seam.doctor import model_files
from seam.engine import SWAP, Engine
from seam.jobs import JobStore


def _ffmpeg(*args: str) -> None:
    try:
        media._ensure_ffmpeg()
    except RuntimeError:
        pytest.skip("ffmpeg not installed")
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True, capture_output=True)


class Output:
    def __init__(self, src: Path) -> None:
        self.src = src

    def to_file(self, path: Path) -> None:
        path.write_bytes(self.src.read_bytes())


class Workflow:
    def __init__(self, graph: dict) -> None:
        self.json = graph

    def set_input(self, node: str, field: str, value: object) -> None:
        self.json[node]["inputs"][field] = value


class Comfy:
    """Answers with the clip it was sent (a swap that changed nothing), `trim` frames shorter when asked."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.submitted, self.uploaded = folder, [], []
        self.status, self.error, self.cancelled, self.trim, self.id = "succeeded", None, False, 0, "comfy-1"
        self.workflows = type("W", (), {"from_json": staticmethod(Workflow)})
        self.jobs = type("J", (), {"get": staticmethod(lambda _id: self)})
        self.assets = type("A", (), {"from_file": staticmethod(self._upload)})

    def _upload(self, path: Path) -> str:
        (self.folder / path.name).write_bytes(path.read_bytes())
        self.uploaded.append(path.name)
        return path.name

    def submit(self, wf: Workflow) -> "Comfy":
        self.submitted.append(wf.json)
        return self

    def events(self) -> list[object]:
        return []

    def wait(self, timeout: float = 0) -> "Comfy":
        return self

    def cancel(self) -> None:
        self.cancelled = True

    def get_outputs(self, node: str) -> list[Output]:
        sent = self.folder / next(n for n in reversed(self.uploaded) if n.endswith(".mp4"))
        n = len(sf.clock(sent).times) - self.trim
        if node == "809":
            _ffmpeg("-i", str(sent), "-frames:v", str(n), "-an", "-c:v", "libx264", "-crf", "12", str(self.folder / "out.mp4"))
            return [Output(self.folder / "out.mp4")]
        assert node == swap.MASK_SAVE
        Image.new("RGB", (320, 192)).save(self.folder / "mask.png")
        return [Output(self.folder / "mask.png")] * n


@pytest.fixture
def seam(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for name in ("COMFY_BASE_URL", "SEAM_COMFYUI_URL", "SEAM_BACKEND", "SEAM_ALLOW_REMOTE_SWAP"):
        monkeypatch.delenv(name, raising=False)
    s = replace(Settings(), data_dir=tmp_path / "data")
    s.ensure_dirs()
    downloads.record_acceptance(s.data_dir, downloads.SETS["swap"])  # the licenses were accepted once
    (tmp_path / "comfy").mkdir()
    comfy = Comfy(tmp_path / "comfy")
    e = Engine(s, JobStore(s.db_path), client=comfy)
    monkeypatch.setattr(server, "engine", e)
    monkeypatch.setattr(server, "settings", s)
    for name, folder in (("outputs", s.outputs_dir), ("uploads", s.uploads_dir)):  # mounted at import, on the real folders
        files = next(r.app for r in server.app.routes if getattr(r, "name", "") == name)
        monkeypatch.setattr(files, "directory", folder)
        monkeypatch.setattr(files, "all_directories", [folder])
    monkeypatch.setattr(model_status, "object_info", lambda _s, _b, refresh=False: None)
    return TestClient(server.app, base_url="http://127.0.0.1:7860"), e, comfy


@pytest.fixture(scope="module")
def reel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """24 fps with sound: 2 s of a moving test picture, a cut, 1.5 s of another, a cut, half a second of a third."""
    dst = tmp_path_factory.mktemp("reel") / "reel.mp4"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x192:r=24:d=2", "-f", "lavfi", "-i", "mandelbrot=s=320x192:r=24,trim=duration=1.5",
            "-f", "lavfi", "-i", "color=c=navy:s=320x192:r=24:d=0.5", "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
            "-filter_complex", "[0:v]setsar=1[a];[1:v]setsar=1[b];[2:v]setsar=1[c];[a][b][c]concat=n=3:v=1:a=0[v]",
            "-map", "[v]", "-map", "3:a", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(dst))
    return dst


def _remake(c: TestClient, video: Path, **params) -> dict:
    with video.open("rb") as fh:
        r = c.post("/api/remakes", params={"footage": True, **params}, files={"file": ("reel.mp4", fh, "video/mp4")})
    assert r.status_code == 201, r.text
    return r.json()


def _photo(c: TestClient, tmp: Path) -> str:
    Image.new("RGB", (200, 260), "tan").save(tmp / "face.png")
    with (tmp / "face.png").open("rb") as fh:
        return c.post("/api/uploads", files={"file": ("face.png", fh, "image/png")}).json()["id"]


def _run(e: Engine) -> None:
    e._run_swap(e._queue.get_nowait()[len(SWAP):])


# -- which shots ---------------------------------------------------------------------------------
def _found(shots: list[tuple[int, int]], fps: float = 24, **more) -> dict:
    return {"source": {"fps": fps}, "shots": [{"start": a / fps, "end": b / fps, "start_frame": a, "end_frame": b}
                                              for a, b in shots], **more}


def _beats(*edges: int, fps: float = 24) -> list[dict]:
    return [{"start": a / fps, "end": b / fps} for a, b in itertools.pairwise(edges)]


def test_a_shot_with_a_cut_or_a_gradual_change_inside_is_refused():
    shots = [(0, 48), (48, 96), (96, 144)]
    span = {"start": 5.0, "end": 5.5, "start_frame": 120, "end_frame": 132, "kind": "dissolve"}
    out, off = swaprun.offer(_found(shots, cuts=[46, 48, 96], handoffs=[span]), _beats(0, 48, 96, 144))
    assert not off and [s["swappable"] for s in out] == [False, True, False]  # a cut on an edge is not inside
    assert "a cut or a flash inside it, at 1.9 s" in out[0]["why"] and "gradually inside it, at 5.0 s" in out[2]["why"]


def test_length_limits_and_a_draft_that_joined_shots():
    out, _ = swaprun.offer(_found([(0, 240), (240, 481), (481, 504)]), _beats(0, 240, 481, 504))
    assert [s["swappable"] for s in out] == [True, False, False]
    assert "over 10 s" in out[1]["why"] and "under 1 s" in out[2]["why"]
    out, off = swaprun.offer(_found([(i * 48, i * 48 + 48) for i in range(9)]), _beats(0, *range(96, 433, 48)))
    assert "9 shots and the draft joined" in off and not any(s["swappable"] for s in out)
    out, off = swaprun.offer(_found([(0, 96), (96, 144), (144, 192)]), _beats(0, 48, 96, 192))  # as many, but others
    assert off and not any(s["swappable"] for s in out)


# -- where it runs -------------------------------------------------------------------------------
def test_only_on_this_computer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    for name in ("SEAM_COMFYUI_URL", "SEAM_BACKEND", "SEAM_ALLOW_REMOTE_SWAP"):
        monkeypatch.delenv(name, raising=False)
    here = replace(Settings(), data_dir=tmp_path, comfy_base_url="http://127.0.0.1:8190")
    away = replace(here, comfy_base_url="http://192.168.1.20:8189")
    cloud = replace(here, comfy_base_url=backends.CLOUD_URL)
    assert swaprun.not_local(here) is None
    assert "COMFY_BASE_URL points to another" in swaprun.not_local(away)
    assert "never on Comfy Cloud" in swaprun.not_local(cloud)
    monkeypatch.setenv("SEAM_COMFYUI_URL", "http://gpu-box:8188")
    assert "SEAM_COMFYUI_URL points to another" in swaprun.not_local(here)
    monkeypatch.setenv("SEAM_ALLOW_REMOTE_SWAP", "1")
    assert swaprun.not_local(away) is None and "never on Comfy Cloud" in swaprun.not_local(cloud)


def test_missing_nodes_name_the_pack():
    have = {n["class_type"]: {} for n in swaprun.sent_graph().values()}
    assert swaprun.missing_nodes(have) is None
    assert swap.PACK_REPO in swaprun.missing_nodes({k: v for k, v in have.items() if not k.startswith("H3")})
    assert "SAM3_Detect" in swaprun.missing_nodes({k: v for k, v in have.items() if k != "SAM3_Detect"})
    assert "MaskToImage" in swaprun.missing_nodes({k: v for k, v in have.items() if k != "MaskToImage"})  # one `fill` adds


def test_a_node_that_does_not_take_what_is_sent():
    have = {n["class_type"]: {} for n in swaprun.sent_graph().values()}
    old = {**have, "H3CharacterSwapPrepareVideo": {"input": {"required": {"resolution": [["1080"], {}]}}}}
    assert "does not take resolution '768'" in swaprun.missing_nodes(old) and swap.PACK_COMMIT[:7] in swaprun.missing_nodes(old)
    multi = {**have, "SelectCLIPDevice": {"input": {"required": {"device": ["COMBO", {"options": ["cpu", "gpu:0"]}]}}}}
    assert "does not take device 'default'" in swaprun.missing_nodes(multi)


def test_a_mask_socket_of_another_type():
    have = _node_list()
    assert swaprun.missing_nodes(have) is None
    other = {**have, "H3CharacterSwapExpandMask": {**have["H3CharacterSwapExpandMask"], "output": ["IMAGE", "IMAGE"]}}
    why = swaprun.missing_nodes(other)
    assert "H3CharacterSwapExpandMask node gives IMAGE" in why and "version differs" in why and swap.PACK_COMMIT[:7] in why
    old = {**have, "MaskToImage": {**have["MaskToImage"], "output": ["LATENT"]}}
    assert "MaskToImage node gives LATENT" in swaprun.missing_nodes(old) and "Update ComfyUI" in swaprun.missing_nodes(old)
    gone = {**have, "MaskToImage": {**have["MaskToImage"], "output": []}}  # a list is an answer: the socket is not there
    assert "MaskToImage node has no output 0" in swaprun.missing_nodes(gone)
    assert "H3CharacterSwapExpandMask node has no output" in swaprun.missing_nodes(
        {**have, "H3CharacterSwapExpandMask": {**have["H3CharacterSwapExpandMask"], "output": []}})
    assert swaprun.missing_nodes({cls: {} for cls in have}) is None  # no socket data: not checked
    assert swaprun.missing_nodes({**other, "MaskToImage": {}}) is None  # nor with one end unknown


# -- the clip that is sent -----------------------------------------------------------------------
def test_24_in_30_is_sent_as_its_distinct_frames(tmp_path: Path):
    video = tmp_path / "pulldown.mp4"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x192:r=24:d=2,noise=alls=60:allf=t", "-vf", "fps=30", "-c:v", "libx264", "-crf", "10",
            "-pix_fmt", "yuv420p", str(video))
    p = swaprun.prepare(video, 0, 60, "sent", tmp_path / "work")
    assert p.plan.mode == "distinct" and p.source_frames == 60 and p.frames == len(p.plan.keep)
    assert len(sf.clock(p.sent).times) == p.frames and abs(media.probe(p.sent).fps - 24) < 0.01


# -- the job -------------------------------------------------------------------------------------
def test_a_shot_is_swapped_and_put_back_in_its_place(seam, reel: Path, tmp_path: Path):
    c, e, comfy = seam
    made = _remake(c, reel)
    assert [s["swappable"] for s in made["shots"]] == [True, True, False]
    assert all(s["url"] == b["url"] for s, b in zip(made["shots"], made["beats"]))
    folder = e.settings.data_dir / "remakes" / made["id"]
    assert sorted(p.name for p in folder.iterdir()) == ["remake.json", "source.mp4"]
    body = {"remake_id": made["id"], "shot": 2, "identity": _photo(c, tmp_path), "point": [160, 96], "seed": 7}
    assert c.post("/api/swaps", json=body).status_code == 422  # no consent
    body["consent"] = True
    assert c.post("/api/swaps", json={**body, "shot": 3}).status_code == 422
    assert c.post("/api/swaps", json={**body, "shot": 9}).status_code == 422
    assert c.post("/api/swaps", json={**body, "point": [900, 5]}).status_code == 422
    assert c.post("/api/swaps", json={**body, "remake_id": "../x"}).status_code == 404
    item = c.post("/api/swaps", json=body).json()
    assert item["status"] == "queued" and "comfy_job_id" not in item
    _run(e)
    item = c.get(f"/api/swaps/{item['id']}").json()
    assert item["status"] == "succeeded", item["error"]
    info = media.probe(Path(item["file"]))
    assert (info.width, info.height) == (320, 192) and info.has_audio and len(sf.clock(Path(item["file"])).times) == 36
    graph = comfy.submitted[0]
    assert graph["30"]["inputs"]["file"] == f"seam_swap_{item['id']}.mp4" and graph["801"]["inputs"]["seed"] == 7
    assert graph["31"]["inputs"]["duration_seconds"] == swap.run_seconds(36) and "conditioning" not in graph["103"]["inputs"]
    assert all(n.startswith("seam_swap_") for n in comfy.uploaded)

    assert [s["id"] for s in c.get("/api/swaps", params={"remake_id": made["id"]}).json()["swaps"]] == [item["id"]]

    assert c.delete(f"/api/remakes/{made['id']}").status_code == 204  # the video, the draft and the swap's clip
    assert not folder.exists() and not Path(item["file"]).exists() and e.store.list_swaps() == []
    assert not (e.settings.uploads_dir / body["identity"]).exists()  # and the photo


def test_a_remake_says_what_the_model_sees_when_made_and_when_read_again(seam, reel: Path):
    c, _, _ = seam
    made = _remake(c, reel)
    assert made["seen"] == {tier: [0, 0, 320, 192] for tier in swap.TIERS}  # already a size the pack takes
    assert c.get(f"/api/remakes/{made['id']}").json()["seen"] == made["seen"]


def test_the_photo_goes_with_its_last_use(seam, reel: Path, tmp_path: Path):
    c, e, _ = seam
    made, photo = _remake(c, reel), _photo(c, tmp_path)
    a, b = (e.create_swap(made["id"], 1, photo) for _ in range(2))
    for s in (a, b):
        e.cancel_swap(s.id)
    kept = e.settings.uploads_dir / photo
    e.remove_swap(a.id)
    assert kept.is_file()  # the other swap uses it
    job = e.store.create({"image_a": str(kept)})
    e.remove_swap(b.id)
    assert kept.is_file() and e.store.get(job.id)  # and so does a take
    left = e.settings.data_dir / "swap_work" / "x"
    left.mkdir(parents=True)
    e._worker = type("T", (), {"start": lambda self: None})()
    e.start()
    assert not left.exists()  # what a server stopped mid-swap leaves behind


def test_a_swapped_clip_is_an_upload_that_a_sequence_keeps_and_its_receipt_names(seam, reel: Path, tmp_path: Path):
    c, e, _ = seam
    made, photo = _remake(c, reel), _photo(c, tmp_path)
    item = e.create_swap(made["id"], 2, photo)
    assert c.post(f"/api/swaps/{item.id}/use").status_code == 409  # not finished
    assert c.post("/api/swaps/w00000000000/use").status_code == 404
    _run(e)
    up = c.post(f"/api/swaps/{item.id}/use").json()
    assert set(up) == set(made["beats"][1]["shot"])  # what an uploaded clip answers
    uploads = e.settings.uploads_dir
    assert up["clip"] != made["beats"][1]["shot"]["clip"]
    first = made["beats"][0]["shot"]
    seq = e.store.create_sequence(
        [{"first": str(uploads / s["first"]), "last": str(uploads / s["last"]), "clip": str(uploads / s["clip"])}
         for s in (first, up)], [None], 320, 192)
    assert c.delete(f"/api/remakes/{made['id']}").status_code == 204
    assert all((uploads / up[k]).is_file() for k in ("clip", "first", "last"))
    assert e.sequence_receipt(seq.id)["ai_edited"] == "AI-edited: person replaced in shots 2"
    plain = e.store.create_sequence(seq.shots[:1] * 2, [None], 320, 192)
    assert "ai_edited" not in e.sequence_receipt(plain.id)


def test_a_swapped_clip_goes_when_the_trash_takes_its_last_use(seam, reel: Path, tmp_path: Path):
    c, e, _ = seam
    made = _remake(c, reel)
    item = e.create_swap(made["id"], 2, _photo(c, tmp_path))
    _run(e)
    up = c.post(f"/api/swaps/{item.id}/use").json()
    uploads = e.settings.uploads_dir
    mine = [uploads / up[k] for k in ("clip", "first", "last")]
    mine.append(mine[0].with_suffix(".swapped"))
    shots = [{"first": str(uploads / s["first"]), "last": str(uploads / s["last"]), "clip": str(uploads / s["clip"])}
             for s in (made["beats"][0]["shot"], up)]
    seqs = [e.store.create_sequence(shots, [None], 320, 192) for _ in range(2)]
    take = e.store.create({"clip_a": str(mine[0]), "image_a": str(mine[2])})
    e.store.update(take.id, status="succeeded")
    assert c.delete(f"/api/remakes/{made['id']}").status_code == 204
    for seq in seqs:
        assert all(p.is_file() for p in mine)  # a sequence still uses it
        e.store.update_sequence(seq.id, status="succeeded")
        e.trash_sequence(seq.id)
        e.purge_trash(everything=True)
    assert all(p.is_file() for p in (mine[0], mine[2], mine[3]))  # and then a take does
    e.trash_job(take.id)
    e.purge_trash(everything=True)
    assert not mine[0].exists() and not mine[2].exists() and not mine[3].exists()
    assert all((uploads / made["beats"][0]["shot"][k]).is_file() for k in ("clip", "first", "last"))  # not swapped: stays


def _used_in_a_sequence(c: TestClient, e: Engine, reel: Path, tmp_path: Path):
    """A three-shot sequence of cuts with a swapped clip in the middle, its remake deleted: (sequence, the swapped
    clip, its two stills and its marker, the files of the plain shot)."""
    made = _remake(c, reel)
    item = e.create_swap(made["id"], 2, _photo(c, tmp_path))
    _run(e)
    up = c.post(f"/api/swaps/{item.id}/use").json()
    uploads = e.settings.uploads_dir
    mine = [uploads / up[k] for k in ("clip", "first", "last")]
    mine.append(mine[0].with_suffix(".swapped"))
    plain = made["beats"][0]["shot"]
    shots = [{"first": str(uploads / s["first"]), "last": str(uploads / s["last"]), "clip": str(uploads / s["clip"])}
             for s in (plain, up, plain)]
    seq = e.store.create_sequence(shots, [None, None], 320, 192)
    e.store.update_sequence(seq.id, status="succeeded")
    assert c.delete(f"/api/remakes/{made['id']}").status_code == 204 and all(p.is_file() for p in mine)
    return seq, mine, [uploads / plain[k] for k in ("clip", "first", "last")]


def test_a_swapped_shot_taken_out_of_a_sequence_leaves_no_files(seam, reel: Path, tmp_path: Path):
    c, e, _ = seam
    seq, mine, plain = _used_in_a_sequence(c, e, reel, tmp_path)
    e.edit_sequence(seq.id, [0, 2])
    assert not any(p.exists() for p in mine) and all(p.is_file() for p in plain)


def test_a_swapped_clip_that_is_open_waits_for_the_next_purge(seam, reel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    c, e, _ = seam
    seq, mine, _ = _used_in_a_sequence(c, e, reel, tmp_path)
    e.trash_sequence(seq.id)
    forget, tried = e._forget_upload, []

    def held(name: str, but: str = "") -> None:  # as Windows answers for a file a player still has open
        if name == mine[0].name and not tried:
            tried.append(name)
            raise PermissionError(name)
        forget(name, but)

    monkeypatch.setattr(e, "_forget_upload", held)
    assert e.purge_trash(everything=True) == {"removed": 1, "kept": 0}  # the purge itself went through
    assert mine[0].is_file() and mine[3].is_file()
    assert e.purge_trash(everything=True) == {"removed": 0, "kept": 0}
    assert not any(p.exists() for p in mine)


def test_a_marked_clip_waiting_in_a_form_survives_the_trash(seam):
    """Found in review: a take made from a swapped clip, used as a shot, is a marked copy no record names until the
    sequence is made. Reading the trash deleted it."""
    c, e, _ = seam
    clip = e.settings.uploads_dir / "0123456789abcdef.mp4"
    clip.write_bytes(b"clip")
    e.mark_ai_edited(clip.name)
    assert c.get("/api/trash").status_code == 200 and c.delete("/api/trash").status_code == 200
    assert clip.is_file() and clip.with_suffix(".swapped").is_file()


def test_a_copy_no_sequence_uses_goes_with_the_remake(seam, reel: Path, tmp_path: Path):
    c, e, _ = seam
    made = _remake(c, reel)
    item = e.create_swap(made["id"], 2, _photo(c, tmp_path))
    _run(e)
    up = c.post(f"/api/swaps/{item.id}/use").json()
    assert c.delete(f"/api/uploads/{up['id']}").status_code == 204 and (e.settings.uploads_dir / up["id"]).is_file()
    assert c.delete(f"/api/remakes/{made['id']}").status_code == 204
    assert not any((e.settings.uploads_dir / up[k]).exists() for k in ("clip", "first", "last"))


def test_a_deleted_clip_leaves_no_marker(seam, reel: Path, tmp_path: Path):
    c, e, _ = seam
    made, photo = _remake(c, reel), _photo(c, tmp_path)
    items = [e.create_swap(made["id"], shot, photo) for shot in (1, 2)]
    for item in items:
        _run(e)
        assert c.post(f"/api/swaps/{item.id}/use").status_code == 200
    assert list(e.settings.uploads_dir.glob("*.swapped"))
    assert c.delete(f"/api/remakes/{made['id']}").status_code == 204
    assert list(e.settings.uploads_dir.iterdir()) == []


def test_deleting_a_remake_takes_its_footage_but_not_what_a_sequence_uses(seam, reel: Path):
    c, e, _ = seam
    made = _remake(c, reel)
    names = {s[k] for s in made["draft"]["shots"] for k in ("clip", "first", "last", "image") if s.get(k)}
    used = made["draft"]["shots"][0]["clip"]
    e.store.create({"clip_a": str(e.settings.uploads_dir / used)})
    assert names <= {p.name for p in e.settings.uploads_dir.iterdir()}
    assert c.delete(f"/api/remakes/{made['id']}").status_code == 204
    assert {p.name for p in e.settings.uploads_dir.iterdir()} == {used}


def test_no_sequence_is_made_of_a_remake_deleted_meanwhile(seam, reel: Path, monkeypatch: pytest.MonkeyPatch):
    c, e, _ = seam
    made = _remake(c, reel)
    up = e.settings.uploads_dir
    shots = [{k: str(up / (s.get(k) or s["image"])) for k in ("first", "last")} | ({"clip": str(up / s["clip"])} if "clip" in s else {})
             for s in made["draft"]["shots"]]
    check = e._check_shots

    def deleted_after(*args) -> None:
        check(*args)
        e.remove_remake(made["id"])

    monkeypatch.setattr(e, "_check_shots", deleted_after)
    with pytest.raises(ValueError, match="file not found"):
        e.create_sequence(shots, made["draft"]["segments"])
    assert e.store.list_sequences() == []


def test_a_file_in_use_can_be_deleted_on_a_second_try(seam, reel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    c, e, _ = seam
    made, photo = _remake(c, reel), _photo(c, tmp_path)
    item = e.create_swap(made["id"], 1, photo)
    e.cancel_swap(item.id)
    unlink, busy = Path.unlink, {photo, "source.mp4"}

    def locked(self: Path, missing_ok: bool = False) -> None:
        if self.name in busy:
            raise PermissionError(13, "in use")
        unlink(self, missing_ok)

    monkeypatch.setattr(Path, "unlink", locked)
    r = c.delete(f"/api/swaps/{item.id}")
    assert r.status_code == 409 and "in use" in r.json()["detail"] and e.store.get_swap(item.id)
    busy.discard(photo)
    assert c.delete(f"/api/remakes/{made['id']}").status_code == 409 and c.get(f"/api/remakes/{made['id']}").status_code == 200
    busy.clear()
    assert c.delete(f"/api/remakes/{made['id']}").status_code == 204
    assert not list(e.settings.uploads_dir.iterdir())


def test_a_refused_photo_can_be_taken_back(seam, reel: Path, tmp_path: Path):
    c, e, _ = seam
    made, photo = _remake(c, reel), _photo(c, tmp_path)
    kept = e.settings.uploads_dir / photo
    item = e.create_swap(made["id"], 1, photo)
    assert c.delete(f"/api/uploads/{photo}").status_code == 204 and kept.is_file()  # a swap uses it
    e.store.remove_swap(item.id)
    assert c.delete(f"/api/uploads/{photo}").status_code == 204 and not kept.exists()
    assert c.delete(f"/api/uploads/{photo}").status_code == 404 and c.delete("/api/uploads/seam.db").status_code == 400


def test_a_variable_rate_video_is_not_offered(seam):
    out, off = swaprun.offer({**_found([(0, 48), (48, 96)]), "variable": True}, _beats(0, 48, 96))
    assert "variable frame rate" in off and not any(s["swappable"] for s in out)


def test_a_frame_off_its_time_turns_the_swap_off_but_not_the_remake(seam, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    c, _, _ = seam
    video = tmp_path / "bframes.mp4"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x192:r=30:d=2", "-f", "lavfi", "-i", "mandelbrot=s=320x192:r=30,trim=duration=1.5",
            "-filter_complex", "[0:v]setsar=1[a];[1:v]setsar=1[b];[a][b]concat=n=2:v=1:a=0", "-c:v", "libx264", "-bf", "2",
            "-pix_fmt", "yuv420p", "-video_track_timescale", "90000", str(video))
    found = remake.analyze(video)
    assert "variable" not in found
    assert all(s["swappable"] for s in _remake(c, video)["shots"])

    read = cuts.read

    def late(*args, **kwargs):  # every second frame 1.2 ms late: steady enough to remake, not to swap
        frames = read(*args, **kwargs)
        return replace(frames, times=[t + 0.0012 * (i % 2) for i, t in enumerate(frames.times)])

    monkeypatch.setattr(cuts, "read", late)
    got = remake.analyze(video)
    assert got["variable"] and "video" not in got and got["shots"] == found["shots"]  # no constant copy
    made = _remake(c, video)
    assert len(made["beats"]) == 2
    assert all(not s["swappable"] and "variable frame rate" in s["why"] for s in made["shots"])


def test_an_average_rate_off_the_stated_one_turns_the_swap_off(seam, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    c, _, _ = seam
    video = tmp_path / "plain.mp4"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x192:r=30:d=2", "-f", "lavfi", "-i", "mandelbrot=s=320x192:r=30,trim=duration=1.5",
            "-filter_complex", "[0:v]setsar=1[a];[1:v]setsar=1[b];[a][b]concat=n=2:v=1:a=0", "-c:v", "libx264",
            "-pix_fmt", "yuv420p", str(video))
    info = media.probe(video)
    assert abs(info.average - info.fps) < 0.01 * info.fps and "variable" not in remake.analyze(video)
    probe = media.probe
    # frames on their times, but fewer of them than the stated rate over the stream's length (a last frame held long)
    monkeypatch.setattr(media, "probe", lambda path: replace(probe(path), average=probe(path).average * 27.5 / 30))
    got = remake.analyze(video)
    assert got["variable"] and "video" not in got  # no constant copy: the remake itself is unchanged
    made = _remake(c, video)
    assert len(made["beats"]) == 2
    assert all(not s["swappable"] and "variable frame rate" in s["why"] for s in made["shots"])


def test_what_is_sent_to_this_computer_stays_on_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.2:9")
    monkeypatch.delenv("SEAM_ALLOW_REMOTE_SWAP", raising=False)
    here = replace(Settings(), data_dir=tmp_path, comfy_base_url="http://127.0.0.1:8190")
    http = backends.make_client(here, backends.LOCAL)._low._client
    assert not http.trust_env and not http.follow_redirects and not http._mounts
    away = backends.make_client(replace(here, comfy_base_url="http://192.168.1.20:8189"), backends.LOCAL)._low._client
    assert away.trust_env and away.follow_redirects  # another machine keeps the SDK's own client
    monkeypatch.setenv("SEAM_ALLOW_REMOTE_SWAP", "1")  # opted in: the photo goes there, so the same rule does
    away = backends.make_client(replace(here, comfy_base_url="http://192.168.1.20:8189"), backends.LOCAL)._low._client
    assert not away.trust_env and not away.follow_redirects and not away._mounts
    assert backends.direct("http://gpu-box:8189") and not backends.direct(backends.CLOUD_URL)


def _serve(seen: list[str], location: str = "") -> ThreadingHTTPServer:
    """A node list, or with `location` a redirect there; every path asked is kept in `seen`."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.path)
            self.send_response(302 if location else 200)
            if location:
                self.send_header("Location", location + self.path)
            body = b"" if location else b'{"KSampler": {}}'
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True).start()
    return httpd


def test_reads_of_this_computer_take_no_proxy_and_no_redirect(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    for name in ("NO_PROXY", "no_proxy", "SEAM_ALLOW_REMOTE_SWAP"):
        monkeypatch.delenv(name, raising=False)
    there, here, proxied = [], [], []
    second = _serve(there)
    first = _serve(here, f"http://127.0.0.1:{second.server_port}")
    sink = _serve(proxied)
    try:
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{sink.server_port}")
        settings = replace(Settings(), data_dir=tmp_path)
        url = f"http://127.0.0.1:{first.server_port}"
        monkeypatch.setenv("SEAM_COMFYUI_URL", url)
        assert model_status._fetch(settings, backends.LOCAL) is None and doctor._get(f"{url}/object_info") is None
        assert len(here) == 2 and not there
        url = f"http://127.0.0.1:{second.server_port}"
        monkeypatch.setenv("SEAM_COMFYUI_URL", url)
        assert model_status._fetch(settings, backends.LOCAL) == doctor._get(f"{url}/object_info") == {"KSampler": {}}
        assert not proxied
    finally:
        for httpd in (first, second, sink):
            httpd.shutdown()
            httpd.server_close()


def test_no_swap_starts_in_a_remake_being_deleted(seam, reel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    c, e, _ = seam
    made, photo = _remake(c, reel), _photo(c, tmp_path)
    old = e.create_swap(made["id"], 1, photo)
    e.cancel_swap(old.id)
    got: list[object] = []

    def create() -> None:
        try:
            got.append(e.create_swap(made["id"], 1, photo))
        except KeyError as err:
            got.append(err)

    late, forget = threading.Thread(target=create), e._forget_swap

    def slow(item) -> None:
        late.start()
        late.join(0.3)
        forget(item)

    monkeypatch.setattr(e, "_forget_swap", slow)
    e.remove_remake(made["id"])
    late.join(10)
    assert isinstance(got[0], KeyError) and e.store.list_swaps() == []


def test_nodes_installed_a_moment_ago_are_seen(seam, reel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    c, e, _ = seam
    made, photo = _remake(c, reel), _photo(c, tmp_path)
    have = {n["class_type"]: {} for n in swaprun.sent_graph().values()}
    monkeypatch.setattr(model_status, "object_info", lambda _s, _b, refresh=False: have if refresh else {"KSampler": {}})
    assert e.create_swap(made["id"], 1, photo).status == "queued"
    assert c.get("/api/swaps").json()["unavailable"] is None
    monkeypatch.setattr(model_status, "object_info", lambda _s, _b, refresh=False: {"KSampler": {}})
    assert "h3_character_swap" in c.get("/api/swaps").json()["unavailable"]  # still missing when asked again


@pytest.mark.parametrize(("offered", "asked", "status"), [("768", "480", 409), ("480", "480", 201), ("480", "768", 409)])
def test_readiness_checks_the_quality_asked_for(seam, reel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                offered: str, asked: str, status: int):
    c, e, _ = seam
    made, photo = _remake(c, reel), _photo(c, tmp_path)
    info = _node_list()
    info["H3CharacterSwapPrepareVideo"]["input"]["required"]["resolution"] = [[offered], {}]
    monkeypatch.setattr(model_status, "object_info", lambda _s, _b, refresh=False: info)
    r = c.post("/api/swaps", json={"remake_id": made["id"], "shot": 1, "identity": photo, "consent": True, "tier": asked})
    assert r.status_code == status, r.text
    if status == 409:
        assert f"does not take resolution '{asked}'" in r.json()["detail"] and e.store.list_swaps() == []


def test_a_shot_after_the_sound_ends(seam, tmp_path: Path):
    video = tmp_path / "short_sound.mp4"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x192:r=24:d=4", "-f", "lavfi", "-i", "sine=duration=1", "-c:v", "libx264",
            "-pix_fmt", "yuv420p", "-c:a", "aac", str(video))
    p = swaprun.prepare(video, 48, 96, "sent", tmp_path / "work")
    assert p.frames == 48 and not media.probe(p.sent).has_audio


def test_a_resampled_shot_must_come_back_whole(tmp_path: Path):
    video = tmp_path / "pal.mp4"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x192:r=25:d=2", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video))
    p = swaprun.prepare(video, 0, 50, "sent", tmp_path / "work")
    assert p.plan.keep is None and p.frames == 48
    for n in (48, 47, 36, 49):
        back = tmp_path / f"{n}.mp4"
        _ffmpeg("-i", str(p.sent), "-frames:v", str(n), "-c:v", "libx264", str(back))
        if n in (48, 47):
            notes = swaprun.finish(p, back, [], swap.DEFAULT_TIER, tmp_path / "done.mp4", tmp_path / "w")
            assert len(sf.clock(tmp_path / "done.mp4").times) == 50
            assert any("one frame short" in x for x in notes) == (n == 47)
        else:
            with pytest.raises(ValueError, match=f"{n} frames for the 48 asked"):
                swaprun.finish(p, back, [], swap.DEFAULT_TIER, tmp_path / "done.mp4", tmp_path / "w")


def test_a_phone_video_has_its_upright_size(tmp_path: Path):
    flat, turned = tmp_path / "flat.mp4", tmp_path / "turned.mp4"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=640x360:r=24:d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(flat))
    _ffmpeg("-display_rotation", "90", "-i", str(flat), "-c", "copy", str(turned))
    assert [(i.width, i.height) for i in map(media.probe, (flat, turned))] == [(640, 360), (360, 640)]
    media.frame_at(turned, 0.2).save(tmp_path / "f.png")
    assert media.image_size(tmp_path / "f.png") == (360, 640)


def test_one_failed_swap_leaves_the_others(seam, reel: Path, tmp_path: Path):
    c, e, comfy = seam
    made, photo = _remake(c, reel), _photo(c, tmp_path)
    ids = [c.post("/api/swaps", json={"remake_id": made["id"], "shot": 2, "identity": photo, "consent": True}).json()["id"]
           for _ in range(3)]
    for trim in (0, 5, 1):  # whole, five frames short, one short
        comfy.trim = trim
        _run(e)
    a, b, held = (e.store.get_swap(i) for i in ids)
    assert a.status == "succeeded" and b.status == "failed" and "31 frames for the 36 sent" in b.error
    assert held.status == "succeeded" and any("one frame short" in n for n in held.notes)


def test_a_cancelled_swap_never_reaches_comfyui(seam, reel: Path, tmp_path: Path):
    c, e, comfy = seam
    made, photo = _remake(c, reel), _photo(c, tmp_path)
    body = {"remake_id": made["id"], "shot": 1, "identity": photo, "consent": True}
    item = c.post("/api/swaps", json=body).json()
    assert c.delete(f"/api/swaps/{item['id']}").status_code == 422 and c.delete(f"/api/remakes/{made['id']}").status_code == 422
    assert c.post(f"/api/swaps/{item['id']}/cancel").json()["status"] == "cancelled"
    _run(e)
    assert not comfy.submitted and not comfy.uploaded  # the photo stayed in Seam's folder too
    assert c.delete(f"/api/swaps/{item['id']}").status_code == 204 and c.get(f"/api/swaps/{item['id']}").status_code == 404
    running = e.create_swap(made["id"], 1, _photo(c, tmp_path))  # the photo went with its only swap
    e.store.update_swap(running.id, status="running", comfy_job_id="comfy-1")
    assert c.post(f"/api/swaps/{running.id}/cancel").json()["status"] == "cancelled" and comfy.cancelled


def test_restart_reattaches_or_says_the_submit_is_unknown(seam, reel: Path, tmp_path: Path):
    c, e, comfy = seam
    made, photo = _remake(c, reel), _photo(c, tmp_path)
    a, b, q = (e.create_swap(made["id"], 1, photo) for _ in range(3))
    while not e._queue.empty():
        e._queue.get_nowait()
    e.store.update_swap(a.id, status="running", comfy_job_id="comfy-1")
    e.store.update_swap(b.id, submitting_at=1.0)
    e._worker = type("T", (), {"start": lambda self: None})()
    e.start()
    assert e._queue.get_nowait() == SWAP + a.id and e._queue.empty()
    assert "may still be rendering" in e.store.get_swap(b.id).error and e.store.get_swap(q.id).status == "interrupted"
    comfy._upload(e._remake_source(made["id"]))  # what ComfyUI holds from before
    comfy.trim = len(sf.clock(e._remake_source(made["id"])).times) - 48
    e._run_swap(a.id)
    assert e.store.get_swap(a.id).status == "succeeded" and not comfy.submitted  # put back, never sent twice


def test_what_is_kept_and_for_how_long(seam, reel: Path, tmp_path: Path):
    c, e, _ = seam
    stills = _remake(c, reel, footage=False)
    assert "shots" not in stills
    joined = _remake(c, reel, max_beats=2)
    assert not any(s["swappable"] for s in joined["shots"]) and any("swapping a person is off" in n for n in joined["notes"])
    root = e.settings.data_dir / "remakes"
    assert not list(root.glob("*/source.*"))
    photo, (old, used, new) = _photo(c, tmp_path), [_remake(c, reel) for _ in range(3)]
    e.create_swap(used["id"], 1, photo)
    for m in (old, used):
        os.utime(root / m["id"] / "source.mp4", (time.time() - 8 * 86400,) * 2)
    e.purge_remakes()
    assert {p.parent.name for p in root.glob("*/source.*")} == {used["id"], new["id"]}
    r = c.post("/api/swaps", json={"remake_id": old["id"], "shot": 1, "identity": photo, "consent": True})
    assert r.status_code == 422 and "no longer has this video" in r.json()["detail"]


def test_a_video_with_no_shot_to_swap_says_why(seam, tmp_path: Path):
    c, e, _ = seam
    video = tmp_path / "quick.mp4"
    _ffmpeg("-f", "lavfi", "-i", "color=c=black:s=320x192:r=24:d=0.75", "-f", "lavfi", "-i", "color=c=white:s=320x192:r=24:d=0.75",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0", "-pix_fmt", "yuv420p", str(video))
    made = _remake(c, video)
    assert not any(s["swappable"] for s in made["shots"])
    assert made["notes"].count("no shot of this video can have its person swapped: under 1 s: stays a still") == 1
    assert not list(e.settings.data_dir.glob("remakes/*/source.*"))


def test_refused_in_words_on_cloud(seam, reel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    c, e, _ = seam
    made, photo = _remake(c, reel), _photo(c, tmp_path)
    monkeypatch.setattr(backends, "current", lambda _s: (backends.CLOUD, "test"))
    r = c.post("/api/swaps", json={"remake_id": made["id"], "shot": 1, "identity": photo, "consent": True})
    assert r.status_code == 409 and "never on Comfy Cloud" in r.json()["detail"] and e.store.list_swaps() == []


# -- licenses and readiness ----------------------------------------------------------------------
def test_the_first_swap_needs_the_licenses_accepted(seam, reel: Path, tmp_path: Path):
    c, e, _ = seam
    made, photo = _remake(c, reel), _photo(c, tmp_path)
    (e.settings.data_dir / "licenses.json").unlink()  # the weights came another way
    offered = c.get("/api/swaps").json()["licenses"]
    assert offered["accepted"] is False
    assert [x["name"] for x in offered["items"]] == ["MiniMax H3 Community License", "SAM License", "MiniMax H3 Community License (Turbo LoRA)"]
    assert all(x["url"].startswith("https://huggingface.co/") and "note" in x for x in offered["items"])
    body = {"remake_id": made["id"], "shot": 1, "identity": photo, "consent": True}
    r = c.post("/api/swaps", json=body)
    assert r.status_code == 409 and "licenses" in r.json()["detail"] and e.store.list_swaps() == []
    assert c.post("/api/swaps/licenses", json={"accept": False}).status_code == 422
    assert c.post("/api/swaps/licenses", json={}).status_code == 422
    assert c.get("/api/swaps").json()["licenses"]["accepted"] is False
    assert c.post("/api/swaps/licenses", json={"accept": True}).json() == {**offered, "accepted": True}
    assert c.get("/api/swaps").json()["licenses"]["accepted"] is True
    assert c.post("/api/swaps", json=body).status_code == 201
    assert downloads.acceptances(e.settings.data_dir)[-1]["set"] == "swap"  # where a download records it too


def test_the_cli_stops_at_the_licenses(seam, reel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    import httpx

    from seam import cli

    c, e, _ = seam
    made = _remake(c, reel)
    _photo(c, tmp_path)  # leaves face.png
    (e.settings.data_dir / "licenses.json").unlink()
    monkeypatch.setattr(httpx, "Client", lambda **_: c)
    # cli's own name only: on Linux, waiting for ffmpeg calls time.sleep too
    monkeypatch.setattr(cli, "time", types.SimpleNamespace(sleep=lambda _: _run(e)))
    argv = ["swap", made["id"], str(tmp_path / "face.png"), "--shot", "1", "--consent", "-o", str(tmp_path / "new" / "out.mp4")]
    with pytest.raises(SystemExit, match="--accept-licenses"):
        cli.main(argv)
    out = capsys.readouterr().out
    assert "SAM License: https://" in out and "excludes the US" in out and e.store.list_swaps() == []
    assert cli.main([*argv, "--accept-licenses"]) == 0
    assert media.probe(tmp_path / "new" / "out.mp4").width == 320  # the clip itself, not an error page saved as .mp4
    assert downloads.swap_licenses(e.settings.data_dir)["accepted"]
    done = len(e.store.list_swaps())
    with pytest.raises(SystemExit, match="is a folder"):  # found before anything is sent or rendered
        cli.main([*argv[:-1], str(tmp_path)])
    assert len(e.store.list_swaps()) == done
    monkeypatch.setattr(c, "get", lambda url, **kw: httpx.Response(404))  # only the download: the calls go through request
    with pytest.raises(SystemExit, match="could not be fetched"):
        cli.main([*argv[:-1], str(tmp_path / "lost.mp4")])
    assert not (tmp_path / "lost.mp4").exists()


def test_mcp_returns_the_licenses_until_the_user_says_yes(monkeypatch: pytest.MonkeyPatch):
    import asyncio

    from seam import mcp_server

    calls: list[tuple[str, str]] = []

    async def req(method: str, path: str, **kw):
        calls.append((method, path))
        if (method, path) == ("GET", "/api/swaps"):
            return {"licenses": {"accepted": False, "items": [{"name": "SAM License", "url": "u", "note": ""}]}}
        return {"id": "w1"}

    async def upload(path: str, role: str):
        calls.append(("UPLOAD", path))
        return {"id": "p.png"}

    monkeypatch.setattr(mcp_server, "_req", req)
    monkeypatch.setattr(mcp_server, "_upload", upload)
    out = asyncio.run(mcp_server.swap_person("r1", 1, "face.png", True))
    assert out["queued"] is False and out["licenses"][0]["name"] == "SAM License" and "accept_licenses=True" in out["next"]
    assert calls == [("GET", "/api/swaps")]  # the photo stayed where it was
    calls.clear()
    assert asyncio.run(mcp_server.swap_person("r1", 1, "face.png", True, accept_licenses=True)) == {"id": "w1"}
    assert calls == [("POST", "/api/swaps/licenses"), ("UPLOAD", "face.png"), ("POST", "/api/swaps")]


def _node_list(without: tuple[str, ...] = ()) -> dict:
    """Every node of the swap graph, its loaders offering the graph's model files but `without`."""
    info: dict = {n["class_type"]: {"input": {"required": {}}} for n in swaprun.sent_graph().values()}
    for cls, field, name in model_files(swaprun.sent_graph()):
        options = info[cls]["input"]["required"].setdefault(field, [[]])[0]
        if name not in without:
            options.append(name)
    info["H3CharacterSwapExpandMask"]["output"] = ["MASK", "IMAGE"]  # the sockets of the mask export
    info["MaskToImage"]["output"] = ["IMAGE"]
    info["MaskToImage"]["input"]["required"]["mask"] = ["MASK"]
    info["SaveImage"]["input"]["required"]["images"] = ["IMAGE"]
    return info


def test_readiness_names_the_model_files_comfyui_does_not_offer(seam, reel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    c, e, _ = seam
    made, photo = _remake(c, reel), _photo(c, tmp_path)
    lora = "h3_character_swap_v1.5.safetensors"
    offers = {"info": _node_list((lora,))}
    monkeypatch.setattr(model_status, "object_info", lambda _s, _b, refresh=False: offers["info"])
    why = c.get("/api/swaps").json()["unavailable"]
    assert lora in why and "Models panel" in why and "sam3.1" not in why
    r = c.post("/api/swaps", json={"remake_id": made["id"], "shot": 1, "identity": photo, "consent": True})
    assert r.status_code == 409 and lora in r.json()["detail"]
    offers["info"] = _node_list()
    assert c.get("/api/swaps").json()["unavailable"] is None
    offers["info"] = {cls: {} for cls in _node_list()}  # no list to read: not checked, never missing
    assert c.get("/api/swaps").json()["unavailable"] is None and model_status.swap_state(offers["info"])[0] == "not_checked"
