"""`seam` command line: run the server, list presets, or make one transition without the UI."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="seam", description="Open-source AI transitions on ComfyUI.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the web app + REST API")
    sub.add_parser("presets", help="list transition presets")
    mk = sub.add_parser("make", help="make one transition (no server needed)")
    mk.add_argument("image_a", type=Path)
    mk.add_argument("image_b", type=Path)
    mk.add_argument("--preset", required=True, help="a preset id from `seam presets`")
    mk.add_argument("--model", help="an id from `seam models` (default: the effect's own model)")
    mk.add_argument("--seed", type=int)
    mk.add_argument("--seconds", type=int, default=5, help="take length; `seam presets` lists each effect's lengths")
    mk.add_argument("--extra", default="", help="text appended to the preset prompt")
    mk.add_argument("-o", "--out", type=Path, default=Path("seam_transition.mp4"))
    sq = sub.add_parser("sequence", help="one video through several shots (talks to a running `seam serve`)")
    sqs = sq.add_subparsers(dest="action", required=True)
    sm = sqs.add_parser("make", help="render shot 1 -> shot 2 -> ... and join them into one video")
    sm.add_argument("shots", type=Path, nargs="+", help="2-8 images or 1-6 s clips, in order")
    sm.add_argument("--preset", required=True, help="one effect for every hand-off, or one per hand-off: smoke,ink")
    sm.add_argument("--seconds", default="5", help="one length, or one per hand-off: 5,10")
    sm.add_argument("--model", default="", help="one id from `seam models`, or one per hand-off: l25,kling_v3 (empty: the effect's own)")
    sm.add_argument("--seed", type=int, help="seed for every segment (default: random per segment)")
    sm.add_argument("--story", default="", help="the idea of the whole film, shared by every transition")
    sm.add_argument("-o", "--out", type=Path, default=Path("seam_sequence.mp4"))
    for name, target, what in (("extend", "id", "add one shot to the end of a finished sequence"),
                               ("continue", "job", "turn a finished two-shot take into a sequence and add a shot")):
        g = sqs.add_parser(name, help=what)
        g.add_argument(target, help="sequence id" if target == "id" else "job id of a finished take")
        g.add_argument("shot", type=Path, help="the next shot: an image or a 1-6 s clip")
        g.add_argument("--preset", required=True, help="the effect into the new shot")
        g.add_argument("--seconds", type=int, default=5)
        g.add_argument("--model", help="an id from `seam models` (default: the effect's own model)")
        g.add_argument("--seed", type=int)
        g.add_argument("--extra", default="", help="text appended to the preset prompt")
        g.add_argument("-o", "--out", type=Path, default=Path("seam_sequence.mp4"))
    se = sqs.add_parser("edit", help="remove / reorder shots and set the story; only new hand-offs render")
    se.add_argument("id")
    se.add_argument("--order", help="current shot numbers in the new order, e.g. 1,3,2,4 (leave one out to remove it)")
    se.add_argument("--transition", action="append", default=[], metavar="N=PRESET[:SECONDS[:MODEL]]",
                    help="effect for transition N of the NEW order; needed for every new hand-off (repeatable)")
    se.add_argument("--extra", action="append", default=[], metavar="N=TEXT", help="direction for transition N")
    se.add_argument("--story", help="the idea of the whole film ('' clears it)")
    se.add_argument("-o", "--out", type=Path, default=Path("seam_sequence.mp4"))
    st = sqs.add_parser("status", help="a sequence and its takes")
    st.add_argument("id")
    sr = sqs.add_parser("refine", help="a new take of one segment, then join again")
    sr.add_argument("id")
    sr.add_argument("segment", type=int, help="1-based")
    sr.add_argument("--preset")
    sr.add_argument("--seconds", type=int)
    sr.add_argument("--model", help="an id from `seam models` ('' returns to the effect's own model)")
    sr.add_argument("--seed", type=int)
    sr.add_argument("--extra", help="text appended to the preset prompt")
    sr.add_argument("-o", "--out", type=Path, default=Path("seam_sequence.mp4"))
    rm = sub.add_parser("remake", help="a reference video as a sequence draft: its cuts become the shots (talks to a running `seam serve`)")
    rm.add_argument("video", type=Path, help="mp4, mov or webm, up to 3 minutes; yours, or one you may reuse")
    rm.add_argument("--footage", action="store_true", help="use the video's own footage as the shots (default: one still per shot, to re-create)")
    rm.add_argument("--max-beats", type=int, default=8, help="most shots in the draft, 2-8")
    sw = sub.add_parser("swap", help="replace the person in one shot of a video, on your own ComfyUI (talks to a running `seam serve`)")
    sw.add_argument("remake", help="the id `seam remake VIDEO --footage` printed")
    sw.add_argument("identity", type=Path, help="a photo of the new person")
    sw.add_argument("--shot", type=int, required=True, help="which shot, from 1 (see `shots` in the remake)")
    sw.add_argument("--consent", action="store_true", help="you have the consent of the person in the photo (required)")
    sw.add_argument("--accept-licenses", action="store_true", help="you have read and accept the swap models' licenses (asked once)")
    sw.add_argument("--point", metavar="X,Y", help="the person to replace, in the video's pixels on the shot's first frame (default: the largest)")
    sw.add_argument("--one-person", action="store_true", help="only one person in this shot: find them again where tracking loses them")
    sw.add_argument("--prompt", default="", help="the new person's look, in words")
    sw.add_argument("--quality", choices=["480", "768"], default="768")
    sw.add_argument("--seed", type=int)
    sw.add_argument("-o", "--out", type=Path, default=Path("seam_swap.mp4"))
    sub.add_parser("models", help="the models a transition can pick, and which can render on the current backend")
    sub.add_parser("mcp", help="run the MCP server (stdio) — talks to a running `seam serve`")
    bk = sub.add_parser("backend", help="where takes render: this machine or Comfy Cloud")
    bk.add_argument("use", nargs="?", choices=["local", "cloud"], help="switch (omit to show the current one)")
    bk.add_argument("--set-key", action="store_true", help="save a Comfy Cloud API key (asked for, or read from stdin)")
    bk.add_argument("--clear-key", action="store_true", help="forget the saved Comfy Cloud API key")
    sub.add_parser("doctor", help="check ffmpeg, the Comfy API endpoint, models and the web build")
    args = ap.parse_args(argv)

    if args.cmd == "serve":
        from .server import run

        run()
        return 0
    if args.cmd == "backend":
        return _backend(args)
    if args.cmd == "doctor":
        from .doctor import run_doctor

        return run_doctor()
    if args.cmd == "mcp":
        from .mcp_server import main as mcp_main

        mcp_main()
        return 0

    if args.cmd == "sequence":
        return _sequence(args)
    if args.cmd == "remake":
        return _remake(args)
    if args.cmd == "swap":
        return _swap(args)

    from .config import get_settings
    from .presets import load_presets

    settings = get_settings()
    if args.cmd == "models":
        from . import backend as backends
        from . import models as model_status
        from .workflows import load_catalog

        backend = backends.current(settings)[0]
        print(f"on {'Comfy Cloud' if backend == backends.CLOUD else 'this machine'} (default: each effect's own model)")
        for m in model_status.listing(settings, load_catalog(settings.workflows_dir), backend):
            state = {True: "ready", False: f"unavailable: {m['reason']}", None: "not checked"}[m["available"]]
            paid = ", partner: uses credits" if m["kind"] == "partner" else ""
            print(f"  {m['id']:<12} {m['label']} ({state}{paid})")
        return 0
    if args.cmd == "presets":
        from .engine import Engine

        shown = Engine.exposed_statuses()
        for p in load_presets(settings.presets_file).values():
            if p.status not in shown:
                continue
            print(f"{p.id:14} {p.name:16} {p.category:12} {'/'.join(map(str, p.seconds))} s")
        return 0

    from .engine import Engine, TransitionRequest, store_upload
    from .jobs import JobStore

    settings.ensure_dirs()
    from . import backend as backends

    if backends.current(settings)[0] == backends.CLOUD:
        print("rendering on Comfy Cloud: the shots are uploaded and this uses your credits", flush=True)
    engine = Engine(settings, JobStore(settings.db_path))
    engine.start()
    job = engine.submit(TransitionRequest(image_a=str(store_upload(settings, args.image_a)),
                                          image_b=str(store_upload(settings, args.image_b)),
                                          preset=args.preset, seconds=args.seconds, seed=args.seed,
                                          prompt_extra=args.extra, model=args.model))
    print(f"job {job.id} queued (preset={args.preset})", flush=True)
    last = -1.0
    while True:
        j = engine.store.get(job.id)
        if j.progress != last:
            print(f"  {j.status} {j.progress:.0%}", flush=True)
            last = j.progress
        if j.status in ("succeeded", "failed", "cancelled", "interrupted"):
            break
        time.sleep(1)
    if j.status != "succeeded":
        print(f"failed: {j.error}", file=sys.stderr)
        return 1
    shutil.copy(settings.outputs_dir / j.output, args.out)
    print(json.dumps({"out": str(args.out), "wall_s": j.wall_s, **j.extra}, default=str, indent=1))
    return 0


def _backend(args: argparse.Namespace) -> int:
    import getpass

    from . import backend as backends
    from .config import get_settings

    settings = get_settings()
    try:
        if args.clear_key:
            backends.clear_key(settings)
        if args.set_key:  # never an argument: it would stay in the shell history
            key = getpass.getpass("Comfy Cloud API key: ") if sys.stdin.isatty() else sys.stdin.read()
            backends.verify_key(key)
            backends.save_key(settings, key)
        if args.use:
            locked = backends.locked_by_env(settings)
            if locked:
                raise ValueError(f"{locked} decides where Seam renders; change it instead")
            backends.choose(settings, args.use)
    except ValueError as e:
        print(f"seam: {e}", file=sys.stderr)
        return 1
    st = backends.state(settings)
    print(f"rendering on: {'Comfy Cloud (uses your credits)' if st['backend'] == backends.CLOUD else 'this machine'}"
          f" [{st['source']}]")
    print(f"Comfy Cloud key: {st['cloud']['key_source'] or f'not set (create one at {backends.KEYS_URL})'}")
    return 0


def _remake(args: argparse.Namespace) -> int:
    """Prints the draft as JSON: `draft` is the body of POST /api/sequences, `files` are its shots on disk."""
    import os

    import httpx

    base = os.environ.get("SEAM_URL", "http://127.0.0.1:7860").rstrip("/")
    kind = {".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm"}.get(args.video.suffix.lower())
    if not args.video.is_file() or not kind:
        raise SystemExit(f"not a video file (mp4, mov, webm): {args.video}")
    try:
        with args.video.open("rb") as fh:
            r = httpx.post(f"{base}/api/remakes", params={"footage": args.footage, "max_beats": args.max_beats},
                           files={"file": (args.video.name, fh, kind)}, timeout=900)
    except httpx.ConnectError:
        raise SystemExit(f"Seam server not reachable at {base}: start it with `seam serve`.") from None
    except httpx.HTTPError as e:
        raise SystemExit(f"Seam did not answer in time or the connection dropped: {e}") from None
    if r.status_code >= 400:
        try:
            why = r.json().get("detail", r.text)
        except ValueError:
            why = r.text[:300]
        raise SystemExit(f"{r.status_code}: {why}")
    print(json.dumps(r.json(), indent=2))
    return 0


def _swap(args: argparse.Namespace) -> int:
    import os

    import httpx

    from .backend import is_loopback

    if not args.consent:
        raise SystemExit("add --consent to confirm that you have the consent of the person in the photo")
    if not args.identity.is_file():
        raise SystemExit(f"file not found: {args.identity}")
    try:
        point = [float(v) for v in args.point.split(",")] if args.point else None
    except ValueError:
        point = []
    if point is not None and len(point) != 2:
        raise SystemExit("--point is X,Y, for example 360,540")
    base = os.environ.get("SEAM_URL", "http://127.0.0.1:7860").rstrip("/")
    http = httpx.Client(base_url=base, timeout=120, trust_env=not is_loopback(base))  # the photo skips any HTTP_PROXY

    def call(method: str, path: str, **kw):
        try:
            r = http.request(method, path, **kw)
        except httpx.ConnectError:
            raise SystemExit(f"Seam server not reachable at {base}: start it with `seam serve`.") from None
        if r.status_code >= 400:
            raise SystemExit(f"{r.status_code}: {r.json().get('detail', r.text) if r.content else ''}")
        return r.json()

    licenses = call("GET", "/api/swaps")["licenses"]
    if not licenses["accepted"]:
        for lic in licenses["items"]:
            print(f"{lic['name']}: {lic['url']}" + (f"\n  {lic['note']}" if lic["note"] else ""))
        if not args.accept_licenses:
            raise SystemExit("read them, then add --accept-licenses (asked once)")
        call("POST", "/api/swaps/licenses", json={"accept": True})
    if args.out.is_dir():
        raise SystemExit(f"-o is a folder; give a file name: {args.out}")
    try:
        args.out.parent.mkdir(parents=True, exist_ok=True)  # found now, not after minutes of rendering
    except OSError as e:
        raise SystemExit(f"can't write to {args.out.parent}: {e}") from None
    with args.identity.open("rb") as fh:
        photo = call("POST", "/api/uploads", files={"file": (args.identity.name, fh, "image/png")})
    try:
        item = call("POST", "/api/swaps", json={"remake_id": args.remake, "shot": args.shot, "identity": photo["id"],
                                                "consent": True, "point": point, "recover": args.one_person,
                                                "prompt": args.prompt, "tier": args.quality, "seed": args.seed})
    except SystemExit:  # refused: the photo does not stay behind
        http.delete(f"/api/uploads/{photo['id']}")
        raise
    print(f"swap {item['id']} queued (shot {args.shot}; minutes on the GPU)", flush=True)
    while item["status"] in ("queued", "running"):
        time.sleep(3)
        item = call("GET", f"/api/swaps/{item['id']}")
    if item["status"] != "succeeded":
        print(f"{item['status']}: {item.get('error')}", file=sys.stderr)
        return 1
    got = http.get(item["url"])
    if got.status_code != 200:  # never an error page saved as the clip
        raise SystemExit(f"the swap finished but its clip could not be fetched ({got.status_code}): {base}{item['url']}")
    args.out.write_bytes(got.content)
    print(json.dumps({"out": str(args.out), "id": item["id"], "seed": item["seed"], "notes": item["notes"]}, indent=1))
    return 0


def _sequence(args: argparse.Namespace) -> int:
    """`seam sequence ...` is a client of `seam serve`, so its takes share the server's queue and show up in the app."""
    import os

    import httpx

    base = os.environ.get("SEAM_URL", "http://127.0.0.1:7860").rstrip("/")
    http = httpx.Client(base_url=base, timeout=120)

    def call(method: str, path: str, **kw):
        try:
            r = http.request(method, path, **kw)
        except httpx.ConnectError:
            raise SystemExit(f"Seam server not reachable at {base}: start it with `seam serve`.") from None
        if r.status_code >= 400:
            raise SystemExit(f"{r.status_code}: {r.json().get('detail', r.text) if r.content else ''}")
        return r.json()

    def wait(seq: dict) -> int:
        last = ""
        while seq["status"] in ("running", "assembling"):
            line = " | ".join(f"{i + 1}:{t['status'] if t else '?'}" for i, t in enumerate(seq["takes"]))
            if f"{seq['status']} {line}" != last:
                last = f"{seq['status']} {line}"
                print(f"  {last}", flush=True)
            time.sleep(2)
            seq = call("GET", f"/api/sequences/{seq['id']}")
        if seq["status"] != "succeeded":
            print(f"{seq['status']}: {seq.get('error')}", file=sys.stderr)
            return 1
        args.out.write_bytes(http.get(seq["output_url"]).content)
        print(json.dumps({"out": str(args.out), "id": seq["id"], "segments": seq["segments"]}, indent=1))
        return 0

    if args.action == "status":
        print(json.dumps(call("GET", f"/api/sequences/{args.id}"), indent=1))
        return 0
    def upload(path: Path) -> dict:
        kind = {".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm"}.get(path.suffix.lower(), "image/png")
        with path.open("rb") as fh:
            up = call("POST", "/api/uploads?role=mid", files={"file": (path.name, fh, kind)})
        return {"clip": up["clip"], "first": up["first"], "last": up["last"]} if up.get("clip") else {"image": up["id"]}

    if args.action in ("extend", "continue"):
        if not args.shot.is_file():
            raise SystemExit(f"file not found: {args.shot}")
        body = {"shot": upload(args.shot), "segment": {"preset": args.preset, "seconds": args.seconds,
                                                       "seed": args.seed, "prompt_extra": args.extra,
                                                       "model": args.model}}
        path = f"/api/sequences/{args.id}/shots" if args.action == "extend" else f"/api/jobs/{args.job}/continue"
        seq = call("POST", path, json=body)
        print(f"sequence {seq['id']}: {len(seq['shots'])} shots, rendering the new transition", flush=True)
        return wait(seq)
    if args.action == "edit":
        seq = call("GET", f"/api/sequences/{args.id}")
        order = [int(x) for x in args.order.split(",")] if args.order else list(range(1, len(seq["shots"]) + 1))
        transitions: dict[str, dict] = {}
        for t in args.transition:
            n, _, spec = t.partition("=")
            preset, _, rest = spec.partition(":")
            secs, _, model = rest.partition(":")
            transitions[n] = {"preset": preset, **({"seconds": int(secs)} if secs else {}), **({"model": model} if model else {})}
        for x in args.extra:
            n, _, text = x.partition("=")
            if n not in transitions:
                raise SystemExit(f"--extra {n}=… needs --transition {n}=PRESET")
            transitions[n]["prompt_extra"] = text
        seq = call("POST", f"/api/sequences/{args.id}/edit", json={
            "order": order, "transitions": transitions, "story": args.story,
            "expected_updated_at": seq["updated_at"]})
        if seq["status"] == "succeeded":
            print(json.dumps({"id": seq["id"], "story": seq["story"], "segments": seq["segments"]}, indent=1))
            return 0
        return wait(seq)
    if args.action == "refine":
        body = {"preset": args.preset, "seconds": args.seconds, "seed": args.seed, "prompt_extra": args.extra,
                "model": args.model}
        return wait(call("POST", f"/api/sequences/{args.id}/segments/{args.segment}/refine", json=body))
    n = len(args.shots) - 1
    presets, lengths = args.preset.split(","), [int(x) for x in args.seconds.split(",")]
    picks = args.model.split(",")
    if len(presets) not in (1, n) or len(lengths) not in (1, n) or len(picks) not in (1, n):
        raise SystemExit(f"{len(args.shots)} shots: give one --preset/--seconds/--model or {n} comma-separated values")
    missing = [str(p) for p in args.shots if not p.is_file()]
    if missing:
        raise SystemExit(f"file not found: {', '.join(missing)}")
    shots = [upload(path) for path in args.shots]
    segments = [{"preset": presets[i % len(presets)], "seconds": lengths[i % len(lengths)], "seed": args.seed,
                 "model": picks[i % len(picks)]}
                for i in range(n)]
    seq = call("POST", "/api/sequences", json={"shots": shots, "segments": segments, "story": args.story})
    print(f"sequence {seq['id']} queued ({n} segments)", flush=True)
    return wait(seq)


if __name__ == "__main__":
    raise SystemExit(main())
