#!/usr/bin/env python3
"""
PuppetMaker Multi-Character Opera 1080p MP4 Renderer (tools/render_opera.py)
============================================================================
여러 개의 퍼펫메이커(각 인물 담당)가 독립적으로 연기하는 무대 감독(.opera.json) 또는 단일 인형 대본을
헤드리스 크롬(Playwright) + FFmpeg 파이프라인으로 프레임 드랍 0%의 1920x1080 MP4 영상으로 렌더링합니다.

기능:
- raw_audio가 지정된 경우 자동으로 `voice_editor.py`를 호출해 절은 부분(실수/재녹음) 컷편집 + BGM 덕킹 + SRT 자막 생성
- 각 배역별 독립 PuppetMaker 인스턴스 로드 및 `library/shared-library.json` 온라인 동기화 라이브러리 자동 적용
- 실시간 녹화(MediaRecorder)의 버벅임·프레임 드랍 없이 정확한 `t = frame / fps` 결정론적 오프라인 렌더링
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import http.server
import json
import math
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from playwright.async_api import async_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))
from studio_server import make_handler  # noqa: E402


def start_ephemeral_server() -> tuple[http.server.ThreadingHTTPServer, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), make_handler(auto_git_push=False))
    # 조용한 로그 처리
    srv.RequestHandlerClass.log_message = lambda *args, **kwargs: None
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


def get_audio_duration(audio_path: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(audio_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return float(res.stdout.strip())


async def render_opera_mp4(
    project_path: Path,
    output_mp4: Path,
    fps: int = 30,
    width: int = 1920,
    height: int = 1080,
    audio_override: Optional[Path] = None,
    bgm_override: Optional[Path] = None,
    duration_override: Optional[float] = None,
    crf: int = 18,
) -> dict:
    project = json.loads(project_path.read_text(encoding="utf-8"))
    base_dir = project_path.parent

    # 1) 음성 파일 처리 (raw_audio가 있으면 자동 컷편집 + 자막 생성, edited_audio가 있으면 바로 사용)
    final_audio: Optional[Path] = audio_override
    srt_path: Optional[Path] = None

    if not final_audio and project.get("raw_audio"):
        from voice_editor import process_voice

        raw_aud = (base_dir / project["raw_audio"]).resolve()
        bgm_aud = bgm_override or ((base_dir / project["bgm"]).resolve() if project.get("bgm") else None)
        script_f = (base_dir / project["voice_script"]).resolve() if project.get("voice_script") else None
        voice_out_dir = output_mp4.parent / (output_mp4.stem + "_voice")
        rep = process_voice(
            input_audio=raw_aud,
            out_dir=voice_out_dir,
            script_path=script_f,
            bgm_path=bgm_aud,
            model_size=project.get("whisper_model", "base"),
        )
        final_audio = Path(rep["outputs"]["edited_audio"])
        srt_path = Path(rep["outputs"]["srt"])
        # 편집된 타임라인 자막/립싱크 엔벨로프를 project에 자동 주입
        project["auto_voice_timeline"] = rep["timeline"]
        project["master_envelope"] = rep["envelope"]
        project["envelope_rate"] = rep["envelope_rate"]
    elif not final_audio and project.get("audio"):
        cand = (base_dir / project["audio"]).resolve()
        if cand.exists():
            final_audio = cand

    if final_audio and final_audio.exists() and "master_envelope" not in project:
        from voice_editor import decode_to_mono_wav, load_wav_samples, compute_envelope
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            wtmp = Path(td) / "a.wav"
            decode_to_mono_wav(final_audio, wtmp, sr=44100)
            samps, sr = load_wav_samples(wtmp)
            project["master_envelope"] = compute_envelope(samps, sr, rate=100)
            project["envelope_rate"] = 100

    # 총 길이 산출
    dur = duration_override or float(project.get("duration") or 0)
    if final_audio and final_audio.exists():
        adur = get_audio_duration(final_audio)
        dur = max(dur, adur) if not duration_override else duration_override
    if dur <= 0:
        dur = 12.0
    project["duration"] = dur

    total_frames = max(1, int(math.ceil(dur * fps)))
    output_mp4.parent.mkdir(parents=True, exist_ok=True)

    srv, port = start_ephemeral_server()
    stage_url = f"http://127.0.0.1:{port}/%EB%AC%B4%EB%8C%80%20%EA%B0%90%EB%8F%85.html?headless=1"

    t_start = time.time()
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                executable_path="/usr/bin/google-chrome",
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--no-zygote",
                ],
            )
            page = await browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=1)
            # 외부 구글 폰트 네트워크 지연 차단 (시스템/Noto CJK 한글 폰트 즉시 사용)
            import re as _re
            await page.route(_re.compile(r"https?://.*fonts\.(googleapis|gstatic)\.com.*"), lambda route: route.abort())
            await page.goto(stage_url, wait_until="domcontentloaded")
            await page.wait_for_function("window.OperaDirector && window.OperaDirector.ready === true", timeout=15000)

            await page.evaluate("async (proj) => { await window.OperaDirector.loadProject(proj); }", project)

            # FFmpeg 프로세스 시작 (JPEG 파이프 입력 → H.264 MP4)
            ff_cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "image2pipe", "-vcodec", "mjpeg", "-framerate", str(fps), "-i", "-",
            ]
            if final_audio and final_audio.exists():
                ff_cmd += ["-i", str(final_audio)]
            ff_cmd += [
                "-c:v", "libx264", "-preset", "fast", "-crf", str(crf),
                "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            ]
            if final_audio and final_audio.exists():
                ff_cmd += ["-c:a", "aac", "-b:a", "192k"]
            ff_cmd.append(str(output_mp4))

            proc = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE)
            assert proc.stdin is not None

            # 배치 단위로 프레임을 렌더링하여 IPC 왕복 오버헤드 최소화
            batch_size = 15
            for f0 in range(0, total_frames, batch_size):
                f1 = min(total_frames, f0 + batch_size)
                times = [round(fi / fps, 5) for fi in range(f0, f1)]
                frames_b64 = await page.evaluate(
                    """(times) => {
                        const out = [];
                        for (const t of times) {
                            out.push(window.OperaDirector.renderFrameJPEG(t, 0.94));
                        }
                        return out;
                    }""",
                    times,
                )
                for b64_uri in frames_b64:
                    _, b64_data = b64_uri.split(",", 1)
                    proc.stdin.write(base64.b64decode(b64_data))

                if f1 % (fps * 2) == 0 or f1 == total_frames:
                    elapsed = time.time() - t_start
                    pct = f1 / total_frames * 100
                    print(f"  [렌더링] {f1}/{total_frames} 프레임 ({pct:.1f}%) — 경과 {elapsed:.1f}s")

            proc.stdin.close()
            ret = proc.wait()
            if ret != 0:
                raise RuntimeError(f"FFmpeg exited with status {ret}")

            await browser.close()
    finally:
        srv.shutdown()

    elapsed_total = round(time.time() - t_start, 2)
    return {
        "output_mp4": str(output_mp4),
        "srt": str(srt_path) if srt_path else None,
        "duration_sec": round(dur, 2),
        "fps": fps,
        "total_frames": total_frames,
        "render_time_sec": elapsed_total,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="PuppetMaker 멀티 캐릭터 오페라 MP4 렌더러")
    ap.add_argument("project", type=Path, help="오페라 프로젝트 파일 (.opera.json)")
    ap.add_argument("-o", "--output", type=Path, default=Path("output/opera.mp4"), help="출력 MP4 경로")
    ap.add_argument("--fps", type=int, default=30, help="초당 프레임 수 (기본: 30)")
    ap.add_argument("--audio", type=Path, help="선택: 마스터 오디오 파일 직접 지정")
    ap.add_argument("--bgm", type=Path, help="선택: BGM 오디오 파일 직접 지정")
    ap.add_argument("--duration", type=float, help="선택: 렌더링 길이(초) 강제 지정")
    ap.add_argument("--crf", type=int, default=18, help="화질 CRF (낮을수록 고화질, 기본 18)")
    args = ap.parse_args()

    info = asyncio.run(
        render_opera_mp4(
            project_path=args.project.resolve(),
            output_mp4=args.output.resolve(),
            fps=args.fps,
            audio_override=args.audio.resolve() if args.audio else None,
            bgm_override=args.bgm.resolve() if args.bgm else None,
            duration_override=args.duration,
            crf=args.crf,
        )
    )
    print(
        f"✅ 오페라 영상 렌더링 완료: {info['output_mp4']} "
        f"({info['duration_sec']}초, {info['total_frames']}프레임 @ {info['fps']}fps, 소요 {info['render_time_sec']}s)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
