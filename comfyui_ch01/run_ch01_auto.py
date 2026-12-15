#!/usr/bin/env python3
"""
《勘山记》第一章《秋雨封井》· ComfyUI 全自动 2K 60fps 含多角色配音 竖屏漫剧生产脚本

全自动五阶段闭环（可断点续跑，可单镜重抽）：
  Stage 1 [chars]     : 生成 4 位主角定妆参考图并自动上传至 ComfyUI/input/（锁死脸型与服饰）
  Stage 2 [audio]     : 自动生成 20 镜五角色中文配音（旁白/沈砚/顾小舟/周伯温/陈鹤年，支持 edge-tts 或自定义音频）
  Stage 3 [keyframes] : 按 20 个镜头动态调用 0/1/2 角色 FLUX.1 Kontext 锁脸模板生成 9:16 关键帧
  Stage 4 [videos]    : 批量调用 Wan 2.2 14B 双专家 MoE I2V + 2K (1440x2560) 超分（自动检测 RIFE 60fps）
  Stage 5 [assemble]  : 自动 2K 60fps 标准化 + 音画时长精准对齐（不截断台词）+ 秋雨环境音/BGM混音 + SRT字幕 + 拼接完整成片

最常用一键命令：
  pip install edge-tts
  python3 run_ch01_auto.py --server http://127.0.0.1:8188 --mode auto --auto-rain-sfx --burn-subtitles
"""

import argparse
import asyncio
import copy
import json
import math
import mimetypes
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
STORYBOARD_PATH = BASE_DIR / "storyboard_ch01.json"
API_DIR = BASE_DIR / "workflows_api"


# ---------------------------------------------------------------------------
# HTTP / Multipart helpers (pure stdlib; supports Local ComfyUI & Comfy Cloud)
# ---------------------------------------------------------------------------
def is_cloud_server(server: str) -> bool:
    return "cloud.comfy.org" in server.lower()


def _auth_headers(server: str) -> dict[str, str]:
    headers: dict[str, str] = {"Accept": "application/json"}
    if is_cloud_server(server):
        api_key = os.environ.get("COMFY_CLOUD_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError("使用 Comfy Cloud 时未检测到环境变量 COMFY_CLOUD_API_KEY")
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_json(url: str, payload: dict | None = None, timeout: int = 60, server: str = "") -> dict:
    data = None
    headers = _auth_headers(server or url)
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def upload_file_to_comfy(server: str, file_path: Path, remote_name: str | None = None) -> str:
    """Uploads an image or audio file to ComfyUI /upload/image (shared input dir)."""
    filename = remote_name or file_path.name
    boundary = f"----AntigravityComfy{uuid.uuid4().hex}"
    mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    file_bytes = file_path.read_bytes()

    body = bytearray()
    body.extend(f"--{boundary}\r\n".encode())
    body.extend(b'Content-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n')
    body.extend(f"--{boundary}\r\n".encode())
    body.extend(b'Content-Disposition: form-data; name="type"\r\n\r\ninput\r\n')
    body.extend(f"--{boundary}\r\n".encode())
    body.extend(
        f'Content-Disposition: form-data; name="image"; filename="{filename}"\r\n'
        f"Content-Type: {mime_type}\r\n\r\n".encode()
    )
    body.extend(file_bytes)
    body.extend(f"\r\n--{boundary}--\r\n".encode())

    headers = _auth_headers(server)
    headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    req = urllib.request.Request(
        f"{server}/upload/image",
        data=bytes(body),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    return res.get("name", filename)


def download_comfy_output(server: str, file_info: dict, dest_path: Path) -> Path:
    params = urllib.parse.urlencode({
        "filename": file_info["filename"],
        "subfolder": file_info.get("subfolder", ""),
        "type": file_info.get("type", "output"),
    })
    url = f"{server}/view?{params}"
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    if is_cloud_server(server):
        opener = urllib.request.build_opener(_NoRedirect)
        req = urllib.request.Request(url, headers=_auth_headers(server))
        try:
            with opener.open(req, timeout=120) as resp:
                dest_path.write_bytes(resp.read())
                return dest_path
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                signed_url = e.headers.get("Location")
                if not signed_url:
                    raise RuntimeError(f"Comfy Cloud /view 返回 {e.code} 但缺少 Location 跳转地址") from e
                # Fetch signed storage URL WITHOUT Authorization header
                with urllib.request.urlopen(signed_url, timeout=300) as sresp:
                    dest_path.write_bytes(sresp.read())
                return dest_path
            raise

    with urllib.request.urlopen(url, timeout=300) as resp:
        dest_path.write_bytes(resp.read())
    return dest_path


def queue_and_wait(server: str, prompt: dict, client_id: str, label: str, poll_sec: float = 3.0) -> dict:
    """Queues a prompt via /prompt and polls until completion (Local or Comfy Cloud)."""
    try:
        res = http_json(f"{server}/prompt", {"prompt": prompt, "client_id": client_id}, server=server)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"[{label}] ComfyUI 拒绝提交 (HTTP {exc.code}): {err_body}") from exc

    prompt_id = res["prompt_id"]
    print(f"  -> 已提交队列 [{label}] prompt_id={prompt_id}", flush=True)
    start = time.time()

    if is_cloud_server(server):
        last_status = ""
        while True:
            time.sleep(poll_sec)
            try:
                st = http_json(f"{server}/job/{prompt_id}/status", timeout=30, server=server)
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 502, 503, 504):
                    time.sleep(poll_sec)
                    continue
                raise
            cur = str(st.get("status", "")).lower()
            if cur != last_status:
                print(f"     [{label}] 云端状态: {cur} ({time.time() - start:.0f}s)", flush=True)
                last_status = cur
            if cur in ("success", "completed"):
                hist = http_json(f"{server}/history_v2/{prompt_id}", timeout=60, server=server)
                entry = hist.get(prompt_id, hist) if isinstance(hist, dict) else {}
                elapsed = time.time() - start
                print(f"  <- 完成 [{label}] 耗时 {elapsed:.1f}s", flush=True)
                return entry
            if cur in ("error", "failed", "non_retryable_error", "lost", "cancelled"):
                detail = st
                try:
                    hist = http_json(f"{server}/history_v2/{prompt_id}", timeout=30, server=server)
                    detail = {"status": st, "history": hist}
                except Exception:
                    pass
                raise RuntimeError(f"[{label}] Comfy Cloud 执行失败 ({cur}): {json.dumps(detail, ensure_ascii=False)[:1000]}")
    else:
        while True:
            time.sleep(poll_sec)
            hist = http_json(f"{server}/history/{prompt_id}", timeout=30, server=server)
            if prompt_id in hist:
                entry = hist[prompt_id]
                status = entry.get("status", {})
                if status.get("status_str") == "error":
                    msgs = status.get("messages", [])
                    raise RuntimeError(f"[{label}] 执行失败: {json.dumps(msgs, ensure_ascii=False)}")
                elapsed = time.time() - start
                print(f"  <- 完成 [{label}] 耗时 {elapsed:.1f}s", flush=True)
                return entry


def extract_first_file(history_entry: dict, prefer_ext: tuple[str, ...]) -> dict:
    """Finds the generated image or video entry inside ComfyUI history outputs."""
    outputs = history_entry.get("outputs", {})
    candidates = []
    for _node_id, node_out in outputs.items():
        if not isinstance(node_out, dict):
            continue
        for key in ("videos", "gifs", "images", "video", "files"):
            items = node_out.get(key)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and "filename" in item:
                        candidates.append(item)
            elif isinstance(items, dict) and "filename" in items:
                candidates.append(items)
    for ext in prefer_ext:
        for item in candidates:
            if item["filename"].lower().endswith(ext):
                return item
    if candidates:
        return candidates[0]
    raise RuntimeError(
        f"未在 ComfyUI 返回结果中找到输出文件，原始 outputs={json.dumps(outputs, ensure_ascii=False)}"
    )


# ---------------------------------------------------------------------------
# ComfyUI server inspection & schema adaptation
# ---------------------------------------------------------------------------
def inspect_comfy_server(server: str) -> dict:
    nodes_to_check = [
        "UNETLoader",
        "DualCLIPLoader",
        "CLIPLoader",
        "VAELoader",
        "UpscaleModelLoader",
        "ReferenceLatent",
        "FluxKontextImageScale",
        "WanImageToVideo",
        "WanSoundImageToVideo",
        "AudioEncoderLoader",
        "AudioEncoderEncode",
        "CreateVideo",
        "SaveVideo",
        "LoadAudio",
        "RIFE VFI",
    ]
    if is_cloud_server(server):
        all_info = http_json(f"{server}/object_info", timeout=60, server=server)
        return {n: all_info[n] for n in nodes_to_check if n in all_info}

    info = {}
    for node_name in nodes_to_check:
        try:
            encoded = urllib.parse.quote(node_name)
            res = http_json(f"{server}/object_info/{encoded}", timeout=15, server=server)
            if node_name in res:
                info[node_name] = res[node_name]
        except Exception:
            pass
    return info


def get_combo_choices(node_info: dict, input_name: str) -> list[str]:
    if not node_info:
        return []
    for section in ("required", "optional"):
        spec = node_info.get("input", {}).get(section, {}).get(input_name)
        if isinstance(spec, list) and spec:
            if isinstance(spec[0], list):
                return [str(x) for x in spec[0]]
            if spec[0] == "COMBO" and len(spec) > 1 and isinstance(spec[1], dict):
                opts = spec[1].get("options", [])
                if isinstance(opts, list):
                    return [str(x) for x in opts]
    return []


def adapt_model_overrides(prompt: dict, args: argparse.Namespace, stage: str) -> dict:
    p = copy.deepcopy(prompt)
    if stage in ("chars", "keyframes"):
        p["1"]["inputs"]["unet_name"] = args.flux_unet
        p["2"]["inputs"]["clip_name1"] = args.clip_l
        p["2"]["inputs"]["clip_name2"] = args.t5xxl
        p["3"]["inputs"]["vae_name"] = args.flux_vae
    elif stage == "videos":
        p["1"]["inputs"]["unet_name"] = args.wan_high
        p["2"]["inputs"]["unet_name"] = args.wan_low
        p["5"]["inputs"]["clip_name"] = args.wan_clip
        p["6"]["inputs"]["vae_name"] = args.wan_vae
        p["14"]["inputs"]["model_name"] = args.upscaler
        if "20" in p and p["20"]["class_type"] == "RIFE VFI":
            p["20"]["inputs"]["ckpt_name"] = args.rife_ckpt
            p["20"]["inputs"].setdefault("dtype", "float32")
            p["20"]["inputs"].setdefault("torch_compile", False)
            p["20"]["inputs"].setdefault("batch_size", 1)
    elif stage == "videos_s2v":
        p["1"]["inputs"]["unet_name"] = args.wan_s2v
        p["3"]["inputs"]["clip_name"] = args.wan_clip
        p["4"]["inputs"]["vae_name"] = args.wan_vae
        p["5"]["inputs"]["audio_encoder_name"] = args.audio_encoder
        p["14"]["inputs"]["model_name"] = args.upscaler
        if "20" in p and p["20"]["class_type"] == "RIFE VFI":
            p["20"]["inputs"]["ckpt_name"] = args.rife_ckpt
            p["20"]["inputs"].setdefault("dtype", "float32")
            p["20"]["inputs"].setdefault("torch_compile", False)
            p["20"]["inputs"].setdefault("batch_size", 1)
    return p


def adapt_savevideo_schema(prompt: dict, server_info: dict) -> dict:
    save_info = server_info.get("SaveVideo")
    if not save_info or "18" not in prompt:
        return prompt
    req = save_info.get("input", {}).get("required", {})
    opt = save_info.get("input", {}).get("optional", {})
    all_keys = set(req.keys()) | set(opt.keys())
    inputs = prompt["18"]["inputs"]
    for k in list(inputs.keys()):
        if k not in all_keys and k not in ("video", "filename_prefix"):
            inputs.pop(k, None)
    return prompt


# ---------------------------------------------------------------------------
# Stage 2: Multi-character Chinese voiceover + millisecond boundary capture
# ---------------------------------------------------------------------------
def export_voiceover_script(shots: list[dict], voice_cast: dict, dest_txt: Path) -> None:
    lines = ["《勘山记》第一章《秋雨封井》· 分镜配音、口型与简体字幕表（20 镜 · 5 角色声线）", "=" * 76, ""]
    mode_labels = {
        "on_screen_lipsync": "开口唇语同步 (Wan 2.2 S2V 音频驱动)",
        "inner_monologue": "内心独白 OS (闭口神态演戏)",
        "narration": "旁白氛围 (闭口微表情/生态)",
    }
    for s in shots:
        vo_list = s.get("voiceover", [])
        sm = mode_labels.get(s.get("speech_mode", "narration"), "旁白")
        lines.append(f"[{s['shot_id']}] {s['act']} · {s['title_zh']}  |  口型模式：{sm}")
        lines.append(f"  神态演技：{s.get('expression_acting_zh', '')}")
        lines.append(f"  服装状态：{s.get('wardrobe_state_zh', '')}  |  音效：{s.get('sfx_cue', '')}")
        for seg in vo_list:
            sp = seg["speaker"]
            sp_info = voice_cast.get(sp, {})
            sp_name = sp_info.get("name_zh", sp)
            lines.append(f"  说话人：{sp_name}（情绪：{seg.get('emotion', '平稳')} | 推荐声线：{sp_info.get('edge_voice', '')}）")
            lines.append(f"  完整台词：{seg['text']}")
        sub_lines = s.get("subtitle_lines", [])
        if sub_lines:
            lines.append("  逐句简体字幕：")
            for idx, sl in enumerate(sub_lines, 1):
                lines.append(f"    ({idx}) {sl['text']}  [{sl.get('emotion', '')}]")
        lines.append("")
    dest_txt.parent.mkdir(parents=True, exist_ok=True)
    dest_txt.write_text("\n".join(lines), encoding="utf-8")


def find_existing_audio(audio_dir: Path, shot_id: str) -> Path | None:
    for ext in (".mp3", ".wav", ".flac", ".m4a", ".ogg"):
        cand = audio_dir / f"{shot_id}{ext}"
        if cand.exists():
            return cand
    return None


async def _synth_edge_tts_single(text: str, vc: dict, dest_mp3: Path) -> list[dict]:
    import edge_tts  # type: ignore

    last_exc: Exception | None = None
    for attempt in range(1, 5):
        tmp_mp3 = dest_mp3.with_suffix(".tmp.mp3")
        boundaries: list[dict] = []
        try:
            comm = edge_tts.Communicate(
                text=text,
                voice=vc["edge_voice"],
                rate=vc.get("rate", "+0%"),
                pitch=vc.get("pitch", "+0Hz"),
            )
            with tmp_mp3.open("wb") as f:
                async for chunk in comm.stream():
                    ctype = chunk.get("type")
                    if ctype == "audio":
                        f.write(chunk["data"])
                    elif ctype in ("WordBoundary", "SentenceBoundary"):
                        boundaries.append({
                            "type": ctype,
                            "start": float(chunk.get("offset", 0)) / 10_000_000.0,
                            "dur": float(chunk.get("duration", 0)) / 10_000_000.0,
                            "text": str(chunk.get("text", "")),
                        })
            if tmp_mp3.exists() and tmp_mp3.stat().st_size > 500:
                tmp_mp3.replace(dest_mp3)
                await asyncio.sleep(0.5)
                return boundaries
            raise RuntimeError("生成的音频为空")
        except Exception as exc:
            last_exc = exc
            tmp_mp3.unlink(missing_ok=True)
            wait_s = 1.5 * attempt
            print(f"    [重试 {attempt}/4] TTS 临时波动，{wait_s:.1f}s 后重试...")
            await asyncio.sleep(wait_s)
    raise RuntimeError(f"edge-tts 合成失败: {last_exc}")


async def _synth_edge_tts_shot(vo_segments: list[dict], voice_cast: dict, dest_mp3: Path) -> None:
    dest_mp3.parent.mkdir(parents=True, exist_ok=True)
    timing_path = dest_mp3.with_name(f"{dest_mp3.stem}_timings.json")
    if len(vo_segments) == 1:
        seg = vo_segments[0]
        vc = voice_cast.get(seg["speaker"], voice_cast["narrator"])
        boundaries = await _synth_edge_tts_single(seg["text"], vc, dest_mp3)
        timing_path.write_text(json.dumps(boundaries, ensure_ascii=False, indent=2), encoding="utf-8")
        return

    # Multiple speakers inside one shot: synthesize parts & concatenate via ffmpeg
    part_paths = []
    all_boundaries: list[dict] = []
    offset_sec = 0.0
    for idx, seg in enumerate(vo_segments):
        vc = voice_cast.get(seg["speaker"], voice_cast["narrator"])
        part = dest_mp3.with_name(f"{dest_mp3.stem}_part{idx}.mp3")
        part_bounds = await _synth_edge_tts_single(seg["text"], vc, part)
        for b in part_bounds:
            b["start"] += offset_sec
            all_boundaries.append(b)
        if shutil.which("ffprobe") and part.exists():
            offset_sec += probe_audio_duration(part)
        elif part_bounds:
            offset_sec = max(offset_sec, part_bounds[-1]["start"] + part_bounds[-1]["dur"])
        part_paths.append(part)

    timing_path.write_text(json.dumps(all_boundaries, ensure_ascii=False, indent=2), encoding="utf-8")
    if shutil.which("ffmpeg"):
        cmd = ["ffmpeg", "-y"]
        for p in part_paths:
            cmd.extend(["-i", str(p)])
        inputs_tag = "".join(f"[{i}:a]" for i in range(len(part_paths)))
        cmd.extend(["-filter_complex", f"{inputs_tag}concat=n={len(part_paths)}:v=0:a=1[aout]", "-map", "[aout]", str(dest_mp3)])
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for p in part_paths:
            p.unlink(missing_ok=True)
    else:
        part_paths[0].replace(dest_mp3)


def generate_voiceovers(shots: list[dict], voice_cast: dict, audio_dir: Path, args: argparse.Namespace) -> None:
    export_voiceover_script(shots, voice_cast, audio_dir.parent / "配音台词表.txt")
    print(f"[台词表] 已导出: {audio_dir.parent / '配音台词表.txt'}")

    if args.tts == "none":
        print("[配音] 已设置 --tts none，跳过配音生成。")
        return

    if args.tts == "custom":
        found = sum(1 for s in shots if find_existing_audio(audio_dir, s["shot_id"]) is not None)
        print(f"[配音] 自定义音频模式：在 {audio_dir} 中找到 {found}/{len(shots)} 镜配音文件（命名格式 S01.wav / S01.mp3）。")
        return

    # Default: edge-tts neural Chinese multi-character TTS
    try:
        import edge_tts  # noqa: F401
    except ImportError:
        print(
            "[提示] 未安装 edge-tts，无法自动合成中文配音。\n"
            "  请先执行一次：pip install edge-tts\n"
            "  或者把你用剪映/IndexTTS/CosyVoice 导出的 S01.mp3~S20.mp3 放入 output/audio/ 后加 --tts custom 运行。",
            file=sys.stderr,
        )
        raise SystemExit(1)

    print(f"\n=== Stage 2: 正在用 edge-tts 合成 {len(shots)} 镜五角色中文配音 ===")
    for s in shots:
        sid = s["shot_id"]
        dest_mp3 = audio_dir / f"{sid}.mp3"
        if dest_mp3.exists() and not args.force:
            print(f"  [复用已有配音] {sid}.mp3")
            continue
        vo_segs = s.get("voiceover", [])
        if not vo_segs:
            continue
        sp = vo_segs[0]["speaker"]
        sp_name = voice_cast.get(sp, {}).get("name_zh", sp)
        print(f"  -> 合成 [{sid}] {sp_name}: {vo_segs[0]['text'][:24]}...")
        asyncio.run(_synth_edge_tts_shot(vo_segs, voice_cast, dest_mp3))


# ---------------------------------------------------------------------------
# ComfyUI API Payload builders
# ---------------------------------------------------------------------------
def build_char_payload(char_cfg: dict, args: argparse.Namespace) -> dict:
    tpl = json.loads((API_DIR / "01_character_sheet_flux_api.json").read_text(encoding="utf-8"))
    p = adapt_model_overrides(tpl, args, "chars")
    p["4"]["inputs"]["text"] = char_cfg["character_sheet_prompt"]
    p["8"]["inputs"]["seed"] = int(char_cfg["seed"]) + args.seed_offset
    p["10"]["inputs"]["filename_prefix"] = f"kanshanji_ch01/chars/char_{char_cfg['id']}"
    return p


def build_wardrobe_payload(variant_cfg: dict, remote_assets: dict[str, str], args: argparse.Namespace) -> dict:
    tpl = json.loads((API_DIR / "01b_wardrobe_variant_turnaround_api.json").read_text(encoding="utf-8"))
    p = adapt_model_overrides(tpl, args, "chars")
    src_refs = variant_cfg["source_refs"]
    p["4"]["inputs"]["image"] = remote_assets.get(src_refs[0], src_refs[0])
    p["7"]["inputs"]["image"] = remote_assets.get(src_refs[1], src_refs[1])
    p["10"]["inputs"]["text"] = variant_cfg["prompt_en"]
    p["16"]["inputs"]["seed"] = int(variant_cfg["seed"]) + args.seed_offset
    p["18"]["inputs"]["filename_prefix"] = f"kanshanji_ch01/chars/{Path(variant_cfg['ref_filename']).stem}"
    return p


def build_prop_sheet_payload(prop_cfg: dict, args: argparse.Namespace) -> dict:
    tpl = json.loads((API_DIR / "01c_prop_sheet_flux_api.json").read_text(encoding="utf-8"))
    p = adapt_model_overrides(tpl, args, "chars")
    p["4"]["inputs"]["text"] = prop_cfg["prompt_en"]
    p["8"]["inputs"]["seed"] = int(prop_cfg["seed"]) + args.seed_offset
    p["10"]["inputs"]["filename_prefix"] = f"kanshanji_ch01/props/{Path(prop_cfg['ref_filename']).stem}"
    return p


def build_keyframe_payload(
    shot: dict,
    storyboard: dict,
    remote_assets: dict[str, str],
    args: argparse.Namespace,
) -> dict:
    style = storyboard["project"]["global_style_prefix"]
    preset_key = "low_vram_16gb" if args.low_vram else "standard_24gb"
    preset = storyboard["project"]["generation_presets"][preset_key]

    # Resolve up to 3 reference PNGs from shot["ref_chain"] (face / scene-wardrobe turnaround / scene props)
    raw_refs = shot.get("ref_chain", [])
    resolved_refs = [remote_assets.get(r, r) for r in raw_refs[:3]]
    n = len(resolved_refs)

    tpl_map = {
        0: "02_keyframe_scenery_api.json",
        1: "02_keyframe_kontext_1char_api.json",
        2: "02_keyframe_kontext_2char_api.json",
        3: "02_keyframe_kontext_3ref_api.json",
    }
    tpl = json.loads((API_DIR / tpl_map[n]).read_text(encoding="utf-8"))
    p = adapt_model_overrides(tpl, args, "keyframes")

    if n >= 1:
        p["4"]["inputs"]["image"] = resolved_refs[0]
    if n >= 2:
        p["7"]["inputs"]["image"] = resolved_refs[1]
    if n >= 3:
        p["21"]["inputs"]["image"] = resolved_refs[2]

    # Add explicit multi-reference grounding guidance matching the active references
    ref_guidance = ""
    if n == 3:
        if raw_refs[0].startswith("turnaround_") and raw_refs[1].startswith("turnaround_"):
            ref_guidance = (
                "Strictly maintain Character A's exact face, hairstyle, and scene-specific full-body outfit from Ref 1, "
                "Character B's exact face, hairstyle, and scene-specific full-body outfit from Ref 2, "
                "and exact matching tool/prop shapes and materials from Ref 3. "
            )
        else:
            ref_guidance = (
                "Strictly maintain exact facial identity from Ref 1, exact scene-specific clothing, shoes, and full-body "
                "proportions from Ref 2, and exact matching tool/prop shapes and materials from Ref 3. "
            )
    elif n == 2:
        ref_guidance = (
            "Strictly maintain exact facial identity, hairstyle, and scene-specific full-body clothing from the reference sheets. "
        )
    elif n == 1:
        ref_guidance = "Maintain exact visual continuity and materials from the reference sheet. "

    p["10"]["inputs"]["text"] = f"{style}. {ref_guidance}{shot['keyframe_prompt_en']}"
    p["15"]["inputs"]["width"] = preset["keyframe_width"]
    p["15"]["inputs"]["height"] = preset["keyframe_height"]
    p["16"]["inputs"]["seed"] = int(shot["seed"]) + args.seed_offset
    p["18"]["inputs"]["width"] = preset["i2v_width"]
    p["18"]["inputs"]["height"] = preset["i2v_height"]
    p["19"]["inputs"]["filename_prefix"] = f"kanshanji_ch01/keyframes/{shot['shot_id']}"
    return p


def snap_frames_4n1(duration_sec: float, fps: float = 16.0, min_frames: int = 77, max_frames: int = 161) -> int:
    raw = int(math.ceil(max(duration_sec, 0.5) * fps))
    snapped = ((max(raw, min_frames) - 1 + 3) // 4) * 4 + 1
    return min(max_frames, max(min_frames, snapped))


def build_video_payload(
    shot: dict,
    storyboard: dict,
    keyframe_remote_name: str,
    use_rife: bool,
    server_info: dict,
    args: argparse.Namespace,
) -> dict:
    tpl_name = "03b_wan22_i2v_2k_60fps_rife_api.json" if use_rife else "03a_wan22_i2v_2k_native_api.json"
    tpl = json.loads((API_DIR / tpl_name).read_text(encoding="utf-8"))
    p = adapt_model_overrides(tpl, args, "videos")

    style = storyboard["project"]["global_style_prefix"]
    preset_key = "low_vram_16gb" if args.low_vram else "standard_24gb"
    preset = storyboard["project"]["generation_presets"][preset_key]

    acting = shot.get("expression_acting_en", "").strip()
    pos_text = f"{acting}. {shot['motion_prompt_en']}, {style}" if acting else f"{shot['motion_prompt_en']}, {style}"

    p["7"]["inputs"]["image"] = keyframe_remote_name
    p["8"]["inputs"]["text"] = pos_text
    if shot.get("speech_mode") in ("narration", "inner_monologue"):
        p["9"]["inputs"]["text"] = p["9"]["inputs"]["text"] + ", talking, speaking, open mouth speaking, moving lips, lip movement"
    p["10"]["inputs"]["width"] = preset["i2v_width"]
    p["10"]["inputs"]["height"] = preset["i2v_height"]
    p["10"]["inputs"]["length"] = args.frames
    p["11"]["inputs"]["noise_seed"] = int(shot["seed"]) + args.seed_offset
    p["16"]["inputs"]["width"] = preset["upscale_width"]
    p["16"]["inputs"]["height"] = preset["upscale_height"]

    sub = "clips_2k_60fps" if use_rife else "clips_2k_16fps"
    p["18"]["inputs"]["filename_prefix"] = f"kanshanji_ch01/{sub}/{shot['shot_id']}"
    p = adapt_savevideo_schema(p, server_info)
    return p


def build_s2v_video_payload(
    shot: dict,
    storyboard: dict,
    keyframe_remote_name: str,
    audio_remote_name: str,
    audio_dur_sec: float,
    use_rife: bool,
    server_info: dict,
    args: argparse.Namespace,
) -> dict:
    """Audio-driven Wan 2.2 S2V 14B workflow for exact Chinese lip-sync & facial expression."""
    tpl_name = "03d_wan22_s2v_lipsync_2k_60fps_rife_api.json" if use_rife else "03c_wan22_s2v_lipsync_2k_api.json"
    tpl = json.loads((API_DIR / tpl_name).read_text(encoding="utf-8"))
    p = adapt_model_overrides(tpl, args, "videos_s2v")

    style = storyboard["project"]["global_style_prefix"]
    preset_key = "low_vram_16gb" if args.low_vram else "standard_24gb"
    preset = storyboard["project"]["generation_presets"][preset_key]

    acting = shot.get("expression_acting_en", "").strip()
    pos_text = f"{acting}. {shot['motion_prompt_en']}, {style}" if acting else f"{shot['motion_prompt_en']}, {style}"
    s2v_frames = snap_frames_4n1(audio_dur_sec + 0.35, fps=16.0, min_frames=77, max_frames=161)

    p["6"]["inputs"]["audio"] = audio_remote_name
    p["8"]["inputs"]["image"] = keyframe_remote_name
    p["9"]["inputs"]["text"] = pos_text
    p["11"]["inputs"]["width"] = preset["i2v_width"]
    p["11"]["inputs"]["height"] = preset["i2v_height"]
    p["11"]["inputs"]["length"] = s2v_frames
    p["12"]["inputs"]["seed"] = int(shot["seed"]) + args.seed_offset
    p["16"]["inputs"]["width"] = preset["upscale_width"]
    p["16"]["inputs"]["height"] = preset["upscale_height"]

    sub = "clips_s2v_2k_60fps" if use_rife else "clips_s2v_2k_16fps"
    p["18"]["inputs"]["filename_prefix"] = f"kanshanji_ch01/{sub}/{shot['shot_id']}"
    p = adapt_savevideo_schema(p, server_info)
    return p


# ---------------------------------------------------------------------------
# Stage 5: 2K 60fps + 0ms Lip-Sync Protection + Clause-Synced zh-Hans SRT/ASS + Assembly
# ---------------------------------------------------------------------------
def format_srt_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    total_ms = int(round(seconds * 1000))
    total_s, ms = divmod(total_ms, 1000)
    hrs, rem = divmod(total_s, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def format_ass_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    total_cs = int(round(seconds * 100))
    total_s, cs = divmod(total_cs, 100)
    hrs, rem = divmod(total_s, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hrs}:{mins:02d}:{secs:02d}.{cs:02d}"


def _clean_for_match(text: str) -> str:
    # Strip speaker prefixes like "周伯温：" and punctuation for fuzzy boundary matching
    if "：" in text[:6]:
        text = text.split("：", 1)[1]
    return "".join(ch for ch in text if "\u4e00" <= ch <= "\u9fff" or ch.isalnum())


def compute_shot_subtitle_clauses(
    shot: dict,
    clip_start: float,
    clip_dur: float,
    lead_in: float,
    aud_dur: float,
    timings_path: Path | None,
) -> list[dict]:
    """Splits a shot's speech into exact clause-level Simplified Chinese subtitle cues."""
    clauses = shot.get("subtitle_lines")
    if not clauses:
        fallback = (shot.get("dialogue_zh") or shot.get("narration_zh") or "").strip()
        if not fallback:
            return []
        clauses = [{"speaker": shot.get("voiceover", [{}])[0].get("speaker", "narrator"), "text": fallback}]

    speech_start = clip_start + lead_in
    speech_span = aud_dur if aud_dur > 0.2 else max(1.2, clip_dur - lead_in - 0.20)
    max_end = clip_start + clip_dur - 0.06

    # 1) Try exact WordBoundary alignment from edge-tts timings JSON if available
    boundaries = []
    if timings_path and timings_path.exists():
        try:
            raw_b = json.loads(timings_path.read_text(encoding="utf-8"))
            boundaries = [b for b in raw_b if _clean_for_match(b.get("text", ""))]
        except Exception:
            boundaries = []

    if boundaries:
        char_spans: list[tuple[str, float, float]] = []
        for b in boundaries:
            cleaned = _clean_for_match(b["text"])
            if not cleaned:
                continue
            b_start = float(b["start"])
            b_dur = max(0.04, float(b["dur"]))
            step = b_dur / len(cleaned)
            for idx_c, ch in enumerate(cleaned):
                char_spans.append((ch, b_start + idx_c * step, b_start + (idx_c + 1) * step))

        total_chars = len(char_spans)
        if total_chars > 0:
            events = []
            pos = 0
            for idx_cl, cl in enumerate(clauses):
                cl_clean = _clean_for_match(cl["text"])
                take = max(1, len(cl_clean))
                start_idx = min(pos, total_chars - 1)
                end_idx = min(pos + take - 1, total_chars - 1) if idx_cl < len(clauses) - 1 else total_chars - 1
                pos = min(total_chars, end_idx + 1)
                st = speech_start + char_spans[start_idx][1]
                et = min(max_end, speech_start + char_spans[end_idx][2] + 0.08)
                if et <= st + 0.25:
                    et = min(max_end, st + 0.45)
                events.append({
                    "start": st,
                    "end": et,
                    "speaker": cl.get("speaker", "narrator"),
                    "text": cl["text"],
                })
            # Ensure strictly non-overlapping sequential cues
            for i in range(len(events) - 1):
                if events[i]["end"] > events[i + 1]["start"] - 0.03:
                    events[i]["end"] = max(events[i]["start"] + 0.2, events[i + 1]["start"] - 0.03)
            return events

    # 2) Weighted character + punctuation pause distribution across real aud_dur
    weights = []
    for cl in clauses:
        t = cl["text"]
        core = _clean_for_match(t)
        pause_bonus = 1.6 if any(p in t for p in ("。", "！", "？", "……", "——")) else 0.7
        weights.append(max(2.0, float(len(core))) + pause_bonus)
    w_sum = sum(weights) or 1.0

    events = []
    cur = speech_start
    for idx_cl, (cl, w) in enumerate(zip(clauses, weights)):
        seg_dur = speech_span * (w / w_sum)
        st = cur
        et = min(max_end, cur + seg_dur - (0.04 if idx_cl < len(clauses) - 1 else 0.0))
        if et <= st + 0.25:
            et = min(max_end, st + 0.35)
        events.append({
            "start": st,
            "end": et,
            "speaker": cl.get("speaker", "narrator"),
            "text": cl["text"],
        })
        cur += seg_dur
    return events


def write_subtitles_srt_and_ass(
    shots: list[dict],
    clip_meta: list[dict],
    xfade_sec: float,
    audio_dir: Path,
    srt_path: Path,
    ass_path: Path,
    font_name: str = "",
) -> None:
    all_events: list[dict] = []
    cursor = 0.0
    for i, (shot, meta) in enumerate(zip(shots, clip_meta)):
        dur = meta["dur"]
        lead = meta.get("lead_in", 0.25)
        aud_dur = meta.get("aud_dur", 0.0)
        timings_path = audio_dir / f"{shot['shot_id']}_timings.json"
        evs = compute_shot_subtitle_clauses(shot, cursor, dur, lead, aud_dur, timings_path)
        all_events.extend(evs)
        cursor += dur - (xfade_sec if i < len(shots) - 1 else 0.0)

    # 1. Write standard Simplified Chinese SRT
    srt_lines = []
    for idx, ev in enumerate(all_events, 1):
        srt_lines.append(f"{idx}\n{format_srt_time(ev['start'])} --> {format_srt_time(ev['end'])}\n{ev['text']}\n")
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    srt_path.write_text("\n".join(srt_lines), encoding="utf-8")

    # 2. Write 2K 9:16 Cinema ASS (Simplified Chinese, speaker-differentiated palette, safe bottom margin)
    fn = font_name or "Noto Sans CJK SC"
    style_map = {
        "narrator": "Narrator",
        "shenyan": "ShenYan",
        "shenyan_os": "InnerThought",
        "zhoubowen": "ZhouBowen",
        "chenhenian": "ChenHenian",
        "guxiaozhou": "GuXiaozhou",
    }
    ass_header = f"""[Script Info]
Title: 勘山记 第一章 秋雨封井 (简体中文逐句对齐字幕)
ScriptType: v4.00+
PlayResX: 1440
PlayResY: 2560
WrapStyle: 1
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Narrator,{fn},58,&H00DCE5EB,&H000000FF,&H2010151C,&H700A0D12,0,0,0,0,100,100,2,0,1,3.2,1.6,2,90,90,245,1
Style: ShenYan,{fn},62,&H00FFF6EC,&H000000FF,&H100E141C,&H700A0D12,-1,0,0,0,100,100,2,0,1,3.6,1.8,2,90,90,245,1
Style: InnerThought,{fn},58,&H00F2DFC4,&H000000FF,&H20121822,&H700A0D12,0,-1,0,0,100,100,2,0,1,3.0,1.5,2,90,90,245,1
Style: ZhouBowen,{fn},62,&H00C8E0F0,&H000000FF,&H1012110E,&H700A0D12,-1,0,0,0,100,100,2,0,1,3.6,1.8,2,90,90,245,1
Style: ChenHenian,{fn},62,&H00B8DCF5,&H000000FF,&H1012110E,&H700A0D12,-1,0,0,0,100,100,2,0,1,3.6,1.8,2,90,90,245,1
Style: GuXiaozhou,{fn},62,&H00DCF5FF,&H000000FF,&H100E141C,&H700A0D12,-1,0,0,0,100,100,2,0,1,3.6,1.8,2,90,90,245,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    ass_events = []
    for ev in all_events:
        st_name = style_map.get(ev["speaker"], "Narrator")
        safe_txt = ev["text"].replace("\n", "\\N")
        ass_events.append(
            f"Dialogue: 0,{format_ass_time(ev['start'])},{format_ass_time(ev['end'])},{st_name},,0,0,0,,{{\\fad(80,80)}}{safe_txt}"
        )
    ass_path.write_text(ass_header + "\n".join(ass_events) + "\n", encoding="utf-8")
    print(f"[字幕] 已生成逐句对齐简体中文字幕 ({len(all_events)} 条): {srt_path.name} + {ass_path.name}")


def probe_video_stream(path: Path) -> tuple[float, float, int, int]:
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate:format=duration",
        "-of", "json", str(path),
    ]
    out = subprocess.check_output(cmd, text=True)
    data = json.loads(out)
    stream = data["streams"][0]
    w = int(stream["width"])
    h = int(stream["height"])
    num, den = stream["r_frame_rate"].split("/")
    fps = float(num) / float(den)
    dur = float(data["format"]["duration"])
    return dur, fps, w, h


def probe_audio_duration(path: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "json", str(path),
    ]
    out = subprocess.check_output(cmd, text=True)
    data = json.loads(out)
    return float(data["format"]["duration"])


def normalize_clip_2k_60fps_with_audio(
    src_video: Path,
    src_audio: Path | None,
    dst_mp4: Path,
    lipsync_locked: bool = False,
    force: bool = False,
) -> dict:
    """
    Standardizes a shot clip to exact 1440x2560 @ 60fps + 48kHz stereo AAC voiceover.
    When lipsync_locked=True (Wan 2.2 S2V), enforces 0ms lead-in and ZERO setpts stretching
    so audio-driven lip movements remain sample-accurate from first syllable to last.
    """
    lead_in = 0.0 if lipsync_locked else 0.25
    tail_breath = 0.30 if lipsync_locked else 0.45
    aud_dur = probe_audio_duration(src_audio) if (src_audio and src_audio.exists()) else 0.0

    if dst_mp4.exists() and not force:
        dur, _, _, _ = probe_video_stream(dst_mp4)
        return {"path": dst_mp4, "dur": dur, "lead_in": lead_in, "aud_dur": aud_dur, "lipsync_locked": lipsync_locked}

    vid_dur, fps, w, h = probe_video_stream(src_video)
    target_dur = max(vid_dur, lead_in + aud_dur + tail_breath) if aud_dur > 0 else vid_dur
    dst_mp4.parent.mkdir(parents=True, exist_ok=True)

    # Video filtergraph: 2K scale + smooth 60fps + duration match
    vf_parts = []
    if w != 1440 or h != 2560:
        vf_parts.append("scale=1440:2560:flags=lanczos")

    if target_dur > vid_dur + 0.05:
        if lipsync_locked:
            # Never time-stretch S2V video; only hold final calm frame after speech finishes
            extra_hold = max(0.0, target_dur - vid_dur)
        else:
            stretch = min(1.35, target_dur / vid_dur)
            vf_parts.append(f"setpts={stretch:.5f}*PTS")
            stretched_dur = vid_dur * stretch
            extra_hold = max(0.0, target_dur - stretched_dur)
    else:
        extra_hold = 0.0

    if fps < 55.0:
        vf_parts.append("minterpolate=fps=60:mi_mode=blend")
    else:
        vf_parts.append("fps=60")

    if extra_hold > 0.02:
        vf_parts.append(f"tpad=stop_mode=clone:stop_duration={extra_hold:.3f}")
    vf_parts.append("format=yuv420p")

    if src_audio and src_audio.exists():
        delay_ms = int(round(lead_in * 1000))
        af_parts = [
            "aresample=48000",
            "aformat=channel_layouts=stereo",
            "loudnorm=I=-16:TP=-1.5:LRA=11",
        ]
        if delay_ms > 0:
            af_parts.append(f"adelay={delay_ms}|{delay_ms}")
        af_parts.extend([f"apad=whole_dur={target_dur:.3f}", f"atrim=0:{target_dur:.3f}"])
        af = ",".join(af_parts)
        cmd = [
            "ffmpeg", "-y",
            "-i", str(src_video),
            "-i", str(src_audio),
            "-filter_complex", f"[0:v]{','.join(vf_parts)}[vout];[1:a]{af}[aout]",
            "-map", "[vout]", "-map", "[aout]",
            "-t", f"{target_dur:.3f}",
            "-r", "60",
            "-c:v", "libx264", "-profile:v", "high", "-level:v", "5.2",
            "-crf", "18", "-preset", "veryfast",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            str(dst_mp4),
        ]
    else:
        cmd = [
            "ffmpeg", "-y",
            "-i", str(src_video),
            "-f", "lavfi", "-t", f"{target_dur:.3f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
            "-vf", ",".join(vf_parts),
            "-map", "0:v:0", "-map", "1:a:0",
            "-t", f"{target_dur:.3f}",
            "-r", "60",
            "-c:v", "libx264", "-profile:v", "high", "-level:v", "5.2",
            "-crf", "18", "-preset", "veryfast",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            str(dst_mp4),
        ]

    tag = "唇语0ms锁同步+2K60fps" if lipsync_locked else "音画同步+2K60fps"
    print(
        f"  [{tag}] {src_video.name} ({w}x{h}@{fps:.0f}fps, {vid_dur:.1f}s) "
        f"+ 配音({aud_dur:.1f}s) -> {target_dur:.2f}s @ 1440x2560 60fps"
    )
    subprocess.run(cmd, check=True)
    out_dur, _, _, _ = probe_video_stream(dst_mp4)
    return {"path": dst_mp4, "dur": out_dur, "lead_in": lead_in, "aud_dur": aud_dur, "lipsync_locked": lipsync_locked}


def mix_ambience_or_bgm(in_mp4: Path, out_mp4: Path, total_dur: float, args: argparse.Namespace) -> None:
    """Layers subtle autumn rain ambience and/or custom BGM underneath the voiceover."""
    if not args.auto_rain_sfx and not args.bgm:
        shutil.copy2(in_mp4, out_mp4)
        return

    cmd = ["ffmpeg", "-y", "-i", str(in_mp4)]
    mix_inputs = ["[0:a]"]
    fc_parts = []
    next_idx = 1

    if args.auto_rain_sfx:
        cmd.extend(["-f", "lavfi", "-t", f"{total_dur:.3f}", "-i", "anoisesrc=c=pink:r=48000:a=0.12"])
        fade_out_start = max(0.0, total_dur - 2.0)
        fc_parts.append(
            f"[{next_idx}:a]highpass=f=320,lowpass=f=4200,volume=0.14,"
            f"afade=t=in:st=0:d=1.2,afade=t=out:st={fade_out_start:.2f}:d=2.0,"
            f"aformat=channel_layouts=stereo[rain]"
        )
        mix_inputs.append("[rain]")
        next_idx += 1

    if args.bgm:
        bgm_path = Path(args.bgm)
        if bgm_path.exists():
            cmd.extend(["-stream_loop", "-1", "-i", str(bgm_path)])
            fade_out_start = max(0.0, total_dur - 2.5)
            fc_parts.append(
                f"[{next_idx}:a]aresample=48000,aformat=channel_layouts=stereo,"
                f"atrim=0:{total_dur:.3f},volume=0.16,"
                f"afade=t=in:st=0:d=1.5,afade=t=out:st={fade_out_start:.2f}:d=2.5[bgm]"
            )
            mix_inputs.append("[bgm]")
            next_idx += 1
        else:
            print(f"[警告] 指定的 BGM 不存在，已忽略: {bgm_path}")

    fc_parts.append(
        f"{''.join(mix_inputs)}amix=inputs={len(mix_inputs)}:duration=first:dropout_transition=2:normalize=0,"
        f"alimiter=limit=0.95[afinal]"
    )
    cmd.extend([
        "-filter_complex", ";".join(fc_parts),
        "-map", "0:v:0", "-map", "[afinal]",
        "-c:v", "copy",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart",
        str(out_mp4),
    ])
    print("[混音] 正在叠加秋雨环境音 / BGM 氛围层...")
    subprocess.run(cmd, check=True)


def assemble_chapter(shots: list[dict], clips_dir: Path, audio_dir: Path, out_dir: Path, args: argparse.Namespace) -> None:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("[警告] 未检测到 ffmpeg/ffprobe，跳过自动补帧、配音对齐与整章拼接。单镜视频与配音保留在 output/ 目录。")
        return

    norm_dir = out_dir / "clips_2k_60fps_voiced"
    clip_meta = []

    for shot in shots:
        sid = shot["shot_id"]
        src_vid = clips_dir / f"{sid}.mp4"
        if not src_vid.exists():
            print(f"[跳过拼接] 缺少单镜视频: {src_vid}")
            return
        src_aud = None if args.tts == "none" else find_existing_audio(audio_dir, sid)
        lipsync_locked = (clips_dir / f"{sid}.s2v.flag").exists()
        dst_mp4 = norm_dir / f"{sid}_2k60_av.mp4"
        meta = normalize_clip_2k_60fps_with_audio(
            src_vid, src_aud, dst_mp4, lipsync_locked=lipsync_locked, force=args.force
        )
        clip_meta.append(meta)

    xfade = 0.0 if args.no_xfade else 0.25
    srt_path = out_dir / "kanshanji_ch01_2k60fps_zh_Hans.srt"
    ass_path = out_dir / "kanshanji_ch01_2k60fps_zh_Hans.ass"
    write_subtitles_srt_and_ass(shots, clip_meta, xfade, audio_dir, srt_path, ass_path, font_name=args.font_name)

    stitched_raw = out_dir / "_stitched_voice_tmp.mp4"
    final_voiced = out_dir / "勘山记_第01章_秋雨封井_2K60fps_有配音无字版.mp4"

    if len(clip_meta) == 1:
        shutil.copy2(clip_meta[0]["path"], stitched_raw)
    elif xfade <= 0.0:
        concat_txt = out_dir / "concat_list.txt"
        concat_txt.write_text(
            "\n".join(f"file '{m['path'].resolve().as_posix()}'" for m in clip_meta) + "\n",
            encoding="utf-8",
        )
        cmd = [
            "ffmpeg", "-y", "-f", "concat", "-safe", "0",
            "-i", str(concat_txt), "-c", "copy", str(stitched_raw),
        ]
        subprocess.run(cmd, check=True)
    else:
        cmd = ["ffmpeg", "-y"]
        for m in clip_meta:
            cmd.extend(["-i", str(m["path"])])
        v_filters = []
        a_filters = []
        offset = clip_meta[0]["dur"] - xfade
        prev_v = "[0:v]"
        prev_a = "[0:a]"
        for i in range(1, len(clip_meta)):
            out_v = f"[v{i}]" if i < len(clip_meta) - 1 else "[vout]"
            out_a = f"[a{i}]" if i < len(clip_meta) - 1 else "[aout]"
            v_filters.append(
                f"{prev_v}[{i}:v]xfade=transition=fadeblack:duration={xfade:.2f}:offset={offset:.3f}{out_v}"
            )
            a_filters.append(
                f"{prev_a}[{i}:a]acrossfade=d={xfade:.2f}:c1=tri:c2=tri{out_a}"
            )
            prev_v, prev_a = out_v, out_a
            if i < len(clip_meta) - 1:
                offset += clip_meta[i]["dur"] - xfade
        cmd.extend([
            "-filter_complex", ";".join(v_filters + a_filters),
            "-map", "[vout]", "-map", "[aout]",
            "-r", "60",
            "-c:v", "libx264", "-profile:v", "high", "-level:v", "5.2",
            "-crf", "18", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart",
            str(stitched_raw),
        ])
        print(f"[拼片] 正在合成 2K 60fps 有配音完整成片 ({len(clip_meta)} 镜头)...")
        subprocess.run(cmd, check=True)

    total_dur, _, _, _ = probe_video_stream(stitched_raw)
    mix_ambience_or_bgm(stitched_raw, final_voiced, total_dur, args)
    stitched_raw.unlink(missing_ok=True)
    print(f"[完成] 2K 60fps 有配音无字母版已输出: {final_voiced}")

    if not args.no_burn_subtitles:
        final_sub = out_dir / "勘山记_第01章_秋雨封井_2K60fps_唇语配音带简体字幕.mp4"
        ass_escaped = str(ass_path.resolve()).replace("\\", "/").replace(":", "\\:")
        cmd = [
            "ffmpeg", "-y", "-i", str(final_voiced),
            "-vf", f"ass='{ass_escaped}'",
            "-c:v", "libx264", "-profile:v", "high", "-level:v", "5.2",
            "-crf", "18", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-c:a", "copy",
            "-movflags", "+faststart",
            str(final_sub),
        ]
        print("[字幕烧录] 正在烧录 2K 竖屏电影级简体中文字幕 (ASS)...")
        subprocess.run(cmd, check=True)
        print(f"[完成] 最终带简体中文字幕 2K 60fps 成片已输出: {final_sub}")


# ---------------------------------------------------------------------------
# Main orchestrator
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="《勘山记》第一章 ComfyUI 全自动 2K 60fps 含多角色配音、唇语同步与简体中文字幕 竖屏生成脚本")
    parser.add_argument("--server", default="http://127.0.0.1:8188", help="ComfyUI 地址 (默认 http://127.0.0.1:8188)")
    parser.add_argument("--stage", default="all", choices=["all", "chars", "wardrobe_props", "audio", "keyframes", "videos", "assemble"], help="运行阶段")
    parser.add_argument("--mode", default="auto", choices=["auto", "native", "rife"], help="补帧模式")
    parser.add_argument("--lipsync", default="auto", choices=["auto", "s2v", "i2v"], help="开口对白镜唇语模式: auto(检测到Wan2.2 S2V自动启用音频驱动唇语) / s2v(强制S2V) / i2v(纯I2V)")
    parser.add_argument("--tts", default="edge", choices=["edge", "custom", "none"], help="配音模式: edge(默认自动五角色中文配音+词级时间轴) / custom(自定义音频) / none")
    parser.add_argument("--auto-rain-sfx", action="store_true", help="自动混入一层柔和秋雨环境白噪底音（推荐开启）")
    parser.add_argument("--bgm", default="", help="可选背景音乐文件路径")
    parser.add_argument("--shots", default="", help="仅跑指定镜头，逗号分隔，例如 S04,S05,S09")
    parser.add_argument("--low-vram", action="store_true", help="12-16GB 显存模式（底层 480x832，仍超分至 2K 1440x2560）")
    parser.add_argument("--frames", type=int, default=81, help="非S2V镜头原生帧数，须满足 4n+1（默认 81 帧）")
    parser.add_argument("--seed-offset", type=int, default=0, help="全局随机种子偏移")
    parser.add_argument("--force", action="store_true", help="强制重跑已存在的产物")
    parser.add_argument("--dry-run", action="store_true", help="离线干跑校验（不连接 ComfyUI）")
    parser.add_argument("--no-xfade", action="store_true", help="直接无损拼接，不做黑场渐变")
    parser.add_argument("--burn-subtitles", action="store_true", help="兼容保留项（现已默认自动烧录简体中文 ASS 字幕）")
    parser.add_argument("--no-burn-subtitles", action="store_true", help="跳过字幕烧录（仅保留外挂 .srt 与 .ass）")
    parser.add_argument("--font-name", default="", help="中文字幕字体名（如 Microsoft YaHei / PingFang SC / Noto Sans CJK SC）")
    parser.add_argument("--output-dir", default=str(BASE_DIR / "output"), help="本地输出目录")

    # Model filename overrides
    parser.add_argument("--flux-unet", default="flux1-dev-kontext_fp8_scaled.safetensors")
    parser.add_argument("--clip-l", default="clip_l.safetensors")
    parser.add_argument("--t5xxl", default="t5xxl_fp8_e4m3fn_scaled.safetensors")
    parser.add_argument("--flux-vae", default="ae.safetensors")
    parser.add_argument("--wan-high", default="wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors")
    parser.add_argument("--wan-low", default="wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors")
    parser.add_argument("--wan-s2v", default="wan2.2_s2v_14B_fp8_scaled.safetensors")
    parser.add_argument("--audio-encoder", default="wav2vec2_large_english_fp16.safetensors")
    parser.add_argument("--wan-clip", default="umt5_xxl_fp8_e4m3fn_scaled.safetensors")
    parser.add_argument("--wan-vae", default="wan_2.1_vae.safetensors")
    parser.add_argument("--upscaler", default="RealESRGAN_x2plus.pth")
    parser.add_argument("--rife-ckpt", default="rife49.pth")
    args = parser.parse_args()

    if (args.frames - 1) % 4 != 0:
        print(f"[错误] Wan2.2 要求 --frames 必须满足 4n+1（如 49 / 65 / 81），当前为 {args.frames}", file=sys.stderr)
        return 1

    storyboard = json.loads(STORYBOARD_PATH.read_text(encoding="utf-8"))
    characters = storyboard["characters"]
    wardrobe_variants = storyboard.get("wardrobe_variants", [])
    prop_sheets = storyboard.get("prop_sheets", [])
    voice_cast = storyboard.get("voice_cast", {})
    shots = storyboard["shots"]
    if args.shots.strip():
        wanted = {s.strip().upper() for s in args.shots.split(",") if s.strip()}
        shots = [s for s in shots if s["shot_id"].upper() in wanted]
        if not shots:
            print(f"[错误] 未匹配到任何镜头: {args.shots}", file=sys.stderr)
            return 1

    out_dir = Path(args.output_dir)
    chars_dir = out_dir / "chars"
    props_dir = out_dir / "props"
    audio_dir = out_dir / "audio"
    kf_dir = out_dir / "keyframes"
    clips_dir = out_dir / "clips"
    server = args.server.rstrip("/")
    client_id = f"kanshanji_{uuid.uuid4().hex[:8]}"

    # Dry-run mode
    if args.dry_run:
        dbg_dir = out_dir / "debug_payloads"
        dbg_dir.mkdir(parents=True, exist_ok=True)
        remote_assets: dict[str, str] = {}
        for c in characters:
            remote_assets[c["ref_filename"]] = c["ref_filename"]
            ta = c.get("turnaround_filename", f"turnaround_{c['id']}.png")
            remote_assets[ta] = ta
        for wv in wardrobe_variants:
            remote_assets[wv["ref_filename"]] = wv["ref_filename"]
        for ps in prop_sheets:
            remote_assets[ps["ref_filename"]] = ps["ref_filename"]

        use_rife = args.mode == "rife"
        use_s2v_dry = args.lipsync != "i2v"
        export_voiceover_script(shots, voice_cast, out_dir / "配音台词表.txt")
        for c in characters:
            p = build_char_payload(c, args)
            (dbg_dir / f"stage1_char_{c['id']}.json").write_text(json.dumps(p, ensure_ascii=False, indent=2), encoding="utf-8")
        for wv in wardrobe_variants:
            p = build_wardrobe_payload(wv, remote_assets, args)
            (dbg_dir / f"stage1b_wardrobe_{wv['id']}.json").write_text(json.dumps(p, ensure_ascii=False, indent=2), encoding="utf-8")
        for ps in prop_sheets:
            p = build_prop_sheet_payload(ps, args)
            (dbg_dir / f"stage1c_prop_{ps['id']}.json").write_text(json.dumps(p, ensure_ascii=False, indent=2), encoding="utf-8")

        s2v_count = 0
        for s in shots:
            kf_p = build_keyframe_payload(s, storyboard, remote_assets, args)
            (dbg_dir / f"stage2_kf_{s['shot_id']}.json").write_text(json.dumps(kf_p, ensure_ascii=False, indent=2), encoding="utf-8")
            if use_s2v_dry and s.get("speech_mode") == "on_screen_lipsync":
                vid_p = build_s2v_video_payload(s, storyboard, f"{s['shot_id']}.png", f"{s['shot_id']}.mp3", 4.8, use_rife, {}, args)
                s2v_count += 1
            else:
                vid_p = build_video_payload(s, storyboard, f"{s['shot_id']}.png", use_rife, {}, args)
            (dbg_dir / f"stage3_vid_{s['shot_id']}.json").write_text(json.dumps(vid_p, ensure_ascii=False, indent=2), encoding="utf-8")

        fake_meta = [
            {
                "dur": float(s["duration_sec"]),
                "lead_in": 0.0 if (use_s2v_dry and s.get("speech_mode") == "on_screen_lipsync") else 0.25,
                "aud_dur": 4.4,
            }
            for s in shots
        ]
        write_subtitles_srt_and_ass(
            shots,
            fake_meta,
            0.0 if args.no_xfade else 0.25,
            audio_dir,
            out_dir / "kanshanji_ch01_2k60fps_zh_Hans.srt",
            out_dir / "kanshanji_ch01_2k60fps_zh_Hans.ass",
            font_name=args.font_name,
        )
        print(
            f"[Dry-Run 通过] 已生成 {len(characters)} 角色 + {len(wardrobe_variants)} 换装三视图 + "
            f"{len(prop_sheets)} 道具表 + {len(shots)} 三锁关键帧 + {len(shots)} 视频(含 {s2v_count} 镜 S2V 音频唇语同步) + 逐句简体 SRT/ASS 字幕"
        )
        return 0

    # Stage 2 (Audio) can run even without ComfyUI online
    if args.stage == "audio":
        generate_voiceovers(shots, voice_cast, audio_dir, args)
        return 0

    # Live ComfyUI preflight inspection
    server_info = {}
    if args.stage != "assemble":
        print(f"[自检] 正在连接 ComfyUI: {server}")
        try:
            server_info = inspect_comfy_server(server)
        except Exception as exc:
            print(f"[错误] 无法连接到 ComfyUI ({server}): {exc}", file=sys.stderr)
            return 1

        required_nodes = ["UNETLoader", "DualCLIPLoader", "CLIPLoader", "VAELoader", "ReferenceLatent", "FluxKontextImageScale", "WanImageToVideo", "CreateVideo", "SaveVideo", "UpscaleModelLoader"]
        missing_nodes = [n for n in required_nodes if n not in server_info]
        if missing_nodes:
            print(f"[错误] ComfyUI 缺少核心节点（请升级 ComfyUI）: {missing_nodes}", file=sys.stderr)
            return 1

        model_checks = [
            ("UNETLoader", "unet_name", [args.flux_unet, args.wan_high, args.wan_low], "models/diffusion_models/"),
            ("DualCLIPLoader", "clip_name1", [args.clip_l], "models/text_encoders/"),
            ("DualCLIPLoader", "clip_name2", [args.t5xxl], "models/text_encoders/"),
            ("CLIPLoader", "clip_name", [args.wan_clip], "models/text_encoders/"),
            ("VAELoader", "vae_name", [args.flux_vae, args.wan_vae], "models/vae/"),
            ("UpscaleModelLoader", "model_name", [args.upscaler], "models/upscale_models/"),
        ]
        missing_models = []
        for node_name, field, wanted_list, folder in model_checks:
            avail = set(get_combo_choices(server_info.get(node_name), field))
            if avail:
                for fname in wanted_list:
                    if fname not in avail:
                        missing_models.append(f"  - {fname}  (应放入 ComfyUI/{folder})")
        if missing_models:
            print("[警告] 以下模型在 ComfyUI 下拉列表中未找到（若文件名不同，可用命令行参数指定）:")
            for line in missing_models:
                print(line)

    has_rife = "RIFE VFI" in server_info
    if args.mode == "rife":
        if not has_rife:
            print("[错误] 指定了 --mode rife，但 ComfyUI 未安装 RIFE VFI（请安装 ComfyUI-Frame-Interpolation）", file=sys.stderr)
            return 1
        use_rife = True
    elif args.mode == "native":
        use_rife = False
    else:
        use_rife = has_rife

    # Check S2V lip-sync readiness
    s2v_nodes_ok = all(n in server_info for n in ("WanSoundImageToVideo", "AudioEncoderLoader", "AudioEncoderEncode", "LoadAudio"))
    avail_unets = set(get_combo_choices(server_info.get("UNETLoader"), "unet_name"))
    avail_aencs = set(get_combo_choices(server_info.get("AudioEncoderLoader"), "audio_encoder_name"))
    s2v_models_ok = (not avail_unets or args.wan_s2v in avail_unets) and (not avail_aencs or args.audio_encoder in avail_aencs)
    if args.lipsync == "s2v":
        if not s2v_nodes_ok:
            print("[错误] 指定了 --lipsync s2v，但 ComfyUI 缺少 WanSoundImageToVideo / AudioEncoder 节点（请升级 ComfyUI）", file=sys.stderr)
            return 1
        use_s2v = True
    elif args.lipsync == "i2v":
        use_s2v = False
    else:
        use_s2v = s2v_nodes_ok and s2v_models_ok

    if args.stage in ("all", "videos"):
        print(f"[模式] 补帧路线: {'ComfyUI 内置 RIFE 4x 直出 2K 60fps' if use_rife else '纯原生 2K 16fps + FFmpeg 光流补帧至 60fps'}")
        if use_s2v:
            print("[唇语] 已启用 Wan 2.2 S2V 14B 音频驱动唇语同步：6 镜开口对白(S04/S05/S07/S09/S16/S17) 自动走 S2V，其余 14 镜走 I2V 闭口演技。")
        else:
            print(
                "[提示] 未检测到 Wan 2.2 S2V 模型或节点，开口镜将暂退回 Wan 2.2 I2V。\n"
                f"       如需精准唇语同步，请放入 {args.wan_s2v} (models/diffusion_models/) 与 {args.audio_encoder} (models/audio_encoders/)。"
            )

    # Unified remote asset map: local filename -> uploaded ComfyUI input filename
    remote_assets: dict[str, str] = {}

    def ensure_base_chars_uploaded(generate_missing: bool) -> None:
        for c in characters:
            face_name = c["ref_filename"]
            local_face = chars_dir / face_name
            if local_face.exists() and not (generate_missing and args.force):
                print(f"  [复用已有定妆脸] {face_name}")
            elif generate_missing:
                payload = build_char_payload(c, args)
                hist = queue_and_wait(server, payload, client_id, f"角色定妆:{c['name_zh']}")
                finfo = extract_first_file(hist, (".png", ".webp", ".jpg"))
                download_comfy_output(server, finfo, local_face)
            if local_face.exists():
                remote_assets[face_name] = upload_file_to_comfy(server, local_face, face_name)

            ta_name = c.get("turnaround_filename", f"turnaround_{c['id']}.png")
            local_ta = chars_dir / ta_name
            if local_ta.exists():
                remote_assets[ta_name] = upload_file_to_comfy(server, local_ta, ta_name)
                print(f"  [已上传三视图] {c['name_zh']} -> {ta_name}")

    # Stage 1: Base Characters (4 faces + 4 base full-body turnarounds)
    if args.stage in ("all", "chars"):
        print("\n=== Stage 1: 锁定并上传 4 位主角定妆脸 + 常服全身三视图 ===")
        ensure_base_chars_uploaded(generate_missing=True)
    elif args.stage in ("wardrobe_props", "keyframes"):
        ensure_base_chars_uploaded(generate_missing=False)

    # Stage 1B: Scene-Specific Wardrobe Turnarounds & Hero Tool/Prop Sheets
    if args.stage in ("all", "wardrobe_props"):
        print("\n=== Stage 1B: 生成并上传场景专属换装三视图与全章工具道具表 ===")
        for wv in wardrobe_variants:
            fname = wv["ref_filename"]
            local_wv = chars_dir / fname
            if local_wv.exists() and not args.force:
                print(f"  [复用已有换装三视图] {fname}")
            else:
                payload = build_wardrobe_payload(wv, remote_assets, args)
                hist = queue_and_wait(server, payload, client_id, f"场景换装:{wv['name_zh']}")
                finfo = extract_first_file(hist, (".png", ".webp", ".jpg"))
                download_comfy_output(server, finfo, local_wv)
            remote_assets[fname] = upload_file_to_comfy(server, local_wv, fname)
            print(f"  [已上传换装三视图] {wv['name_zh']} -> {fname}")

        for ps in prop_sheets:
            fname = ps["ref_filename"]
            local_ps = props_dir / fname
            if local_ps.exists() and not args.force:
                print(f"  [复用已有道具表] {fname}")
            else:
                payload = build_prop_sheet_payload(ps, args)
                hist = queue_and_wait(server, payload, client_id, f"道具设定:{ps['name_zh']}")
                finfo = extract_first_file(hist, (".png", ".webp", ".jpg"))
                download_comfy_output(server, finfo, local_ps)
            remote_assets[fname] = upload_file_to_comfy(server, local_ps, fname)
            print(f"  [已上传道具设定图] {ps['name_zh']} -> {fname}")
    elif args.stage == "keyframes":
        for wv in wardrobe_variants:
            local_wv = chars_dir / wv["ref_filename"]
            if local_wv.exists():
                remote_assets[wv["ref_filename"]] = upload_file_to_comfy(server, local_wv, wv["ref_filename"])
        for ps in prop_sheets:
            local_ps = props_dir / ps["ref_filename"]
            if local_ps.exists():
                remote_assets[ps["ref_filename"]] = upload_file_to_comfy(server, local_ps, ps["ref_filename"])

    # Stage 2: Voiceovers (runs BEFORE Stage 4 so S2V lip-sync gets exact audio files!)
    if args.stage == "all":
        generate_voiceovers(shots, voice_cast, audio_dir, args)

    # Stage 3: 3-Ref Consistent Keyframes (Face + Scene Wardrobe + Active Tools/Props)
    kf_remote_map: dict[str, str] = {}
    if args.stage in ("all", "keyframes"):
        print(f"\n=== Stage 3: 批量生成 {len(shots)} 镜三锁(人脸+场景换装+工具道具) 9:16 关键帧 ===")
        for s in shots:
            sid = s["shot_id"]
            local_kf = kf_dir / f"{sid}.png"
            if local_kf.exists() and not args.force:
                print(f"  [复用已有关键帧] {sid} ({s['title_zh']})")
            else:
                payload = build_keyframe_payload(s, storyboard, remote_assets, args)
                hist = queue_and_wait(
                    server,
                    payload,
                    client_id,
                    f"关键帧:{sid}-{s['title_zh']} | 换装:{s.get('wardrobe_state_zh', '')[:18]}",
                )
                finfo = extract_first_file(hist, (".png", ".webp", ".jpg"))
                download_comfy_output(server, finfo, local_kf)
            remote_kf = upload_file_to_comfy(server, local_kf, f"kanshanji_{sid}.png")
            kf_remote_map[sid] = remote_kf
    elif args.stage == "videos":
        for s in shots:
            sid = s["shot_id"]
            local_kf = kf_dir / f"{sid}.png"
            if local_kf.exists():
                kf_remote_map[sid] = upload_file_to_comfy(server, local_kf, f"kanshanji_{sid}.png")
            else:
                kf_remote_map[sid] = f"kanshanji_{sid}.png"

    # Stage 4: Wan 2.2 S2V (On-Screen Lip-Sync) + Wan 2.2 I2V (Silent Acting) + 2K Upscale
    if args.stage in ("all", "videos"):
        print(f"\n=== Stage 4: 批量生成 {len(shots)} 镜 2K 竖屏视频（开口镜自动音频唇语同步 / 旁白镜闭口演神态） ===")
        for s in shots:
            sid = s["shot_id"]
            local_mp4 = clips_dir / f"{sid}.mp4"
            s2v_flag = clips_dir / f"{sid}.s2v.flag"
            if local_mp4.exists() and not args.force:
                print(f"  [复用已有视频] {sid} ({s['title_zh']})")
                continue

            local_aud = None if args.tts == "none" else find_existing_audio(audio_dir, sid)
            should_s2v = use_s2v and s.get("speech_mode") == "on_screen_lipsync" and (local_aud is not None)
            if should_s2v and local_aud is not None:
                remote_aud = upload_file_to_comfy(server, local_aud, f"kanshanji_{sid}{local_aud.suffix}")
                aud_dur = probe_audio_duration(local_aud) if shutil.which("ffprobe") else float(s["duration_sec"])
                payload = build_s2v_video_payload(s, storyboard, kf_remote_map[sid], remote_aud, aud_dur, use_rife, server_info, args)
                label = f"S2V唇语:{sid}-{s['title_zh']}({s.get('speaking_character', '')})"
            else:
                payload = build_video_payload(s, storyboard, kf_remote_map[sid], use_rife, server_info, args)
                label = f"I2V神态:{sid}-{s['title_zh']}"

            hist = queue_and_wait(server, payload, client_id, label, poll_sec=5.0)
            finfo = extract_first_file(hist, (".mp4", ".webm", ".mkv", ".mov"))
            download_comfy_output(server, finfo, local_mp4)
            if should_s2v:
                s2v_flag.write_text("s2v_lipsync\n", encoding="utf-8")
            elif s2v_flag.exists():
                s2v_flag.unlink()

    # Stage 5: 2K 60fps + 0ms Lip-Sync Protection + Rain Ambience + Clause-Synced zh-Hans SRT/ASS + Assembly
    if args.stage in ("all", "assemble"):
        print("\n=== Stage 5: 2K 60fps 补帧、0ms 唇语对齐、雨声混音与逐句简体中文字幕烧录 ===")
        assemble_chapter(shots, clips_dir, audio_dir, out_dir, args)

    print("\n全部任务执行完毕。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
