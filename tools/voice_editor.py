#!/usr/bin/env python3
"""
PuppetMaker Opera Voice Auto-Editor & Subtitle Generator (tools/voice_editor.py)
================================================================================
목소리 녹음 파일에서:
1) 무음/늘어지는 숨 고르기 자동 압축 (자연스러운 호흡 간격 유지 + 코사인 크로스페이드로 틱 노이즈 방지)
2) 절은 부분(실수·더듬음·재녹음 반복 문장·"아 다시/잠깐만" 등) 자동 감지 및 삭제 (마지막 성공 테이크 보존)
3) 대본(--script) 제공 시 대본 기준 강제 정렬 + 오페라 고유명사(도니제티, 둘카마라, 네모리노 등) 무오타 자막 보정
4) 방송 표준 음량 정규화(-16 LUFS) 및 배경음악(--bgm) 자동 덕킹(대사 중 BGM 볼륨 자동 감소)
5) 결과물: 편집된 오디오(.wav/.mp3) + 유튜브/영상용 자막(.srt) + 퍼펫메이커 립싱크/대사 큐(.json)
"""

from __future__ import annotations

import argparse
import difflib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import wave
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np


# 한국어 녹음 시 자주 나오는 실수/재녹음 중단 마커
ABORT_PATTERNS = [
    r"(?:아+|어+|음+|에이)\s*(?:다시|잠깐|잠시만|잘못|틀렸)",
    r"다시\s*(?:할게|할게요|갈게|갈게요|읽을게|해볼게)",
    r"잠깐만(?:요)?$",
    r"(?:아이구|아이고|어우|헐)\s*(?:다시|잠깐)?$",
    r"컷\s*컷",
]
ABORT_RE = re.compile("|".join(ABORT_PATTERNS))

FILLER_ONLY_RE = re.compile(r"^[음어아그저에흠]+[.…?!~]*$")


@dataclass
class Utterance:
    idx: int
    start: float
    end: float
    text: str
    speaker: str = ""
    keep: bool = True
    drop_reason: str = ""
    matched_script_idx: Optional[int] = None


def norm_ko(s: str) -> str:
    """비교용 정규화: 공백·문장부호 제거 및 숫자/한글 통일."""
    s = s.lower().strip()
    s = re.sub(r"[^\w가-힣]", "", s)
    return s


def similarity(a: str, b: str) -> float:
    na, nb = norm_ko(a), norm_ko(b)
    if not na or not nb:
        return 0.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def is_prefix_retake(short_txt: str, long_txt: str) -> bool:
    """앞 문장이 뒷 문장을 읽다가 말문이 막혀 끊긴(절은) 접두사인지 판별."""
    ns, nl = norm_ko(short_txt), norm_ko(long_txt)
    if len(ns) < 2 or len(nl) <= len(ns):
        return False
    prefix = nl[: len(ns)]
    sim = difflib.SequenceMatcher(None, ns, prefix).ratio()
    if len(ns) <= 4:
        return ns == prefix
    return sim >= 0.72


def decode_to_mono_wav(src_path: Path, dst_wav: Path, sr: int = 44100) -> None:
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src_path),
        "-ac", "1", "-ar", str(sr), "-c:a", "pcm_s16le",
        str(dst_wav),
    ]
    subprocess.run(cmd, check=True)


def load_wav_samples(wav_path: Path) -> Tuple[np.ndarray, int]:
    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate()
        n = wf.getnframes()
        raw = wf.readframes(n)
    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    return samples, sr


def save_wav_samples(wav_path: Path, samples: np.ndarray, sr: int) -> None:
    clipped = np.clip(samples, -1.0, 1.0)
    pcm = (clipped * 32767.0).astype(np.int16)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def transcribe_utterances(
    wav_path: Path,
    model_size: str = "base",
    language: str = "ko",
    split_pause: float = 0.58,
) -> List[Utterance]:
    """faster-whisper 단어 타임스탬프를 기반으로 자연스러운 호흡 단위 발화(Utterance) 리스트 추출."""
    from faster_whisper import WhisperModel

    with tempfile.TemporaryDirectory() as td:
        wav16 = Path(td) / "whisper_16k.wav"
        decode_to_mono_wav(wav_path, wav16, sr=16000)
        audio_16k, _ = load_wav_samples(wav16)

    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segments, _ = model.transcribe(
        audio_16k,
        language=language,
        word_timestamps=True,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 220, "speech_pad_ms": 120},
    )

    words = []
    for seg in segments:
        if seg.words:
            for w in seg.words:
                txt = (w.word or "").strip()
                if txt:
                    words.append((float(w.start), float(w.end), txt))
        else:
            txt = (seg.text or "").strip()
            if txt:
                words.append((float(seg.start), float(seg.end), txt))

    if not words:
        return []

    utterances: List[Utterance] = []
    cur_start = words[0][0]
    cur_end = words[0][1]
    cur_tokens = [words[0][2]]

    for st, en, tok in words[1:]:
        gap = st - cur_end
        prev_txt = " ".join(cur_tokens)
        ends_punct = bool(re.search(r"[.?!…]$", prev_txt))
        if gap >= split_pause or (ends_punct and gap >= 0.18) or (len(norm_ko(prev_txt)) >= 34 and gap >= 0.22):
            utterances.append(
                Utterance(
                    idx=len(utterances),
                    start=round(cur_start, 3),
                    end=round(cur_end, 3),
                    text=re.sub(r"\s+", " ", prev_txt).strip(),
                )
            )
            cur_start = st
            cur_tokens = [tok]
        else:
            cur_tokens.append(tok)
        cur_end = en

    if cur_tokens:
        utterances.append(
            Utterance(
                idx=len(utterances),
                start=round(cur_start, 3),
                end=round(cur_end, 3),
                text=re.sub(r"\s+", " ", " ".join(cur_tokens)).strip(),
            )
        )
    return utterances


def parse_script_lines(script_path: Path) -> List[Tuple[str, str]]:
    """
    대본 파일(.txt 또는 .json)에서 [(speaker, line_text), ...] 추출.
    형식 예:
      둘카마라: 싸다 싸! 기적의 물약!
      해설: 마을 광장에 약장수가 나타났습니다.
      또는 화자 없는 일반 문장 줄.
    """
    raw = script_path.read_text(encoding="utf-8").strip()
    if script_path.suffix.lower() == ".json":
        data = json.loads(raw)
        lines = []
        for item in data.get("dialogue", data if isinstance(data, list) else []):
            if isinstance(item, dict) and item.get("text"):
                lines.append((str(item.get("speaker", "")), str(item["text"]).strip()))
            elif isinstance(item, str) and item.strip():
                lines.append(("", item.strip()))
        return lines

    out: List[Tuple[str, str]] = []
    for ln in raw.splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^([가-힣A-Za-z0-9_]{1,12})\s*[:：]\s*(.+)$", s)
        if m:
            out.append((m.group(1).strip(), m.group(2).strip()))
        else:
            out.append(("", s))
    return out


def detect_retakes(
    utterances: List[Utterance],
    script_lines: Optional[List[Tuple[str, str]]] = None,
    lookahead: int = 3,
    dup_threshold: float = 0.60,
) -> List[Utterance]:
    """
    절은 부분(재녹음·실수·중단 마커·반복 테이크) 자동 감지.
    마지막에 성공적으로 읽은 클린 테이크만 keep=True로 유지합니다.
    """
    n = len(utterances)
    # 1) 명시적 중단/실수 마커 ("아 다시", "잠깐만" 등) 및 단독 추임새 노이즈 제거
    for i, u in enumerate(utterances):
        dur = u.end - u.start
        if ABORT_RE.search(u.text):
            u.keep = False
            u.drop_reason = "abort_marker(재녹음 중단 멘트)"
            # 직전 발화가 짧은 미완성 조각이거나 1.2초 이내에 바로 중단 멘트가 나왔다면 직전 발화도 실수 테이크로 처리
            if i > 0 and utterances[i - 1].keep and (u.start - utterances[i - 1].end) < 1.3:
                # 단, 직전 발화 뒤에 재시도 발화가 이어지는 경우 특히 확실
                if i + 1 < n and (
                    similarity(utterances[i - 1].text, utterances[i + 1].text) >= 0.42
                    or is_prefix_retake(utterances[i - 1].text, utterances[i + 1].text)
                    or len(norm_ko(utterances[i - 1].text)) < 14
                ):
                    utterances[i - 1].keep = False
                    utterances[i - 1].drop_reason = "aborted_take(직후 다시 녹음 선언)"
            # 같은 세그먼트 안에 "싸다 싸 기적의... 아 다시" 처럼 붙어있던 경우는 이미 u 전체가 제거됨
        elif FILLER_ONLY_RE.match(norm_ko(u.text)) and dur < 0.55:
            u.keep = False
            u.drop_reason = "filler_noise(짧은 추임새/숨소리)"

    # 2) 접두사 절음(말하다 끊고 다시 읽음) & 문장 반복 재녹음 감지 (뒤쪽 성공 테이크 우선)
    for i in range(n):
        u = utterances[i]
        if not u.keep:
            continue
        # "아 다시"가 한 발화 끝에 붙지 않고 앞부분만 읽다 말았을 때 뒤 lookahead 발화와 비교
        checked = 0
        for j in range(i + 1, n):
            cand = utterances[j]
            if not cand.keep:
                continue
            checked += 1
            if checked > lookahead or (cand.start - u.end) > 18.0:
                break
            sim = similarity(u.text, cand.text)
            if is_prefix_retake(u.text, cand.text):
                u.keep = False
                u.drop_reason = f"false_start(절은 앞부분 → #{cand.idx} 테이크로 대체)"
                break
            if sim >= dup_threshold and len(norm_ko(u.text)) >= 4:
                u.keep = False
                u.drop_reason = f"retake_duplicate(유사도 {sim:.2f} → #{cand.idx} 마지막 테이크 채택)"
                break

    # 3) 대본(script_lines)이 제공된 경우:
    #    (a) 쉼표·호흡 때문에 한 문장이 여러 조각으로 나뉜 클린 테이크를 하나로 병합하고,
    #    (b) 같은 대본 줄을 실제로 다시 읽은(재시작) 이전 실패 테이크는 삭제하여 마지막 완성 테이크만 채택
    if script_lines:
        def best_script_match(txt: str, center_si: int) -> Tuple[Optional[int], float]:
            b_i, b_s = None, 0.0
            lo = max(0, center_si - 2)
            hi = min(len(script_lines), center_si + 5)
            nt = norm_ko(txt)
            for si in range(lo, hi):
                _, stxt = script_lines[si]
                ns = norm_ko(stxt)
                sim = similarity(txt, stxt)
                if nt and len(nt) >= 2 and nt in ns:
                    # 대본 문장의 일부 구절(절)인 경우 부분 매칭 보너스
                    sim = max(sim, 0.50 + 0.45 * (len(nt) / max(1, len(ns))))
                if is_prefix_retake(txt, stxt):
                    sim = max(sim, 0.58)
                if sim > b_s:
                    b_s, b_i = sim, si
            return b_i, b_s

        # (a) 연속된 keep=True 발화 조각이 같은 대본 문장의 앞절+뒷절(이어 읽기)인 경우 반복 병합
        changed = True
        while changed:
            changed = False
            merged_utts: List[Utterance] = []
            s_cursor = 0
            for u in utterances:
                if not u.keep:
                    merged_utts.append(u)
                    continue
                prev_kept = next((x for x in reversed(merged_utts) if x.keep), None)
                if prev_kept is not None and (u.start - prev_kept.end) <= 1.75:
                    np_prev = norm_ko(prev_kept.text)
                    np_cur = norm_ko(u.text)
                    restarts = (
                        is_prefix_retake(prev_kept.text, u.text)
                        or is_prefix_retake(u.text, prev_kept.text)
                        or (len(np_cur) >= 3 and np_prev.startswith(np_cur[:3]))
                    )
                    if not restarts:
                        comb_txt = f"{prev_kept.text} {u.text}".strip()
                        si_prev, _ = best_script_match(prev_kept.text, s_cursor)
                        si_cur, _ = best_script_match(u.text, s_cursor)
                        si_comb, _ = best_script_match(comb_txt, s_cursor)
                        target_si = si_comb if si_comb is not None else (si_cur if si_cur is not None else si_prev)
                        if target_si is not None:
                            _, stxt = script_lines[target_si]
                            sim_prev_raw = similarity(prev_kept.text, stxt)
                            sim_cur_raw = similarity(u.text, stxt)
                            sim_comb_raw = similarity(comb_txt, stxt)
                            # 앞 조각이 이미 이전 대본 줄의 완성 문장인지 확인
                            prev_complete_other = False
                            if si_prev is not None and si_prev != target_si:
                                if similarity(prev_kept.text, script_lines[si_prev][1]) >= 0.68:
                                    prev_complete_other = True
                            # 합쳤을 때 유사도가 상승하거나, 짧은 호칭(예: "네모리노," -> STT "내 머리노")이 본문 바로 앞에 붙은 경우 병합
                            short_vocative = (
                                not prev_complete_other
                                and len(np_prev) <= 7
                                and (u.start - prev_kept.end) <= 1.75
                                and sim_comb_raw >= sim_cur_raw - 0.08
                            )
                            if (not prev_complete_other and sim_comb_raw > max(sim_prev_raw, sim_cur_raw) + 0.01) or short_vocative:
                                prev_kept.end = u.end
                                prev_kept.text = comb_txt
                                s_cursor = max(s_cursor, target_si)
                                changed = True
                                continue
                merged_utts.append(u)
            utterances = merged_utts

        # (a-2) 병합 후 다시 한번 접두사 리테이크 체크 ("박사님, 아디나의 마음을" vs "박사님! 아디나의 마음을 얻을...")
        kept_list = [u for u in utterances if u.keep]
        for ki in range(len(kept_list) - 1):
            u_a, u_b = kept_list[ki], kept_list[ki + 1]
            if (u_b.start - u_a.end) <= 18.0 and (
                is_prefix_retake(u_a.text, u_b.text) or similarity(u_a.text, u_b.text) >= dup_threshold
            ):
                u_a.keep = False
                u_a.drop_reason = f"false_start(절은 미완성 테이크 → #{u_b.idx} 완성 테이크로 대체)"

        # (b) 각 완성 테이크를 대본 줄에 매칭하고, 같은 대본 줄을 여러 번 읽었으면 마지막 완성 테이크만 채택
        s_cursor = 0
        for u in [x for x in utterances if x.keep]:
            best_idx, best_sim = best_script_match(u.text, s_cursor)
            if best_idx is not None and best_sim >= 0.45:
                u.matched_script_idx = best_idx
                s_cursor = max(s_cursor, best_idx)

        by_script: dict[int, List[Utterance]] = {}
        for u in utterances:
            if u.keep and u.matched_script_idx is not None:
                by_script.setdefault(u.matched_script_idx, []).append(u)

        for si, group in by_script.items():
            spk, stxt = script_lines[si]
            if len(group) > 1:
                winner = max(
                    enumerate(group),
                    key=lambda pair: (round(similarity(pair[1].text, stxt), 2), pair[0]),
                )[1]
                for g in group:
                    if g is not winner:
                        g.keep = False
                        g.drop_reason = f"script_retake(대본 #{si+1} 재녹음 → #{winner.idx} 채택)"
                winner.speaker = spk
                winner.text = stxt
            else:
                group[0].speaker = spk
                if similarity(group[0].text, stxt) >= 0.45:
                    group[0].text = stxt

    for idx_i, u in enumerate(utterances):
        u.idx = idx_i
    return utterances


def assemble_clean_audio(
    samples: np.ndarray,
    sr: int,
    utterances: List[Utterance],
    pad_before: float = 0.07,
    pad_after: float = 0.11,
    pause_between: float = 0.30,
    lead_in: float = 0.20,
    tail_out: float = 0.35,
) -> Tuple[np.ndarray, List[dict]]:
    """
    채택된(keep=True) 발화 구간만 자연스러운 호흡 패딩과 20ms 코사인 크로스페이드로 이어 붙이고,
    편집 후 새로운 타임라인(자막/립싱크 큐)을 반환합니다.
    """
    total_len = len(samples)
    fade_n = max(1, int(0.02 * sr))
    fade_in = 0.5 * (1.0 - np.cos(np.linspace(0, math.pi, fade_n, dtype=np.float32)))
    fade_out = fade_in[::-1]

    chunks: List[np.ndarray] = [np.zeros(int(lead_in * sr), dtype=np.float32)]
    cursor_samples = len(chunks[0])
    timeline: List[dict] = []

    kept = [u for u in utterances if u.keep]
    for k, u in enumerate(kept):
        # 인접 발화와 겹치지 않도록 패딩 범위 제한
        prev_end = utterances[u.idx - 1].end if u.idx > 0 else 0.0
        next_start = utterances[u.idx + 1].start if u.idx + 1 < len(utterances) else (total_len / sr)
        s_sec = max(0.0, max(prev_end + 0.01, u.start - pad_before) if u.idx > 0 else u.start - pad_before)
        e_sec = min(total_len / sr, min(next_start - 0.01, u.end + pad_after) if u.idx + 1 < len(utterances) else u.end + pad_after)
        if e_sec <= s_sec:
            s_sec, e_sec = max(0.0, u.start), min(total_len / sr, u.end)

        i0 = max(0, int(s_sec * sr))
        i1 = min(total_len, int(e_sec * sr))
        seg = samples[i0:i1].copy()
        if len(seg) >= fade_n * 2:
            seg[:fade_n] *= fade_in
            seg[-fade_n:] *= fade_out

        new_start = cursor_samples / sr
        chunks.append(seg)
        cursor_samples += len(seg)
        new_end = cursor_samples / sr

        timeline.append({
            "index": k + 1,
            "start": round(new_start, 3),
            "end": round(new_end, 3),
            "speaker": u.speaker,
            "text": u.text,
            "orig_start": u.start,
            "orig_end": u.end,
        })

        if k + 1 < len(kept):
            pause_s = pause_between
            if re.search(r"[.?!]$", u.text):
                pause_s = pause_between + 0.10
            gap_arr = np.zeros(int(pause_s * sr), dtype=np.float32)
            chunks.append(gap_arr)
            cursor_samples += len(gap_arr)

    chunks.append(np.zeros(int(tail_out * sr), dtype=np.float32))
    out = np.concatenate(chunks) if chunks else np.zeros(sr, dtype=np.float32)
    return out, timeline


def compute_envelope(samples: np.ndarray, sr: int, rate: int = 100) -> List[float]:
    """PuppetMaker 100Hz 립싱크 엔벨로프 계산 (인형 공방.html의 envAt 호환)."""
    hop = max(1, round(sr / rate))
    n = math.ceil(len(samples) / hop)
    env = np.zeros(n, dtype=np.float32)
    for i in range(n):
        a = i * hop
        b = min(len(samples), a + hop * 2)
        if b > a:
            seg = samples[a:b]
            env[i] = float(np.sqrt(np.mean(seg * seg)))
    for i in range(1, n):
        if env[i - 1] * 0.82 > env[i]:
            env[i] = env[i - 1] * 0.82
    return [round(float(x), 4) for x in env]


def master_and_mix_audio(
    clean_wav: Path,
    out_audio: Path,
    bgm_path: Optional[Path] = None,
    bgm_vol: float = 0.22,
    duck_ratio: float = 4.5,
) -> None:
    """방송용 음량 정규화(-16 LUFS) 및 선택적 오페라 BGM 자동 덕킹 믹싱."""
    out_audio.parent.mkdir(parents=True, exist_ok=True)
    voice_filter = "highpass=f=75,loudnorm=I=-16:TP=-1.5:LRA=11"
    if bgm_path and bgm_path.exists():
        # 음성 트랙이 나올 때 BGM을 부드럽게 줄여주는 sidechaincompress 덕킹
        fc = (
            f"[0:a]{voice_filter},asplit=2[v_main][v_sc];"
            f"[1:a]aloop=loop=-1:size=2e+09,volume={bgm_vol}[bgm_raw];"
            f"[bgm_raw][v_sc]sidechaincompress=threshold=0.025:ratio={duck_ratio}:attack=45:release=420[bgm_duck];"
            f"[v_main][bgm_duck]amix=inputs=2:duration=first:dropout_transition=2[aout]"
        )
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(clean_wav), "-i", str(bgm_path),
            "-filter_complex", fc, "-map", "[aout]",
            str(out_audio),
        ]
    else:
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(clean_wav),
            "-af", voice_filter,
            str(out_audio),
        ]
    subprocess.run(cmd, check=True)


def fmt_srt_time(sec: float) -> str:
    ms = max(0, int(round(sec * 1000)))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(timeline: List[dict], srt_path: Path) -> None:
    blocks = []
    for item in timeline:
        prefix = f"[{item['speaker']}] " if item.get("speaker") and item["speaker"] != "해설" else ""
        blocks.append(
            f"{item['index']}\n"
            f"{fmt_srt_time(item['start'])} --> {fmt_srt_time(item['end'])}\n"
            f"{prefix}{item['text']}\n"
        )
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    srt_path.write_text("\n".join(blocks), encoding="utf-8")


def build_puppet_script(timeline: List[dict]) -> str:
    """단일 인형 공방.html 대본창에 바로 붙여넣을 수 있는 타임코드 대본 생성."""
    lines = ["# 자동 편집 음성 기준 동기화 대본 (시간  명령)"]
    for item in timeline:
        t0 = item["start"]
        t1 = item["end"]
        spk = item.get("speaker") or ""
        txt = item["text"]
        lines.append(f"{t0:.2f}  speak on")
        if spk and spk != "해설":
            lines.append(f"{t0:.2f}  speaker {spk} {txt}")
        else:
            lines.append(f"{t0:.2f}  caption {txt}")
        lines.append(f"{t1:.2f}  speak off")
    if timeline:
        end_t = timeline[-1]["end"] + 0.25
        lines.append(f"{end_t:.2f}  caption")
    return "\n".join(lines) + "\n"


def process_voice(
    input_audio: Path,
    out_dir: Path,
    script_path: Optional[Path] = None,
    bgm_path: Optional[Path] = None,
    model_size: str = "base",
    language: str = "ko",
    pause_between: float = 0.30,
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = input_audio.stem

    with tempfile.TemporaryDirectory() as td:
        raw_wav = Path(td) / "raw_mono.wav"
        clean_raw_wav = Path(td) / "clean_raw.wav"
        decode_to_mono_wav(input_audio, raw_wav, sr=44100)

        utterances = transcribe_utterances(raw_wav, model_size=model_size, language=language)
        script_lines = parse_script_lines(script_path) if script_path and script_path.exists() else None
        utterances = detect_retakes(utterances, script_lines=script_lines)

        samples, sr = load_wav_samples(raw_wav)
        orig_dur = round(len(samples) / sr, 3)

        clean_samples, timeline = assemble_clean_audio(
            samples, sr, utterances, pause_between=pause_between
        )
        save_wav_samples(clean_raw_wav, clean_samples, sr)

        clean_voice_only = out_dir / f"{stem}.voice_clean.wav"
        master_and_mix_audio(clean_raw_wav, clean_voice_only, bgm_path=None)
        voice_norm_samples, sr2 = load_wav_samples(clean_voice_only)
        envelope = compute_envelope(voice_norm_samples, sr2, rate=100)

        final_audio = out_dir / f"{stem}.edited.mp3"
        master_and_mix_audio(clean_raw_wav, final_audio, bgm_path=bgm_path)

    srt_path = out_dir / f"{stem}.srt"
    write_srt(timeline, srt_path)

    puppet_script = build_puppet_script(timeline)
    script_out = out_dir / f"{stem}.puppet.txt"
    script_out.write_text(puppet_script, encoding="utf-8")

    removed = [asdict(u) for u in utterances if not u.keep]
    report = {
        "input": str(input_audio),
        "orig_duration_sec": orig_dur,
        "edited_duration_sec": round(len(clean_samples) / sr, 3),
        "kept_count": sum(1 for u in utterances if u.keep),
        "removed_retake_count": len(removed),
        "removed_retakes": removed,
        "timeline": timeline,
        "outputs": {
            "edited_audio": str(final_audio),
            "clean_voice_wav": str(clean_voice_only),
            "srt": str(srt_path),
            "puppet_script": str(script_out),
        },
        "envelope_rate": 100,
        "envelope": envelope,
    }
    cues_path = out_dir / f"{stem}.cues.json"
    cues_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> int:
    p = argparse.ArgumentParser(description="PuppetMaker 목소리 자동편집(절은 부분 삭제) & 자막 생성기")
    p.add_argument("input", type=Path, help="원본 녹음 파일 (mp3, wav, m4a 등)")
    p.add_argument("-o", "--out-dir", type=Path, default=Path("output/audio"), help="결과 저장 폴더")
    p.add_argument("--script", type=Path, help="선택: 원래 읽으려던 대본 파일(.txt/.json) — 절은 테이크 정밀 제거 및 오페라 용어 무오타 자막 보정")
    p.add_argument("--bgm", type=Path, help="선택: 배경 오페라 음악 파일 — 대사 구간 자동 볼륨 덕킹 믹싱")
    p.add_argument("--model", default="base", help="Whisper 모델 크기 (tiny, base, small, medium)")
    p.add_argument("--lang", default="ko", help="음성 언어 코드 (기본: ko)")
    p.add_argument("--pause", type=float, default=0.30, help="문장 사이 호흡 간격(초, 기본 0.30)")
    args = p.parse_args()

    rep = process_voice(
        input_audio=args.input,
        out_dir=args.out_dir,
        script_path=args.script,
        bgm_path=args.bgm,
        model_size=args.model,
        language=args.lang,
        pause_between=args.pause,
    )
    print(
        f"[완료] 원본 {rep['orig_duration_sec']}s -> 편집 {rep['edited_duration_sec']}s "
        f"(채택 {rep['kept_count']}문장, 절은 부분/무음 {rep['removed_retake_count']}곳 자동 삭제)"
    )
    for r in rep["removed_retakes"]:
        print(f"  - [삭제됨 {r['start']:.2f}~{r['end']:.2f}s] {r['text']!r} ({r['drop_reason']})")
    print(f"  * 오디오: {rep['outputs']['edited_audio']}")
    print(f"  * 자막(SRT): {rep['outputs']['srt']}")
    print(f"  * 퍼펫 대본: {rep['outputs']['puppet_script']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
