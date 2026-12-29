from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from seam.config import Settings
from seam.doctor import model_files, required_workflows
from seam.presets import load_presets
from seam.workflows import load_spec

S = Settings(data_dir=Path("."))


@pytest.fixture(autouse=True)
def renders_locally(monkeypatch):
    monkeypatch.setenv("SEAM_BACKEND", "local")  # not whatever this machine's Seam is set to


def test_every_loader_instance_is_checked() -> None:
    files = {f for _, _, f in model_files(load_spec(S.workflows_dir, "l25").graph())}
    # two VAELoaders and two CLIPLoaders in one graph: a class → file map used to miss the second of each
    assert {"ltx-2.5-video-vae-bf16.safetensors", "ltx-2.5-audio-vae-bf16.safetensors",
            "gemma4-12b-with-proj-ltx-2.5-comfy-int8-convrot.safetensors",
            "gemma4_e2b_it_int8_convrot.safetensors"} <= files
    assert not any(f.endswith(".png") for f in files)  # image placeholders are not models


def test_required_workflows_follow_the_launch_presets() -> None:
    presets = load_presets(S.presets_file)
    assert required_workflows(presets, "l25", ("launch",)) == {"l25", "describe"}  # fire (l23) is deferred
    presets["fire"] = replace(presets["fire"], status="launch")
    assert required_workflows(presets, "l25", ("launch",)) == {"l23", "l25", "describe"}


def _fake_comfy(installed: set[str]):
    """object_info that lists `installed` for every loader input, in ComfyUI's legacy combo form."""
    fields = ("unet_name", "vae_name", "clip_name", "ckpt_name", "lora_name")

    def get(url: str) -> dict:
        if "/object_info/" not in url:
            return {}  # health endpoints
        node = url.rsplit("/", 1)[1]
        return {node: {"input": {"required": {f: [sorted(installed)] for f in fields}}}}
    return get


def _run(monkeypatch, tmp_path: Path, installed: set[str], get=None) -> int:
    from seam import doctor, media

    (tmp_path / "static" / "web").mkdir(parents=True)
    (tmp_path / "static" / "web" / "index.html").write_text("ok")
    monkeypatch.setattr(doctor, "PACKAGE_DIR", tmp_path)
    monkeypatch.setattr(doctor, "_get", get or _fake_comfy(installed))
    monkeypatch.setattr(media, "_ensure_ffmpeg", lambda: None)
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "ffprobe")
    monkeypatch.delenv("SEAM_SHOW_CANDIDATES", raising=False)
    return doctor.run_doctor()


def _files(*models: str) -> set[str]:
    return {f for m in models for _, _, f in model_files(load_spec(S.workflows_dir, m).graph())}


def test_doctor_is_ready_without_the_optional_ltx23(monkeypatch, tmp_path: Path, capsys) -> None:
    assert _run(monkeypatch, tmp_path, _files("l25", "describe")) == 0
    assert "l23: optional" in capsys.readouterr().out


def test_doctor_fails_when_a_second_loader_file_is_missing(monkeypatch, tmp_path: Path, capsys) -> None:
    installed = _files("l25", "describe") - {"ltx-2.5-audio-vae-bf16.safetensors"}
    assert _run(monkeypatch, tmp_path, installed) == 1
    assert "FAIL l25: ltx-2.5-audio-vae-bf16.safetensors" in capsys.readouterr().out


def test_choices_reads_both_combo_forms() -> None:
    from seam.doctor import _choices

    legacy = {"VAELoader": {"input": {"required": {"vae_name": [["a.safetensors"], {}]}}}}
    v3 = {"VAELoader": {"input": {"required": {"vae_name": ["COMBO", {"options": ["a.safetensors"]}]}}}}
    assert _choices(legacy, "VAELoader", "vae_name") == _choices(v3, "VAELoader", "vae_name") == ["a.safetensors"]


def test_doctor_names_a_missing_core_node_instead_of_a_download(monkeypatch, tmp_path: Path, capsys) -> None:
    fake = _fake_comfy(_files("l25", "describe"))
    old_comfy = lambda url: {} if url.endswith("/TextGenerate") else fake(url)  # noqa: E731
    assert _run(monkeypatch, tmp_path, set(), get=old_comfy) == 1
    out = capsys.readouterr().out
    assert "FAIL ComfyUI has the core node TextGenerate" in out and "update ComfyUI" in out


def test_doctor_reports_an_unreachable_comfyui_once(monkeypatch, tmp_path: Path, capsys) -> None:
    assert _run(monkeypatch, tmp_path, set(), get=lambda url: None) == 1
    out = capsys.readouterr().out
    assert out.count("FAIL ComfyUI reachable") == 1 and "download_models" not in out


def test_doctor_reports_the_person_swap_and_never_fails_on_it(monkeypatch, tmp_path: Path, capsys) -> None:
    monkeypatch.delenv("SEAM_COMFYUI_URL", raising=False)
    fake = _fake_comfy(_files("l25", "describe"))
    no_pack = lambda url: {} if "/H3CharacterSwap" in url else fake(url)  # noqa: E731
    assert _run(monkeypatch, tmp_path, set(), get=no_pack) == 0  # no swap nodes, no swap files
    out = capsys.readouterr().out
    assert "COMFY_BASE_URL=" in out and "SEAM_COMFYUI_URL=http://127.0.0.1:8188" in out
    assert "h3_character_swap nodes" in out and "seam_swap_*, in its input and output folders" in out
    assert "swap model files not installed" in out and "h3_character_swap_v1.5.safetensors" in out
    assert "download_models.py --models-dir <ComfyUI>/models --only swap" in out


def test_doctor_reads_a_swap_node_whose_name_has_a_space(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Found in review: `Video Slice` made a URL Python refuses, that was read as no answer, and the swap was never
    checked. Read over HTTP here: a replaced `_get` cannot see it."""
    import http.server
    import json
    import threading
    import urllib.parse

    from seam import doctor

    asked: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            cls = urllib.parse.unquote(self.path.rsplit("/", 1)[-1])
            asked.append(cls)
            body = json.dumps({cls: {"input": {"required": {}}, "output": [], "output_name": []}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("SEAM_COMFYUI_URL", f"http://127.0.0.1:{server.server_port}")
        doctor._check_swap(doctor.get_settings())
    finally:
        server.shutdown()
        server.server_close()
    out = capsys.readouterr().out
    assert "Video Slice" in asked and "no answer" not in out and "info swap nodes:" in out, out
