"""One swap, from a kept reference video to a finished clip: which shots can be swapped, where it may run, the clip
that is sent, and what comes back put in its place. Files and checks only; the engine submits and waits."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from . import backend as backends
from . import cuts, media, remake, swap, swapframes
from .config import Settings
from .doctor import _listed, model_files

MAX_FRAMES = round(swap.MAX_SECONDS * swap.FPS)


# -- which shots ---------------------------------------------------------------------------------
def why_not(shot: dict[str, Any], found: dict[str, Any]) -> str | None:
    """Why this shot of `remake.analyze`'s answer can't be swapped, in words; None when it can. The model needs one
    continuous take: a cut or a gradual change of picture inside would put the person on two pictures."""
    seconds = shot["end"] - shot["start"]
    if seconds > swap.MAX_SECONDS + 0.001:
        return f"over {swap.MAX_SECONDS:g} s; split the source or leave this shot as it is"
    if seconds < swap.MIN_SECONDS - 0.001:
        return f"under {swap.MIN_SECONDS:g} s: stays a still"
    first, end = shot["start_frame"], shot["end_frame"]
    fps = found["source"]["fps"]
    if at := next((c for c in found.get("cuts", ()) if first < c < end), None):
        return f"a cut or a flash inside it, at {at / fps:.1f} s; pick one shot"
    if span := next((h for h in found.get("handoffs", ()) if h["start_frame"] < end and h["end_frame"] > first), None):
        return (f"the picture seems to change gradually inside it, at {span['start']:.1f} s (a dissolve, a whip, or a "
                "camera move); pick one shot")
    return None


def offer(found: dict[str, Any], beats: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """(the source shots with `shot` (from 1), `swappable` and `why`, a note). Swapping is off when the draft joined
    or split shots: its beats would not be the shots."""
    shots = found["shots"]
    # not the counts alone: a long shot split and two short ones joined can add up to the same number
    same = [(s["start"], s["end"]) for s in shots] == [(b["start"], b["end"]) for b in beats]
    off = "" if same else (f"this video has {len(shots)} shots and the draft joined or split some of them (it has "
                           f"{len(beats)}), so swapping a person is off for it: it needs one shot of the draft per shot "
                           "of the video")
    if found.get("variable"):  # the frames of the constant-rate copy are not the video's own
        off = f"swapping a person is off for it: {swapframes.VFR_HINT}"
    out = []
    for i, s in enumerate(shots):
        why = off or why_not(s, found)
        out.append({"shot": i + 1, **{k: s[k] for k in ("start", "end", "start_frame", "end_frame")},
                    "swappable": why is None, "why": why})
    return out, off


# -- where it may run ----------------------------------------------------------------------------
def not_local(settings: Settings) -> str | None:
    """Why a swap may not run with these settings: photos of real people stay on this computer. Seam can only check
    the addresses it talks to, not where a proxy on this computer forwards."""
    if backends.is_cloud_url(settings.comfy_base_url) or backends.current(settings)[0] == backends.CLOUD:
        return "Swapping a person runs only on your own ComfyUI, never on Comfy Cloud. Switch to this machine first."
    if os.environ.get("SEAM_ALLOW_REMOTE_SWAP") == "1":
        return None
    comfyui = os.environ.get("SEAM_COMFYUI_URL", "http://127.0.0.1:8188")
    for name, url in (("COMFY_BASE_URL", settings.comfy_base_url), ("SEAM_COMFYUI_URL", comfyui)):
        if not backends.is_loopback(url):
            return (f"Swapping a person runs only on this computer, and {name} points to another one. "
                    "Set SEAM_ALLOW_REMOTE_SWAP=1 if that machine is yours.")
    return None


def sent_graph(tier: str = swap.DEFAULT_TIER) -> dict[str, Any]:
    """The graph as a run sends it (`fill` adds nodes and sets values), to check a ComfyUI against."""
    return swap.fill(swap.load_graph(), swap.Options(video="", identity="", frames=1, prefix="", tier=tier))


def _other_version(cls: str, what: str) -> str:
    return (f"ComfyUI's {cls} node {what}: its version differs from the one Seam uses. "
            + (f"Install commit {swap.PACK_COMMIT[:7]} of {swap.PACK_REPO}." if cls.startswith("H3") else "Update ComfyUI."))


def missing_nodes(info: dict[str, Any], tier: str = swap.DEFAULT_TIER) -> str | None:
    """What ComfyUI lacks to run the graph at this quality, in words, from its live node list."""
    graph = sent_graph(tier)
    missing = sorted({n["class_type"] for n in graph.values()} - set(info))
    if not missing:  # the nodes are there: do they take the values that are sent?
        for cls, field in (("H3CharacterSwapPrepareVideo", "resolution"), ("SelectCLIPDevice", "device")):
            value = next(n["inputs"][field] for n in graph.values() if n["class_type"] == cls)
            offered = _listed(info, cls, field)
            if offered is not None and value not in offered:
                return _other_version(cls, f"does not take {field} {value!r}")
        for node, field in ((swap.MASK_IMAGE, "mask"), (swap.MASK_SAVE, "images")):  # the mask export `fill` adds
            source, slot = graph[node]["inputs"][field]
            cls, target = graph[source]["class_type"], graph[node]["class_type"]
            outputs = info[cls].get("output")
            if isinstance(outputs, list) and slot >= len(outputs):  # a list is an answer: that socket is not there
                return _other_version(cls, f"has no output {slot}")
            inputs = info[target].get("input", {})
            spec = {**inputs.get("required", {}), **inputs.get("optional", {})}.get(field)
            given, taken = outputs[slot] if outputs else None, spec[0] if spec else None
            if isinstance(given, str) and isinstance(taken, str) and given != taken:  # otherwise: not checked
                return _other_version(cls, f"gives {given} where {target}.{field} takes {taken}")
        return None
    if any(m.startswith("H3CharacterSwap") for m in missing):
        return (f"ComfyUI does not have the h3_character_swap nodes. Install them from {swap.PACK_REPO} "
                f"(commit {swap.PACK_COMMIT[:7]}, folder worker_nodes/h3_character_swap) into custom_nodes, then restart ComfyUI.")
    return f"ComfyUI does not have the node(s) {', '.join(missing)}. Update ComfyUI."


def model_state(info: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(the graph's model files ComfyUI's node list does not offer, the ones it gives no list to check against)."""
    missing, unread = set(), set()
    for node, field, name in model_files(sent_graph()):
        offered = _listed(info, node, field)
        if offered is None:
            unread.add(name)
        elif name not in offered:
            missing.add(name)
    return sorted(missing), sorted(unread)


def missing_files(info: dict[str, Any]) -> str | None:
    if missing := model_state(info)[0]:
        return (f"ComfyUI does not list the swap model file(s) {', '.join(missing)}. "
                "Get them from the Models panel (Person swap).")
    return None


# -- the clip that is sent -----------------------------------------------------------------------
@dataclass(frozen=True)
class Prepared:
    source: Path  # the shot itself, to the frame, with its sound
    sent: Path  # what the model gets
    plan: swapframes.Plan
    source_frames: int
    frames: int  # at 24 fps, what the run is asked for


def _small(width: int, height: int) -> tuple[int, int]:
    return swapframes.SMALL if width >= height else swapframes.SMALL[::-1]


def prepare(video: Path, first: int, end: int, name: str, work: Path) -> Prepared:
    """The shot (frames `first` up to `end`, excluded) as files in `work`. The same video and frames always give the
    same plan, so a run found again after a restart is put back as it was sent."""
    work.mkdir(parents=True, exist_ok=True)
    info = media.probe(video)
    source = remake._cut(video, first / info.fps, end / info.fps, work / "source.mp4", info)
    gray = swapframes.gray(source, 0, end - first, _small(info.width, info.height))
    if len(gray) != end - first:
        raise RuntimeError(f"the shot came out with {len(gray)} frames instead of {end - first}")
    plan = swapframes.plan(info.fps, swapframes.frame_diffs(gray))
    if plan.keep is not None and len(plan.keep) > MAX_FRAMES:  # a repeat or two missed near the length limit
        plan = swapframes.Plan("resampled", None, "the shot is at the length limit, so the model set its own frame rhythm")
    sent = work / f"{name}.mp4"  # ComfyUI keeps this name in its input folder
    if plan.keep is None:
        shutil.copyfile(source, sent)
        return Prepared(source, sent, plan, len(gray), min(MAX_FRAMES, max(1, round(len(gray) * swap.FPS / info.fps))))
    dropped = sorted(set(range(len(gray))) - set(plan.keep))
    pick = f"select='not({'+'.join(f'eq(n,{i})' for i in dropped)})'," if dropped else ""
    audio = ["-map", "0:a:0", "-c:a", "copy"] if media.probe(source).has_audio else ["-an"]  # the sound may end before this shot
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(source), "-map", "0:v:0", "-vf",
                    f"{pick}setpts=N/({swap.FPS}*TB)", "-r", str(swap.FPS), *audio, "-c:v", "libx264", "-crf", "12",
                    "-preset", "veryfast", "-pix_fmt", "yuv420p", str(sent)], check=True, capture_output=True, timeout=300)
    return Prepared(source, sent, plan, len(gray), len(plan.keep))


# -- what comes back -----------------------------------------------------------------------------
def _outside(masks: list[Path], size: tuple[int, int]) -> np.ndarray:
    """Where each saved mask leaves the picture alone, at the size frames are compared at."""
    return np.stack([np.asarray(Image.open(m).convert("L").resize(size, Image.Resampling.BOX)) < 1 for m in masks])


def finish(p: Prepared, generated: Path, masks: list[Path], tier: str, dst: Path, work: Path) -> list[str]:
    """The swapped shot at `dst`: the source's size, rate, frame count and sound. Returns what to tell the user;
    raises when the result does not fit its place."""
    info = media.probe(p.source)
    area = swap.seen_area(info.width, info.height, *swap.canvas(tier, info.width, info.height))
    size = _small(info.width, info.height)
    result = swapframes.gray(generated, 0, 10 * MAX_FRAMES, size)  # all of them: a run too long is refused below
    if p.plan.keep is None and len(result) not in (p.frames, p.frames - 1):  # `order` checks the frame-for-frame ones
        raise ValueError(f"the swap came back with {len(result)} frames for the {p.frames} asked for; run it again")
    frames, note = swapframes.order(p.plan, p.source_frames, len(result), p.frames)
    notes = [n for n in (p.plan.note, note) if n]
    if p.plan.keep is None:
        notes.append("the model resampled this shot's frames, so its timing was not checked: watch the cut")
    else:
        verdict = None
        if len(masks) in (len(result), len(p.plan.keep)):
            x, y, w, h = area
            seen = swapframes.gray(p.source, 0, p.source_frames, size, vf=f"crop={w}:{h}:{x}:{y}")[p.plan.keep]
            verdict = swapframes.alignment(seen, result, _outside(masks, size))
        if verdict == "shifted":
            raise RuntimeError("the swap came back a frame out of step with the video; run it again")
        if verdict is None:
            notes.append("timing not checked: watch the cut")
    swapframes.place(generated, p.source, frames, area, dst, work / "place")
    made = cuts.read(dst, fps=info.fps)
    inside, gradual, _ = cuts.handoffs(made.gray, made.fps, remake.SHORTEST)
    if jumps := sorted([c.frame for c in inside] + [g.start for g in gradual]):
        notes.append("the picture seems to jump at " + ", ".join(f"{f / made.fps:.1f} s" for f in jumps) + ": look there first")
    return notes


def options(video: str, identity: str, p: Prepared, prefix: str, *, tier: str, seed: int, prompt: str,
            point: tuple[float, float] | None, recover: bool) -> swap.Options:
    info = media.probe(p.source)
    o = swap.Options(video=video, identity=identity, frames=p.frames, prefix=prefix, tier=tier, seed=seed,
                     prompt=prompt or None, recover=recover)
    return o if point is None else replace(o, point=swap.prepared_point(*point, info.width, info.height, tier))
