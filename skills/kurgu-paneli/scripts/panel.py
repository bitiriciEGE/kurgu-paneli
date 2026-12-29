from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import math
import mimetypes
import os
import re
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
import wave
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_JOBS_DIR = Path(os.environ.get("KURGU_PANELI_ISLER") or Path.home() / "Kurgu Paneli")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4777
MAX_POST_BYTES = 262_144
MIN_CLIP_MS = 80
DIFF_MIN_MS = 40
MIN_SUB_MS = 200
MIN_EFFECT_DB = -30.0
MAX_EFFECT_DB = 12.0
ITEM_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,40}\Z")

ADIMLAR: list[tuple[str, str]] = [
    ("dinle", "Dinleniyor"),
    ("kes", "Kesiliyor"),
    ("planla", "Planlanıyor"),
    ("sahneler", "Sahneler"),
    ("render", "Video çıkıyor"),
    ("kontrol", "Kontrol"),
    ("bitti", "Bitti"),
]
ADIM_MAP: dict[str, str] = dict(ADIMLAR)

AUDIO_FALLBACKS: tuple[str, ...] = (
    "ham48.wav",
    "ham.wav",
    "kayit_studyo.wav",
    "kayit.wav",
)

AUDIO_MIME_MAP: dict[str, str] = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".flac": "audio/flac",
}

IMAGE_MIME_MAP: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}

SENTENCE_ENDINGS: tuple[str, ...] = (".", "?", "!", "…")
TRAILING_QUOTES = "\"'»”’)]}"

_WRITE_LOCK = threading.Lock()


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def iso_from_mtime(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def format_baslik(ad: str) -> str:
    s = re.sub(r"^\d{4}-\d{2}_", "", ad)
    s = s.replace("_", " ").replace("-", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s or ad


def format_sn_tr(ms: int) -> str:
    sn = max(0, ms) / 1000.0
    return f"{sn:.1f}".replace(".", ",") + " sn"


def format_span_tr(bas_ms: int, son_ms: int) -> str:
    a = f"{max(0, bas_ms) / 1000.0:.2f}".replace(".", ",")
    b = f"{max(0, son_ms) / 1000.0:.2f}".replace(".", ",")
    return f"{a}–{b}"


def merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    ordered = sorted((int(a), int(b)) for a, b in intervals if int(b) > int(a))
    if not ordered:
        return []
    merged: list[tuple[int, int]] = [ordered[0]]
    for a, b in ordered[1:]:
        pa, pb = merged[-1]
        if a <= pb:
            merged[-1] = (pa, max(pb, b))
        else:
            merged.append((a, b))
    return merged


def subtract_intervals(
    a_list: list[tuple[int, int]],
    b_list: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    result: list[tuple[int, int]] = []
    b_idx = 0
    n_b = len(b_list)
    for a_start, a_end in a_list:
        cur = a_start
        while b_idx < n_b and b_list[b_idx][1] <= cur:
            b_idx += 1
        j = b_idx
        while j < n_b and b_list[j][0] < a_end:
            bs, be = b_list[j]
            if bs > cur:
                result.append((cur, min(bs, a_end)))
            cur = max(cur, be)
            if cur >= a_end:
                break
            j += 1
        if cur < a_end:
            result.append((cur, a_end))
    return result


def compute_temel_hash(kept: list[tuple[int, int]] | list[list[int]]) -> str:
    canonical = json.dumps([[int(a), int(b)] for a, b in kept], separators=(",", ":"))
    return hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:12]


def edit_to_source_ms(
    edit_ms: int,
    kept: list[tuple[int, int]],
    *,
    is_end: bool = False,
) -> int:
    if not kept:
        return max(0, edit_ms)
    if edit_ms <= 0:
        return kept[0][0]
    acc = 0
    for s_start, s_end in kept:
        dur = s_end - s_start
        if dur <= 0:
            continue
        next_acc = acc + dur
        if is_end:
            if edit_ms <= next_acc:
                return s_start + (edit_ms - acc)
        else:
            if edit_ms < next_acc:
                return s_start + (edit_ms - acc)
        acc = next_acc
    return kept[-1][1]


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _is_valid_item_id(val: Any) -> bool:
    return isinstance(val, str) and ITEM_ID_RE.match(val) is not None


def _clean_db(val: float) -> int | float:
    rounded = round(float(val), 2)
    if abs(rounded) < 1e-6:
        return 0
    if abs(rounded - round(rounded)) < 1e-6:
        return int(round(rounded))
    return rounded


def format_db_tr(val: float) -> str:
    rounded = round(float(val), 1)
    if abs(rounded) < 0.05:
        return "0 dB"
    sign = "+" if rounded > 0 else "−"
    mag = abs(rounded)
    if abs(mag - round(mag)) < 0.05:
        num_str = str(int(round(mag)))
    else:
        num_str = f"{mag:.1f}".replace(".", ",")
    return f"{sign}{num_str} dB"


def _resolve_work_relpath(
    job_dir: Path,
    raw_dosya: Any,
    allowed_exts: set[str],
) -> Path | None:
    if not isinstance(raw_dosya, str):
        return None
    dosya = raw_dosya.strip()
    if not dosya or "\x00" in dosya or dosya.startswith(("/", "\\")):
        return None
    rel = Path(dosya)
    if rel.is_absolute() or rel.anchor:
        return None
    work_dir = job_dir / "work"
    try:
        work_resolved = work_dir.resolve()
        candidate = (work_dir / rel).resolve()
        candidate.relative_to(work_resolved)
    except (OSError, ValueError):
        return None
    if candidate == work_resolved:
        return None
    if candidate.suffix.lower() not in allowed_exts:
        return None
    return candidate


def measure_wav_duration_ms(path: Path) -> int | None:
    """WAV süresini milisaniye ölçer; Python wave okuyamazsa RIFF fmt/data parçalarından hesaplar."""
    try:
        with wave.open(str(path), "rb") as w:
            fr = w.getframerate()
            if fr > 0:
                return max(0, int(round(w.getnframes() * 1000.0 / fr)))
    except (wave.Error, EOFError, OSError, ZeroDivisionError):
        pass

    try:
        file_size = path.stat().st_size
        if file_size < 12:
            return None
        with path.open("rb") as f:
            header = f.read(12)
            if len(header) < 12 or header[:4] != b"RIFF" or header[8:12] != b"WAVE":
                return None
            sample_rate = 0
            byte_rate = 0
            block_align = 0
            data_size: int | None = None
            pos = 12
            while pos + 8 <= file_size:
                f.seek(pos)
                ch_hdr = f.read(8)
                if len(ch_hdr) < 8:
                    break
                ch_id = ch_hdr[:4]
                (ch_size,) = struct.unpack("<I", ch_hdr[4:8])
                data_start = pos + 8
                if ch_id == b"fmt " and ch_size >= 16:
                    fmt_raw = f.read(16)
                    if len(fmt_raw) == 16:
                        _fmt_tag, _nch, sr, br, ba, _bps = struct.unpack("<HHIIHH", fmt_raw)
                        sample_rate = sr
                        byte_rate = br
                        block_align = ba
                elif ch_id == b"data":
                    if ch_size == 0xFFFFFFFF or data_start + ch_size > file_size:
                        data_size = max(0, file_size - data_start)
                    else:
                        data_size = ch_size
                if data_size is not None and (byte_rate > 0 or (sample_rate > 0 and block_align > 0)):
                    break
                pos = data_start + ch_size + (ch_size & 1)
            if data_size is None:
                return None
            if sample_rate > 0 and block_align > 0:
                frames = data_size / block_align
                return max(0, int(round(frames * 1000.0 / sample_rate)))
            if byte_rate > 0:
                return max(0, int(round(data_size * 1000.0 / byte_rate)))
            return None
    except (OSError, struct.error, ZeroDivisionError):
        return None


def validate_kalan(
    raw_kalan: Any,
    kaynak_ms: int,
) -> tuple[list[tuple[int, int]] | None, str | None]:
    if not isinstance(raw_kalan, list):
        return None, "Kalan listesi dizi olmalı."
    parsed: list[tuple[int, int]] = []
    prev_end: int | None = None
    for item in raw_kalan:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            return None, "Her aralık [baş, son] çifti olmalı."
        bas, son = item[0], item[1]
        if not (_is_strict_int(bas) and _is_strict_int(son)):
            return None, "Aralık sınırları tam sayı olmalı."
        if son <= bas:
            return None, "Aralık başı sonundan küçük olmalı."
        if bas < 0 or son > kaynak_ms:
            return None, "Aralık kaynak kayıt sınırları dışında."
        if son - bas < MIN_CLIP_MS:
            return None, f"En kısa klip {MIN_CLIP_MS} ms olmalı."
        if prev_end is not None and bas < prev_end:
            return None, "Aralıklar artan ve çakışmasız olmalı."
        parsed.append((bas, son))
        prev_end = son
    return parsed, None


def compute_kurgu_ozet(
    base_kept: list[tuple[int, int]],
    new_kalan: list[tuple[int, int]],
    words: list[dict[str, Any]] | None,
) -> list[str]:
    base_m = merge_intervals(base_kept)
    new_m = merge_intervals(new_kalan)
    restored = [
        (a, b) for a, b in subtract_intervals(new_m, base_m) if (b - a) >= DIFF_MIN_MS
    ]
    deleted = [
        (a, b) for a, b in subtract_intervals(base_m, new_m) if (b - a) >= DIFF_MIN_MS
    ]
    words_list = words or []

    def words_snippet(bas_ms: int, son_ms: int) -> str:
        matched: list[str] = []
        for w in words_list:
            mid2 = w["start"] + w["end"]
            if 2 * bas_ms <= mid2 <= 2 * son_ms:
                matched.append(w["text"])
                if len(matched) > 8:
                    break
        if not matched:
            return ""
        if len(matched) > 8:
            return " ".join(matched[:8]) + "…"
        return " ".join(matched)

    lines: list[str] = []
    for a, b in restored:
        span_str = format_span_tr(a, b)
        snippet = words_snippet(a, b)
        if snippet:
            lines.append(f"{span_str} geri alındı: {snippet}")
        else:
            lines.append(f"{span_str} geri alındı")
    for a, b in deleted:
        span_str = format_span_tr(a, b)
        snippet = words_snippet(a, b)
        if snippet:
            lines.append(f"{span_str} silindi: {snippet}")
        else:
            lines.append(f"{span_str} silindi")
    return lines


def read_json_safe(path: Path) -> Any | None:
    try:
        if not path.is_file():
            return None
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return None


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=1) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def is_valid_job_dir(job_dir: Path) -> bool:
    markers = (
        job_dir / "work" / "cut_map.json",
        job_dir / "work" / "word_timestamps.json",
        job_dir / "work" / "hizala" / "word_timestamps.json",
        job_dir / "panel" / "durum.json",
    )
    return any(p.is_file() for p in markers)


def scan_job_dirs(jobs_root: Path) -> dict[str, Path]:
    result: dict[str, Path] = {}
    try:
        if not jobs_root.is_dir():
            return result
        with os.scandir(jobs_root) as it:
            for entry in it:
                try:
                    if not entry.is_dir():
                        continue
                    p = Path(entry.path)
                    if is_valid_job_dir(p):
                        result[entry.name] = p
                except OSError:
                    continue
    except OSError:
        return result
    return result


def resolve_job_dir_http(jobs_root: Path, ad: str) -> Path | None:
    if not ad:
        return None
    jobs = scan_job_dirs(jobs_root)
    return jobs.get(ad)


def resolve_job_dir_cli(jobs_root: Path, job_arg: str) -> Path | None:
    if not job_arg:
        return None
    direct = Path(job_arg)
    if direct.is_dir():
        return direct.resolve()
    jobs = scan_job_dirs(jobs_root)
    if job_arg in jobs:
        return jobs[job_arg]
    if "/" not in job_arg and "\\" not in job_arg and job_arg not in (".", ".."):
        candidate = jobs_root / job_arg
        try:
            if candidate.is_dir() and candidate.resolve().parent == jobs_root.resolve():
                return candidate.resolve()
        except OSError:
            pass
    return None


def compute_job_mtime(job_dir: Path) -> float:
    candidates: list[Path] = [
        job_dir / "work" / "cut_map.json",
        job_dir / "work" / "word_timestamps.json",
        job_dir / "work" / "hizala" / "word_timestamps.json",
        job_dir / "work" / "sahneler.json",
        job_dir / "work" / "storyboard_final.json",
        job_dir / "storyboard_final.json",
        job_dir / "work" / "efektler.json",
        job_dir / "work" / "altyazi.json",
        job_dir / "work" / "taslaklar.json",
        job_dir / "panel" / "durum.json",
        job_dir / "panel" / "mudahale.json",
    ]
    out_dir = job_dir / "out"
    try:
        if out_dir.is_dir():
            with os.scandir(out_dir) as it:
                for entry in it:
                    if entry.is_file() and entry.name.lower().endswith(".mp4"):
                        candidates.append(Path(entry.path))
    except OSError:
        pass

    latest = 0.0
    for p in candidates:
        try:
            st = p.stat()
            if st.st_mtime > latest:
                latest = st.st_mtime
        except OSError:
            continue
    if latest == 0.0:
        try:
            latest = job_dir.stat().st_mtime
        except OSError:
            latest = 0.0
    return latest


def list_job_videos(job_dir: Path) -> list[dict[str, Any]]:
    out_dir = job_dir / "out"
    entries: list[tuple[float, str, dict[str, Any]]] = []
    try:
        if not out_dir.is_dir():
            return []
        with os.scandir(out_dir) as it:
            for entry in it:
                try:
                    if not entry.is_file() or not entry.name.lower().endswith(".mp4"):
                        continue
                    st = entry.stat()
                    entries.append(
                        (
                            st.st_mtime,
                            entry.name,
                            {
                                "ad": entry.name,
                                "degisti": iso_from_mtime(st.st_mtime),
                            },
                        )
                    )
                except OSError:
                    continue
    except OSError:
        return []
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in entries]


def resolve_job_video(job_dir: Path, dosya: str) -> Path | None:
    if not dosya:
        return None
    allowed = {v["ad"] for v in list_job_videos(job_dir)}
    if dosya not in allowed:
        return None
    out_dir = job_dir / "out"
    candidate = out_dir / dosya
    try:
        if candidate.is_file() and candidate.resolve().parent == out_dir.resolve():
            return candidate
    except OSError:
        return None
    return None


def has_output_mp4(job_dir: Path) -> bool:
    return len(list_job_videos(job_dir)) > 0


def parse_cut_map(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None

    kept_raw = data.get("kept")
    cuts_b = data.get("cuts")
    cut_a = data.get("cut")

    is_format_b = (
        isinstance(cuts_b, list)
        or "source_ms" in data
        or "edit_ms" in data
        or (isinstance(kept_raw, list) and len(kept_raw) > 0 and isinstance(kept_raw[0], dict))
    )
    is_format_a = (
        not is_format_b
        and (
            isinstance(cut_a, list)
            or (isinstance(kept_raw, list) and (len(kept_raw) == 0 or isinstance(kept_raw[0], list)))
        )
    )

    if not is_format_a and not is_format_b:
        return None

    kept_ms: list[tuple[int, int]] = []
    cuts_ms: list[tuple[int, int, str]] = []
    source_name = data.get("source") if isinstance(data.get("source"), str) else None

    if is_format_b:
        if isinstance(kept_raw, list):
            for item in kept_raw:
                if not isinstance(item, dict):
                    continue
                src = item.get("source")
                if not isinstance(src, dict):
                    continue
                try:
                    a = int(round(float(src["start"])))
                    b = int(round(float(src["end"])))
                except (KeyError, TypeError, ValueError):
                    continue
                if b > a:
                    kept_ms.append((a, b))
        if isinstance(cuts_b, list):
            for item in cuts_b:
                if not isinstance(item, dict):
                    continue
                src = item.get("source")
                if not isinstance(src, dict):
                    continue
                try:
                    a = int(round(float(src["start"])))
                    b = int(round(float(src["end"])))
                except (KeyError, TypeError, ValueError):
                    continue
                neden = str(item.get("neden", "")) if item.get("neden") is not None else ""
                if b > a:
                    cuts_ms.append((a, b, neden))

        kept_ms.sort()
        cuts_ms.sort(key=lambda x: (x[0], x[1]))

        max_end = 0
        for _, b in kept_ms:
            if b > max_end:
                max_end = b
        for _, b, _ in cuts_ms:
            if b > max_end:
                max_end = b

        try:
            kaynak_ms = int(round(float(data["source_ms"]))) if "source_ms" in data else max_end
        except (TypeError, ValueError):
            kaynak_ms = max_end

        try:
            kurgu_ms = (
                int(round(float(data["edit_ms"])))
                if "edit_ms" in data
                else sum(b - a for a, b in kept_ms)
            )
        except (TypeError, ValueError):
            kurgu_ms = sum(b - a for a, b in kept_ms)
    else:
        if isinstance(kept_raw, list):
            for item in kept_raw:
                if not isinstance(item, (list, tuple)) or len(item) < 2:
                    continue
                try:
                    a = int(round(float(item[0]) * 1000.0))
                    b = int(round(float(item[1]) * 1000.0))
                except (TypeError, ValueError):
                    continue
                if b > a:
                    kept_ms.append((a, b))
        if isinstance(cut_a, list):
            for item in cut_a:
                if not isinstance(item, (list, tuple)) or len(item) < 2:
                    continue
                try:
                    a = int(round(float(item[0]) * 1000.0))
                    b = int(round(float(item[1]) * 1000.0))
                except (TypeError, ValueError):
                    continue
                neden = str(item[2]) if len(item) >= 3 and item[2] is not None else ""
                if b > a:
                    cuts_ms.append((a, b, neden))

        kept_ms.sort()
        cuts_ms.sort(key=lambda x: (x[0], x[1]))

        max_end = 0
        for _, b in kept_ms:
            if b > max_end:
                max_end = b
        for _, b, _ in cuts_ms:
            if b > max_end:
                max_end = b

        kaynak_ms = max_end
        kurgu_ms = sum(b - a for a, b in kept_ms)

    return {
        "source": source_name,
        "kaynak_ms": max(0, kaynak_ms),
        "kurgu_ms": max(0, kurgu_ms),
        "kept": kept_ms,
        "cuts": cuts_ms,
    }


def load_words(job_dir: Path) -> list[dict[str, Any]] | None:
    raw = read_json_safe(job_dir / "work" / "word_timestamps.json")
    if raw is None:
        raw = read_json_safe(job_dir / "work" / "hizala" / "word_timestamps.json")
    if not isinstance(raw, dict):
        return None
    raw_words = raw.get("words")
    if not isinstance(raw_words, list):
        return None

    words: list[dict[str, Any]] = []
    for item in raw_words:
        if not isinstance(item, dict):
            continue
        span = item.get("span")
        if not isinstance(span, dict):
            continue
        text = str(item.get("text", "")).strip()
        if not text:
            continue
        try:
            start = int(round(float(span["start"])))
            end = int(round(float(span["end"])))
        except (KeyError, TypeError, ValueError):
            continue
        words.append({"start": start, "end": end, "text": text})

    words.sort(key=lambda w: (w["start"], w["end"]))
    return words


def load_sahneler(job_dir: Path) -> list[dict[str, Any]] | None:
    raw_sahneler = read_json_safe(job_dir / "work" / "sahneler.json")
    if isinstance(raw_sahneler, list):
        scenes: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_sahneler):
            if not isinstance(item, dict):
                continue
            sid = str(item.get("sahne") or f"sahne_{idx + 1}").strip()
            try:
                bas_ms = int(round(float(item.get("bas", 0)) * 1000.0))
                son_ms = int(round(float(item.get("son", 0)) * 1000.0))
            except (TypeError, ValueError):
                bas_ms, son_ms = 0, 0
            metin = str(item.get("metin", ""))
            scenes.append(
                {
                    "id": sid,
                    "bas_ms": max(0, bas_ms),
                    "son_ms": max(0, son_ms),
                    "metin": metin,
                }
            )
        return scenes

    for sb_path in (
        job_dir / "work" / "storyboard_final.json",
        job_dir / "storyboard_final.json",
    ):
        raw_sb = read_json_safe(sb_path)
        if isinstance(raw_sb, dict) and isinstance(raw_sb.get("scenes"), list):
            scenes = []
            for idx, item in enumerate(raw_sb["scenes"]):
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("id") or f"sahne_{idx + 1}").strip()
                edit = item.get("edit") if isinstance(item.get("edit"), dict) else {}
                try:
                    bas_ms = int(round(float(edit.get("start", 0))))
                    son_ms = int(round(float(edit.get("end", 0))))
                except (TypeError, ValueError):
                    bas_ms, son_ms = 0, 0
                metin = str(item.get("voice", ""))
                scenes.append(
                    {
                        "id": sid,
                        "bas_ms": max(0, bas_ms),
                        "son_ms": max(0, son_ms),
                        "metin": metin,
                    }
                )
            return scenes

    return None


def _sure_uyar(path: Path, kaynak_ms: int) -> bool:
    """Süresi kesim listesine uymayan kayıt başka bir kayıttır; yanlış yeri çalmasın."""
    if not kaynak_ms:
        return True
    dur_ms = measure_wav_duration_ms(path)
    if dur_ms is None:
        return True  # süresi ölçülemeyen biçim
    return abs(dur_ms - kaynak_ms) < 1500


def load_efektler(job_dir: Path) -> tuple[int | float, list[dict[str, Any]]]:
    raw = read_json_safe(job_dir / "work" / "efektler.json")
    if not isinstance(raw, dict):
        return 0, []
    raw_anlatim = raw.get("anlatim_kazanc_db", 0)
    anlatim_db: int | float = _clean_db(float(raw_anlatim)) if _is_finite_number(raw_anlatim) else 0
    raw_list = raw.get("efektler")
    if not isinstance(raw_list, list):
        return anlatim_db, []

    audio_exts = set(AUDIO_MIME_MAP.keys())
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        eid = entry.get("id")
        if not _is_valid_item_id(eid) or eid in seen:
            continue
        resolved = _resolve_work_relpath(job_dir, entry.get("dosya"), audio_exts)
        if resolved is None:
            continue
        raw_kms = entry.get("kaynak_ms")
        if not _is_finite_number(raw_kms) or float(raw_kms) < 0:
            continue
        kaynak_ms = int(round(float(raw_kms)))
        raw_db = entry.get("kazanc_db", 0)
        if not _is_finite_number(raw_db):
            continue
        kazanc_db = _clean_db(max(MIN_EFFECT_DB, min(MAX_EFFECT_DB, float(raw_db))))
        kapali = entry.get("kapali") if isinstance(entry.get("kapali"), bool) else False
        ad_raw = entry.get("ad")
        ad = ad_raw.strip() if isinstance(ad_raw, str) and ad_raw.strip() else eid
        sure_ms = measure_wav_duration_ms(resolved) if resolved.is_file() else 0
        seen.add(eid)
        items.append(
            {
                "id": eid,
                "ad": ad,
                "dosya": str(entry.get("dosya", "")).strip(),
                "path": resolved,
                "sure_ms": sure_ms if sure_ms is not None else 0,
                "kaynak_ms": kaynak_ms,
                "kazanc_db": kazanc_db,
                "kapali": kapali,
            }
        )
    return anlatim_db, items


def load_altyazilar(job_dir: Path) -> list[dict[str, Any]]:
    raw = read_json_safe(job_dir / "work" / "altyazi.json")
    if not isinstance(raw, dict):
        return []
    raw_list = raw.get("satirlar")
    if not isinstance(raw_list, list):
        return []

    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        aid = entry.get("id")
        if not _is_valid_item_id(aid) or aid in seen:
            continue
        raw_bas = entry.get("kaynak_bas_ms")
        raw_son = entry.get("kaynak_son_ms")
        if not (_is_finite_number(raw_bas) and _is_finite_number(raw_son)):
            continue
        bas_ms = int(round(float(raw_bas)))
        son_ms = int(round(float(raw_son)))
        if bas_ms < 0 or son_ms <= bas_ms:
            continue
        raw_metin = entry.get("metin")
        if not isinstance(raw_metin, str):
            continue
        metin = raw_metin.strip()
        if not metin:
            continue
        kapali = entry.get("kapali") if isinstance(entry.get("kapali"), bool) else False
        seen.add(aid)
        items.append(
            {
                "id": aid,
                "kaynak_bas_ms": bas_ms,
                "kaynak_son_ms": son_ms,
                "metin": metin,
                "kapali": kapali,
            }
        )
    return items


def load_taslaklar(job_dir: Path) -> list[dict[str, Any]]:
    raw = read_json_safe(job_dir / "work" / "taslaklar.json")
    if not isinstance(raw, dict):
        return []
    raw_list = raw.get("kareler")
    if not isinstance(raw_list, list):
        return []

    image_exts = set(IMAGE_MIME_MAP.keys())
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        tid = entry.get("id")
        if not _is_valid_item_id(tid) or tid in seen:
            continue
        raw_sahne = entry.get("sahne")
        if not isinstance(raw_sahne, str) or not raw_sahne.strip():
            continue
        resolved = _resolve_work_relpath(job_dir, entry.get("dosya"), image_exts)
        if resolved is None:
            continue
        try:
            st = resolved.stat()
            surum = int(st.st_mtime_ns // 1_000_000)
        except OSError:
            surum = 0
        seen.add(tid)
        items.append(
            {
                "id": tid,
                "sahne": raw_sahne.strip(),
                "dosya": str(entry.get("dosya", "")).strip(),
                "path": resolved,
                "surum": surum,
            }
        )
    return items


def find_audio_file(job_dir: Path, cut_map_source: str | None = None, kaynak_ms: int = 0) -> Path | None:
    work_dir = job_dir / "work"
    if not work_dir.is_dir():
        return None

    candidates: list[str] = ["temiz.wav"]
    if cut_map_source:
        clean_name = Path(cut_map_source).name
        if clean_name == cut_map_source and clean_name not in ("", ".", "..") and clean_name not in candidates:
            candidates.append(clean_name)
    for fallback in AUDIO_FALLBACKS:
        if fallback not in candidates:
            candidates.append(fallback)

    try:
        work_resolved = work_dir.resolve()
    except OSError:
        return None

    for name in candidates:
        p = work_dir / name
        try:
            if p.is_file() and p.resolve().parent == work_resolved and _sure_uyar(p, kaynak_ms):
                return p
        except OSError:
            continue
    return None


def load_mudahale(job_dir: Path) -> dict[str, Any]:
    raw = read_json_safe(job_dir / "panel" / "mudahale.json")
    if not isinstance(raw, dict):
        return {"surum": 0, "maddeler": []}
    try:
        surum = int(raw.get("surum", 0))
    except (TypeError, ValueError):
        surum = 0
    raw_items = raw.get("maddeler")
    maddeler: list[dict[str, Any]] = []
    if isinstance(raw_items, list):
        for item in raw_items:
            if isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("tur"), str):
                maddeler.append(item)
    return {"surum": max(0, surum), "maddeler": maddeler}


def load_durum(job_dir: Path) -> dict[str, Any] | None:
    raw = read_json_safe(job_dir / "panel" / "durum.json")
    if not isinstance(raw, dict):
        return None
    adim = raw.get("adim")
    mesaj = raw.get("mesaj", "")
    zaman = raw.get("zaman", "")
    raw_islenen = raw.get("islenen")
    islenen: dict[str, dict[str, Any]] = {}
    if isinstance(raw_islenen, dict):
        for k, v in raw_islenen.items():
            if isinstance(k, str) and isinstance(v, dict):
                sonuc = v.get("sonuc")
                if sonuc in ("uygulandi", "yapilamadi"):
                    islenen[k] = {
                        "sonuc": sonuc,
                        "aciklama": str(v.get("aciklama", "")),
                        "zaman": str(v.get("zaman", "")),
                    }
    return {
        "adim": adim if isinstance(adim, str) and adim in ADIM_MAP else None,
        "mesaj": str(mesaj) if mesaj is not None else "",
        "zaman": str(zaman) if zaman is not None else "",
        "islenen": islenen,
    }


def guess_step(
    job_dir: Path,
    *,
    has_words: bool,
    has_cut_map: bool,
    has_scenes: bool,
) -> str:
    if has_output_mp4(job_dir):
        return "bitti"
    if has_scenes:
        return "sahneler"
    if has_cut_map:
        return "planla"
    if has_words:
        return "kes"
    return "dinle"


def _ends_sentence(word_text: str) -> bool:
    trimmed = word_text.rstrip(TRAILING_QUOTES)
    return trimmed.endswith(SENTENCE_ENDINGS)


def _context_around_indices(words: list[dict[str, Any]], first_idx: int, last_idx: int) -> tuple[str, str]:
    once = " ".join(w["text"] for w in words[max(0, first_idx - 3) : first_idx])
    sonra = " ".join(w["text"] for w in words[last_idx + 1 : last_idx + 4])
    return once, sonra


def _context_around_span(words: list[dict[str, Any]], bas_ms: int, son_ms: int) -> tuple[str, str]:
    if not words:
        return "", ""
    prev_words: list[str] = []
    next_words: list[str] = []
    for w in words:
        mid2 = w["start"] + w["end"]
        if mid2 < 2 * bas_ms:
            prev_words.append(w["text"])
        elif mid2 > 2 * son_ms and len(next_words) < 3:
            next_words.append(w["text"])
    return " ".join(prev_words[-3:]), " ".join(next_words[:3])


def build_kesimler(
    cut_map: dict[str, Any] | None,
    words: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    words_list = words or []
    items: list[dict[str, Any]] = []

    if cut_map is not None:
        for cut_start, cut_end, neden in cut_map["cuts"]:
            if cut_end <= cut_start:
                continue

            matched: list[tuple[int, dict[str, Any]]] = []
            # Kelime zamanları birkaç yüz ms kayabilir; nedeni sessizlik olan kesimde söz yoktur.
            sessiz = "sessizlik" in neden.lower()
            for idx, w in enumerate(words_list):
                mid2 = w["start"] + w["end"]
                if not sessiz and 2 * cut_start <= mid2 <= 2 * cut_end:
                    matched.append((idx, w))

            if not matched:
                once, sonra = _context_around_span(words_list, cut_start, cut_end)
                sure_str = format_sn_tr(cut_end - cut_start)
                if once and sonra:
                    metin = f"{once} … {sonra} ({sure_str})"
                elif sonra:
                    metin = f"… {sonra} ({sure_str})"
                elif once:
                    metin = f"{once} … ({sure_str})"
                else:
                    metin = f"Sessizlik ({sure_str})"
                kid = f"kesim:{cut_start}-{cut_end}"
                items.append(
                    {
                        "id": kid,
                        "tur": "sessizlik",
                        "bas_ms": cut_start,
                        "son_ms": cut_end,
                        "metin": metin,
                        "once": once,
                        "sonra": sonra,
                        "neden": neden,
                        "durum": "yok",
                        "aciklama": "",
                    }
                )
            else:
                sentences: list[list[tuple[int, dict[str, Any]]]] = []
                current: list[tuple[int, dict[str, Any]]] = []
                for pair in matched:
                    current.append(pair)
                    if _ends_sentence(pair[1]["text"]):
                        sentences.append(current)
                        current = []
                if current:
                    sentences.append(current)

                for sent in sentences:
                    first_idx, first_w = sent[0]
                    last_idx, last_w = sent[-1]
                    bas_ms = max(cut_start, first_w["start"] - 80)
                    son_ms = min(cut_end, last_w["end"] + 120)
                    if son_ms < bas_ms:
                        son_ms = min(cut_end, max(bas_ms, last_w["end"]))
                    once, sonra = _context_around_indices(words_list, first_idx, last_idx)
                    metin = " ".join(w["text"] for _, w in sent)
                    kid = f"kesim:{bas_ms}-{son_ms}"
                    items.append(
                        {
                            "id": kid,
                            "tur": "cumle",
                            "bas_ms": bas_ms,
                            "son_ms": son_ms,
                            "metin": metin,
                            "once": once,
                            "sonra": sonra,
                            "neden": neden,
                            "durum": "yok",
                            "aciklama": "",
                        }
                    )

    items.sort(key=lambda x: (x["bas_ms"], x["son_ms"], x["id"]))
    return items


def _extract_kurgu_state(
    mudahale: dict[str, Any],
    islenen: dict[str, dict[str, Any]],
    kaynak_ms: int,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    pending_kurgu: dict[str, Any] | None = None
    son_kurgu: dict[str, Any] | None = None

    for m in mudahale.get("maddeler", []):
        if m.get("tur") != "kurgu":
            continue
        mid = m["id"]
        proc = islenen.get(mid)
        if proc is not None:
            son_kurgu = {
                "id": mid,
                "sonuc": proc["sonuc"],
                "aciklama": proc.get("aciklama", ""),
                "zaman": proc.get("zaman", ""),
            }
        else:
            parsed, err = validate_kalan(m.get("kalan"), kaynak_ms)
            if err is None and parsed is not None:
                pending_kurgu = {
                    "id": mid,
                    "kalan": [[a, b] for a, b in parsed],
                    "temel": str(m.get("temel", "")),
                    "ozet": [str(x) for x in m.get("ozet", [])] if isinstance(m.get("ozet"), list) else [],
                    "zaman": str(m.get("zaman", "")),
                }

    if son_kurgu is None:
        kurgu_proc_keys: list[tuple[int, str]] = []
        for k in islenen:
            if k.startswith("kurgu:"):
                try:
                    num = int(k.split(":", 1)[1])
                except ValueError:
                    num = 0
                kurgu_proc_keys.append((num, k))
        if kurgu_proc_keys:
            kurgu_proc_keys.sort()
            last_id = kurgu_proc_keys[-1][1]
            proc = islenen[last_id]
            son_kurgu = {
                "id": last_id,
                "sonuc": proc["sonuc"],
                "aciklama": proc.get("aciklama", ""),
                "zaman": proc.get("zaman", ""),
            }

    return pending_kurgu, son_kurgu


def build_job_state(job_dir: Path, ad: str | None = None) -> dict[str, Any]:
    job_name = ad or job_dir.name
    cut_map_raw = read_json_safe(job_dir / "work" / "cut_map.json")
    cut_map = parse_cut_map(cut_map_raw)
    words = load_words(job_dir)
    sahneler_raw = load_sahneler(job_dir)
    mudahale = load_mudahale(job_dir)
    durum_data = load_durum(job_dir)

    islenen = durum_data["islenen"] if durum_data is not None else {}
    mtime = compute_job_mtime(job_dir)

    if durum_data is not None and durum_data["adim"] is not None:
        adim = durum_data["adim"]
        adim_tahmin = False
        mesaj = durum_data["mesaj"]
        zaman = durum_data["zaman"] or iso_from_mtime(mtime)
    else:
        adim = guess_step(
            job_dir,
            has_words=words is not None,
            has_cut_map=cut_map is not None,
            has_scenes=sahneler_raw is not None,
        )
        adim_tahmin = True
        mesaj = "Dosyalara göre tahmin"
        zaman = iso_from_mtime(mtime)

    kaynak_ms = cut_map["kaynak_ms"] if cut_map else 0
    kept_tuples = cut_map["kept"] if cut_map else []
    temel_kalan = [[a, b] for a, b in kept_tuples]

    pending_kurgu, son_kurgu = _extract_kurgu_state(mudahale, islenen, kaynak_ms)
    if pending_kurgu is not None:
        kalan = pending_kurgu["kalan"]
        kurgu_durum = "bekliyor"
        kurgu_id = pending_kurgu["id"]
        kurgu_ozet = pending_kurgu["ozet"]
        kurgu_ms = sum(b - a for a, b in kalan)
    else:
        kalan = temel_kalan
        kurgu_durum = "yok"
        kurgu_id = None
        kurgu_ozet = []
        kurgu_ms = cut_map["kurgu_ms"] if cut_map else 0

    kesimler = build_kesimler(cut_map, words)

    notes_by_scene: dict[str, list[dict[str, Any]]] = {}
    all_notes: list[dict[str, Any]] = []
    for m in mudahale.get("maddeler", []):
        if m.get("tur") != "not":
            continue
        sahne_id = str(m.get("sahne", "")).strip() or "genel"
        nid = m["id"]
        proc = islenen.get(nid)
        if proc:
            ndurum = proc["sonuc"]
            naciklama = proc.get("aciklama", "")
        else:
            ndurum = "bekliyor"
            naciklama = ""
        note_obj: dict[str, Any] = {
            "id": nid,
            "metin": str(m.get("metin", "")),
            "durum": ndurum,
            "aciklama": naciklama,
        }
        raw_kms = m.get("kaynak_ms")
        if _is_strict_int(raw_kms) and raw_kms >= 0:
            note_obj["kaynak_ms"] = raw_kms
        notes_by_scene.setdefault(sahne_id, []).append(note_obj)
        all_note_obj = dict(note_obj)
        all_note_obj["sahne"] = sahne_id
        all_notes.append(all_note_obj)

    sahneler: list[dict[str, Any]] = []
    for s in sahneler_raw or []:
        k_bas = edit_to_source_ms(s["bas_ms"], kept_tuples, is_end=False)
        k_son = edit_to_source_ms(s["son_ms"], kept_tuples, is_end=True)
        if k_son < k_bas:
            k_son = k_bas
        sahneler.append(
            {
                "id": s["id"],
                "bas_ms": s["bas_ms"],
                "son_ms": s["son_ms"],
                "kaynak_bas_ms": k_bas,
                "kaynak_son_ms": k_son,
                "metin": s["metin"],
                "notlar": notes_by_scene.get(s["id"], []),
            }
        )

    audio_path = find_audio_file(
        job_dir,
        cut_map["source"] if cut_map else None,
        kaynak_ms,
    )
    kelimeler = [[w["start"], w["end"], w["text"]] for w in (words or [])]
    videolar = list_job_videos(job_dir)

    anlatim_kazanc_db, base_efektler = load_efektler(job_dir)
    base_altyazilar = load_altyazilar(job_dir)
    base_taslaklar = load_taslaklar(job_dir)

    # Sürüm 3: bekleyen ve işlenmiş efekt/altyazı/taslak müdahalelerini eşle
    efekt_pending: dict[str, dict[str, Any]] = {}
    efekt_last_proc: dict[str, dict[str, Any]] = {}
    altyazi_pending: dict[str, dict[str, Any]] = {}
    altyazi_last_proc: dict[str, dict[str, Any]] = {}
    taslak_surum_map = {t["id"]: t["surum"] for t in base_taslaklar}
    taslak_pending: dict[str, dict[str, Any]] = {}
    taslak_last_proc: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}

    for m in mudahale.get("maddeler", []):
        tur = m.get("tur")
        hedef = m.get("hedef")
        if not isinstance(hedef, str):
            continue
        mid = m["id"]
        proc = islenen.get(mid)
        if tur == "efekt":
            if proc is not None:
                efekt_last_proc[hedef] = proc
            else:
                efekt_pending[hedef] = m
        elif tur == "altyazi":
            if proc is not None:
                altyazi_last_proc[hedef] = proc
            else:
                altyazi_pending[hedef] = m
        elif tur == "taslak":
            cur_surum = taslak_surum_map.get(hedef)
            if cur_surum is None or m.get("kare_surum") != cur_surum:
                continue
            if proc is not None:
                taslak_last_proc[hedef] = (m, proc)
            else:
                taslak_pending[hedef] = m

    efektler_out: list[dict[str, Any]] = []
    for ef in base_efektler:
        eid = ef["id"]
        temel_obj = {
            "kaynak_ms": ef["kaynak_ms"],
            "kazanc_db": ef["kazanc_db"],
            "kapali": ef["kapali"],
        }
        eff_kms = ef["kaynak_ms"]
        eff_db = ef["kazanc_db"]
        eff_kapali = ef["kapali"]
        pm = efekt_pending.get(eid)
        if pm is not None:
            deg = pm.get("degisim") if isinstance(pm.get("degisim"), dict) else {}
            if _is_strict_int(deg.get("kaynak_ms")) and deg["kaynak_ms"] >= 0:
                eff_kms = deg["kaynak_ms"]
            if _is_finite_number(deg.get("kazanc_db")):
                eff_db = _clean_db(max(MIN_EFFECT_DB, min(MAX_EFFECT_DB, float(deg["kazanc_db"]))))
            if isinstance(deg.get("kapali"), bool):
                eff_kapali = deg["kapali"]
            edurum = "bekliyor"
            eaciklama = ""
            emid: str | None = pm["id"]
            eozet = str(pm.get("ozet", ""))
        elif eid in efekt_last_proc:
            proc = efekt_last_proc[eid]
            edurum = proc["sonuc"]
            eaciklama = proc.get("aciklama", "")
            emid = None
            eozet = ""
        else:
            edurum = "yok"
            eaciklama = ""
            emid = None
            eozet = ""
        efektler_out.append(
            {
                "id": eid,
                "ad": ef["ad"],
                "sure_ms": ef["sure_ms"],
                "kaynak_ms": eff_kms,
                "kazanc_db": eff_db,
                "kapali": eff_kapali,
                "temel": temel_obj,
                "durum": edurum,
                "aciklama": eaciklama,
                "mudahale_id": emid,
                "ozet": eozet,
            }
        )

    altyazilar_out: list[dict[str, Any]] = []
    for az in base_altyazilar:
        aid = az["id"]
        temel_obj = {
            "kaynak_bas_ms": az["kaynak_bas_ms"],
            "kaynak_son_ms": az["kaynak_son_ms"],
            "metin": az["metin"],
            "kapali": az["kapali"],
        }
        eff_bas = az["kaynak_bas_ms"]
        eff_son = az["kaynak_son_ms"]
        eff_metin = az["metin"]
        eff_kapali = az["kapali"]
        pm = altyazi_pending.get(aid)
        if pm is not None:
            deg = pm.get("degisim") if isinstance(pm.get("degisim"), dict) else {}
            cand_bas = deg.get("kaynak_bas_ms", eff_bas)
            cand_son = deg.get("kaynak_son_ms", eff_son)
            if _is_strict_int(cand_bas) and _is_strict_int(cand_son) and cand_bas >= 0 and cand_son - cand_bas >= MIN_SUB_MS:
                eff_bas = cand_bas
                eff_son = cand_son
            if isinstance(deg.get("metin"), str) and 1 <= len(deg["metin"].strip()) <= 200:
                eff_metin = deg["metin"].strip()
            if isinstance(deg.get("kapali"), bool):
                eff_kapali = deg["kapali"]
            adurum = "bekliyor"
            aaciklama = ""
            amid: str | None = pm["id"]
            aozet = str(pm.get("ozet", ""))
        elif aid in altyazi_last_proc:
            proc = altyazi_last_proc[aid]
            adurum = proc["sonuc"]
            aaciklama = proc.get("aciklama", "")
            amid = None
            aozet = ""
        else:
            adurum = "yok"
            aaciklama = ""
            amid = None
            aozet = ""
        altyazilar_out.append(
            {
                "id": aid,
                "kaynak_bas_ms": eff_bas,
                "kaynak_son_ms": eff_son,
                "metin": eff_metin,
                "kapali": eff_kapali,
                "temel": temel_obj,
                "durum": adurum,
                "aciklama": aaciklama,
                "mudahale_id": amid,
                "ozet": aozet,
            }
        )

    taslaklar_out: list[dict[str, Any]] = []
    for ts in base_taslaklar:
        tid = ts["id"]
        pm = taslak_pending.get(tid)
        if pm is not None:
            deg = pm.get("degisim") if isinstance(pm.get("degisim"), dict) else {}
            karar_val = deg.get("karar") if deg.get("karar") in ("onay", "duzelt") else None
            tmetin = str(deg.get("metin", "")) if karar_val == "duzelt" else ""
            tdurum = "bekliyor" if karar_val is not None else "yok"
            taciklama = ""
            tmid: str | None = pm["id"] if karar_val is not None else None
            tozet = str(pm.get("ozet", ""))
        elif tid in taslak_last_proc:
            last_m, proc = taslak_last_proc[tid]
            deg = last_m.get("degisim") if isinstance(last_m.get("degisim"), dict) else {}
            karar_val = deg.get("karar") if deg.get("karar") in ("onay", "duzelt") else None
            tmetin = str(deg.get("metin", "")) if karar_val == "duzelt" else ""
            tdurum = proc["sonuc"]
            taciklama = proc.get("aciklama", "")
            tmid = None
            tozet = ""
        else:
            karar_val = None
            tmetin = ""
            tdurum = "yok"
            taciklama = ""
            tmid = None
            tozet = ""
        taslaklar_out.append(
            {
                "id": tid,
                "sahne": ts["sahne"],
                "karar": karar_val,
                "metin": tmetin,
                "durum": tdurum,
                "aciklama": taciklama,
                "surum": ts["surum"],
                "mudahale_id": tmid,
                "ozet": tozet,
            }
        )

    return {
        "ad": job_name,
        "baslik": format_baslik(job_name),
        "adim": adim,
        "adim_tahmin": adim_tahmin,
        "mesaj": mesaj,
        "zaman": zaman,
        "kaynak_ms": kaynak_ms,
        "kurgu_ms": kurgu_ms,
        "ses": audio_path is not None,
        "temel_kalan": temel_kalan,
        "kalan": kalan,
        "kurgu_durum": kurgu_durum,
        "kurgu_id": kurgu_id,
        "kurgu_ozet": kurgu_ozet,
        "son_kurgu": son_kurgu,
        "kelimeler": kelimeler,
        "kesimler": kesimler,
        "sahneler": sahneler,
        "notlar": all_notes,
        "videolar": videolar,
        "anlatim_kazanc_db": anlatim_kazanc_db,
        "efektler": efektler_out,
        "altyazilar": altyazilar_out,
        "taslaklar": taslaklar_out,
    }


def list_jobs(jobs_root: Path) -> list[dict[str, Any]]:
    job_dirs = scan_job_dirs(jobs_root)
    entries: list[tuple[float, str, dict[str, Any]]] = []
    for ad, job_dir in job_dirs.items():
        mtime = compute_job_mtime(job_dir)
        durum_data = load_durum(job_dir)
        if durum_data is not None and durum_data["adim"] is not None:
            adim = durum_data["adim"]
        else:
            has_scenes = load_sahneler(job_dir) is not None
            has_cut_map = parse_cut_map(read_json_safe(job_dir / "work" / "cut_map.json")) is not None
            has_words = load_words(job_dir) is not None
            adim = guess_step(
                job_dir,
                has_words=has_words,
                has_cut_map=has_cut_map,
                has_scenes=has_scenes,
            )
        entries.append(
            (
                mtime,
                ad,
                {
                    "ad": ad,
                    "baslik": format_baslik(ad),
                    "adim": adim,
                    "degisti": iso_from_mtime(mtime),
                },
            )
        )
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in entries]


def get_pending_interventions(job_dir: Path) -> list[dict[str, Any]]:
    mudahale = load_mudahale(job_dir)
    durum_data = load_durum(job_dir)
    islenen = durum_data["islenen"] if durum_data is not None else {}
    taslak_surum_map: dict[str, int] | None = None
    out: list[dict[str, Any]] = []
    for m in mudahale.get("maddeler", []):
        if m.get("id") in islenen:
            continue
        if m.get("tur") == "taslak":
            if taslak_surum_map is None:
                taslak_surum_map = {t["id"]: t["surum"] for t in load_taslaklar(job_dir)}
            hedef = m.get("hedef")
            if not isinstance(hedef, str) or hedef not in taslak_surum_map:
                continue
            if m.get("kare_surum") != taslak_surum_map[hedef]:
                continue
        out.append(m)
    return out


def format_pending_text(job_dir: Path) -> str:
    pending = get_pending_interventions(job_dir)
    if not pending:
        return "Bekleyen müdahale yok."
    cut_map = parse_cut_map(read_json_safe(job_dir / "work" / "cut_map.json"))
    current_temel = compute_temel_hash(cut_map["kept"]) if cut_map is not None else None
    lines: list[str] = []
    for m in pending:
        mid = str(m.get("id", ""))
        tur = str(m.get("tur", ""))
        if tur == "kurgu":
            lines.append(f"{mid} | kurgu")
            saved_temel = m.get("temel")
            if current_temel is None or (isinstance(saved_temel, str) and saved_temel != current_temel):
                lines.append("Dikkat: kesim listesi bu müdahaleden sonra değişti.")
            ozet_list = m.get("ozet")
            if isinstance(ozet_list, list):
                for oz in ozet_list:
                    lines.append(f"  {str(oz)}")
            kalan_val = m.get("kalan") if isinstance(m.get("kalan"), list) else []
            lines.append("kalan: " + json.dumps(kalan_val, separators=(",", ":")))
        elif tur == "not":
            sahne = str(m.get("sahne", "")).strip() or "genel"
            metin = str(m.get("metin", "")).replace("\r", " ").replace("\n", " ")
            raw_kms = m.get("kaynak_ms")
            if _is_strict_int(raw_kms) and raw_kms >= 0:
                sn_str = f"{raw_kms / 1000.0:.2f}".replace(".", ",")
                lines.append(f"{mid} | not | sahne:{sahne} | {sn_str} sn | {metin}")
            else:
                lines.append(f"{mid} | not | sahne:{sahne} | {metin}")
        elif tur in ("efekt", "altyazi", "taslak"):
            ozet = str(m.get("ozet", "")).replace("\r", " ").replace("\n", " ")
            lines.append(f"{mid} | {tur} | {ozet}")
            degisim_val = m.get("degisim") if isinstance(m.get("degisim"), dict) else {}
            lines.append(
                "degisim: " + json.dumps(degisim_val, ensure_ascii=False, separators=(",", ":"))
            )
        else:
            metin = str(m.get("metin", "")).replace("\r", " ").replace("\n", " ")
            lines.append(f"{mid} | {tur} | {metin}")
    return "\n".join(lines)


def apply_kurgu(job_dir: Path, raw_kalan: Any) -> tuple[int, dict[str, Any]]:
    with _WRITE_LOCK:
        cut_map = parse_cut_map(read_json_safe(job_dir / "work" / "cut_map.json"))
        if cut_map is None:
            return 400, {"hata": "Bu işin kesim listesi henüz yok."}

        parsed, err = validate_kalan(raw_kalan, cut_map["kaynak_ms"])
        if err is not None or parsed is None:
            return 400, {"hata": err or "Geçersiz kurgu listesi."}

        durum_data = load_durum(job_dir)
        islenen = durum_data["islenen"] if durum_data is not None else {}
        mudahale = load_mudahale(job_dir)

        new_list = [[a, b] for a, b in parsed]
        temel_list = [[a, b] for a, b in cut_map["kept"]]

        kept_maddeler = [
            m
            for m in mudahale["maddeler"]
            if not (m.get("tur") == "kurgu" and m.get("id") not in islenen)
        ]
        had_pending = len(kept_maddeler) != len(mudahale["maddeler"])

        if new_list == temel_list:
            if had_pending:
                mudahale["maddeler"] = kept_maddeler
                mudahale["surum"] = int(mudahale.get("surum", 0)) + 1
                write_json_atomic(job_dir / "panel" / "mudahale.json", mudahale)
            return 200, build_job_state(job_dir)

        existing_ids = {m.get("id") for m in kept_maddeler} | set(islenen.keys())
        new_surum = int(mudahale.get("surum", 0)) + 1
        kurgu_id = f"kurgu:{new_surum}"
        while kurgu_id in existing_ids:
            new_surum += 1
            kurgu_id = f"kurgu:{new_surum}"

        words = load_words(job_dir)
        ozet = compute_kurgu_ozet(cut_map["kept"], parsed, words)
        temel_hash = compute_temel_hash(cut_map["kept"])

        kept_maddeler.append(
            {
                "id": kurgu_id,
                "tur": "kurgu",
                "kalan": new_list,
                "temel": temel_hash,
                "ozet": ozet,
                "zaman": now_iso(),
            }
        )
        mudahale["surum"] = new_surum
        mudahale["maddeler"] = kept_maddeler
        write_json_atomic(job_dir / "panel" / "mudahale.json", mudahale)
        return 200, build_job_state(job_dir)


def _find_scene_for_kaynak_ms(job_dir: Path, kaynak_ms: int) -> str:
    sahneler_raw = load_sahneler(job_dir)
    if not sahneler_raw:
        return "genel"
    cut_map = parse_cut_map(read_json_safe(job_dir / "work" / "cut_map.json"))
    kept_tuples = cut_map["kept"] if cut_map else []
    for s in sahneler_raw:
        k_bas = edit_to_source_ms(s["bas_ms"], kept_tuples, is_end=False)
        k_son = edit_to_source_ms(s["son_ms"], kept_tuples, is_end=True)
        if k_son < k_bas:
            k_son = k_bas
        if k_bas <= kaynak_ms <= k_son:
            return s["id"]
    return "genel"


def apply_not(
    job_dir: Path,
    sahne: str | None,
    metin: str,
    kaynak_ms: Any = None,
) -> tuple[int, dict[str, Any]]:
    metin_clean = metin.strip()
    if not (1 <= len(metin_clean) <= 500):
        return 400, {"hata": "Not 1 ile 500 karakter arasında olmalı."}

    parsed_kms: int | None = None
    if kaynak_ms is not None:
        if not _is_strict_int(kaynak_ms) or kaynak_ms < 0:
            return 400, {"hata": "An zamanı geçerli bir tam sayı olmalı."}
        parsed_kms = kaynak_ms

    sahne_clean = sahne.strip() if isinstance(sahne, str) else ""
    if not sahne_clean:
        if parsed_kms is not None:
            sahne_clean = _find_scene_for_kaynak_ms(job_dir, parsed_kms)
        else:
            return 400, {"hata": "Sahne kimliği boş olamaz."}

    with _WRITE_LOCK:
        mudahale = load_mudahale(job_dir)
        existing_ids = {m.get("id") for m in mudahale["maddeler"]}
        ts_ms = int(time.time() * 1000)
        note_id = f"not:{sahne_clean}:{ts_ms}"
        while note_id in existing_ids:
            ts_ms += 1
            note_id = f"not:{sahne_clean}:{ts_ms}"

        mudahale["surum"] = int(mudahale.get("surum", 0)) + 1
        entry: dict[str, Any] = {
            "id": note_id,
            "tur": "not",
            "sahne": sahne_clean,
            "metin": metin_clean,
            "zaman": now_iso(),
        }
        if parsed_kms is not None:
            entry["kaynak_ms"] = parsed_kms
        mudahale["maddeler"].append(entry)
        write_json_atomic(job_dir / "panel" / "mudahale.json", mudahale)
        return 200, build_job_state(job_dir)


def _format_efekt_ozet(base: dict[str, Any], diff: dict[str, Any]) -> str:
    parts: list[str] = []
    if "kapali" in diff:
        parts.append("kapatıldı" if diff["kapali"] else "açıldı")
    if "kazanc_db" in diff:
        parts.append(format_db_tr(diff["kazanc_db"]))
    if "kaynak_ms" in diff:
        delta = diff["kaynak_ms"] - base["kaynak_ms"]
        mag = f"{abs(delta) / 1000.0:.2f}".replace(".", ",") + " sn"
        parts.append(f"{mag} sonraya" if delta > 0 else f"{mag} önceye")
    ad = base["ad"]
    if not parts:
        return ad
    return f"{ad} " + ", ".join(parts)


def _format_altyazi_ozet(base: dict[str, Any], diff: dict[str, Any]) -> str:
    parts: list[str] = []
    if "kapali" in diff:
        parts.append("kapatıldı" if diff["kapali"] else "açıldı")
    if "metin" in diff:
        m = diff["metin"]
        snippet = m if len(m) <= 40 else m[:39] + "…"
        parts.append(f'"{snippet}"')
    if "kaynak_bas_ms" in diff or "kaynak_son_ms" in diff:
        nb = diff.get("kaynak_bas_ms", base["kaynak_bas_ms"])
        ns = diff.get("kaynak_son_ms", base["kaynak_son_ms"])
        parts.append(format_span_tr(nb, ns))
    aid = base["id"]
    if not parts:
        return f"Altyazı {aid}"
    return f"Altyazı {aid}: " + ", ".join(parts)


def _format_taslak_ozet(base: dict[str, Any], diff: dict[str, Any]) -> str:
    sahne = base["sahne"]
    if diff.get("karar") == "onay":
        return f"{sahne} taslağı onaylandı"
    metin = str(diff.get("metin", ""))
    snippet = metin if len(metin) <= 60 else metin[:59] + "…"
    return f"{sahne} taslağı düzelt: {snippet}"


def apply_oge(
    job_dir: Path,
    tur: Any,
    hedef: Any,
    raw_degisim: Any,
) -> tuple[int, dict[str, Any]]:
    if tur not in ("efekt", "altyazi", "taslak"):
        return 400, {"hata": "Geçersiz öge türü."}
    if not _is_valid_item_id(hedef):
        return 400, {"hata": "Geçersiz hedef kimliği."}
    if not isinstance(raw_degisim, dict):
        return 400, {"hata": "Değişim nesne olmalı."}

    with _WRITE_LOCK:
        cut_map = parse_cut_map(read_json_safe(job_dir / "work" / "cut_map.json"))
        kaynak_ms = cut_map["kaynak_ms"] if cut_map else 0

        diff: dict[str, Any] = {}
        extra_fields: dict[str, Any] = {}
        ozet = ""

        if tur == "efekt":
            allowed = {"kapali", "kazanc_db", "kaynak_ms"}
            if not set(raw_degisim.keys()).issubset(allowed):
                return 400, {"hata": "Efekt değişiminde geçersiz alan var."}
            _, efektler = load_efektler(job_dir)
            base = next((e for e in efektler if e["id"] == hedef), None)
            if base is None:
                return 400, {"hata": "Efekt bulunamadı."}

            kapali = base["kapali"]
            if "kapali" in raw_degisim:
                if not isinstance(raw_degisim["kapali"], bool):
                    return 400, {"hata": "Kapalı alanı mantıksal olmalı."}
                kapali = raw_degisim["kapali"]

            kazanc_db: int | float = base["kazanc_db"]
            if "kazanc_db" in raw_degisim:
                val = raw_degisim["kazanc_db"]
                if not _is_finite_number(val):
                    return 400, {"hata": "Ses seviyesi sayı olmalı."}
                fval = float(val)
                if fval < MIN_EFFECT_DB or fval > MAX_EFFECT_DB:
                    return 400, {"hata": "Ses seviyesi −30 ile +12 dB arasında olmalı."}
                kazanc_db = _clean_db(fval)

            new_kms = base["kaynak_ms"]
            if "kaynak_ms" in raw_degisim:
                val = raw_degisim["kaynak_ms"]
                if not _is_strict_int(val):
                    return 400, {"hata": "Efekt zamanı tam sayı olmalı."}
                max_bound = max(kaynak_ms, base["kaynak_ms"]) if kaynak_ms > 0 else None
                if val < 0 or (max_bound is not None and val > max_bound):
                    return 400, {"hata": "Efekt zamanı kaynak kayıt sınırları dışında."}
                new_kms = val

            if kapali != base["kapali"]:
                diff["kapali"] = kapali
            if abs(float(kazanc_db) - float(base["kazanc_db"])) > 1e-6:
                diff["kazanc_db"] = kazanc_db
            if new_kms != base["kaynak_ms"]:
                diff["kaynak_ms"] = new_kms
            ozet = _format_efekt_ozet(base, diff)

        elif tur == "altyazi":
            allowed = {"metin", "kapali", "kaynak_bas_ms", "kaynak_son_ms"}
            if not set(raw_degisim.keys()).issubset(allowed):
                return 400, {"hata": "Altyazı değişiminde geçersiz alan var."}
            altyazilar = load_altyazilar(job_dir)
            base = next((a for a in altyazilar if a["id"] == hedef), None)
            if base is None:
                return 400, {"hata": "Altyazı bulunamadı."}

            metin = base["metin"]
            if "metin" in raw_degisim:
                val = raw_degisim["metin"]
                if not isinstance(val, str):
                    return 400, {"hata": "Altyazı metni yazı olmalı."}
                clean_m = val.strip()
                if not (1 <= len(clean_m) <= 200):
                    return 400, {"hata": "Altyazı metni 1 ile 200 karakter arasında olmalı."}
                metin = clean_m

            kapali = base["kapali"]
            if "kapali" in raw_degisim:
                if not isinstance(raw_degisim["kapali"], bool):
                    return 400, {"hata": "Kapalı alanı mantıksal olmalı."}
                kapali = raw_degisim["kapali"]

            new_bas = base["kaynak_bas_ms"]
            if "kaynak_bas_ms" in raw_degisim:
                val = raw_degisim["kaynak_bas_ms"]
                if not _is_strict_int(val):
                    return 400, {"hata": "Altyazı başlangıcı tam sayı olmalı."}
                new_bas = val

            new_son = base["kaynak_son_ms"]
            if "kaynak_son_ms" in raw_degisim:
                val = raw_degisim["kaynak_son_ms"]
                if not _is_strict_int(val):
                    return 400, {"hata": "Altyazı sonu tam sayı olmalı."}
                new_son = val

            max_bound = max(kaynak_ms, base["kaynak_son_ms"]) if kaynak_ms > 0 else None
            if new_bas < 0 or (max_bound is not None and new_son > max_bound):
                return 400, {"hata": "Altyazı zamanı kaynak kayıt sınırları dışında."}
            if new_son - new_bas < MIN_SUB_MS:
                return 400, {"hata": f"Altyazı süresi en az {MIN_SUB_MS} ms olmalı."}

            if metin != base["metin"]:
                diff["metin"] = metin
            if kapali != base["kapali"]:
                diff["kapali"] = kapali
            if new_bas != base["kaynak_bas_ms"]:
                diff["kaynak_bas_ms"] = new_bas
            if new_son != base["kaynak_son_ms"]:
                diff["kaynak_son_ms"] = new_son
            ozet = _format_altyazi_ozet(base, diff)

        else:  # taslak
            allowed = {"karar", "metin"}
            if not set(raw_degisim.keys()).issubset(allowed):
                return 400, {"hata": "Taslak değişiminde geçersiz alan var."}
            taslaklar = load_taslaklar(job_dir)
            base = next((t for t in taslaklar if t["id"] == hedef), None)
            if base is None:
                return 400, {"hata": "Taslak bulunamadı."}

            karar = raw_degisim.get("karar")
            if karar is None or karar == "":
                diff = {}
            elif karar == "onay":
                diff = {"karar": "onay"}
            elif karar == "duzelt":
                raw_m = raw_degisim.get("metin")
                if not isinstance(raw_m, str):
                    return 400, {"hata": "Düzeltme için açıklama metni gerekli."}
                clean_m = raw_m.strip()
                if not (1 <= len(clean_m) <= 500):
                    return 400, {"hata": "Düzeltme notu 1 ile 500 karakter arasında olmalı."}
                diff = {"karar": "duzelt", "metin": clean_m}
            else:
                return 400, {"hata": "Taslak kararı 'onay' veya 'duzelt' olmalı."}
            extra_fields = {"sahne": base["sahne"], "kare_surum": base["surum"]}
            if diff:
                ozet = _format_taslak_ozet(base, diff)

        durum_data = load_durum(job_dir)
        islenen = durum_data["islenen"] if durum_data is not None else {}
        mudahale = load_mudahale(job_dir)

        kept_maddeler = [
            m
            for m in mudahale["maddeler"]
            if not (m.get("tur") == tur and m.get("hedef") == hedef and m.get("id") not in islenen)
        ]
        had_pending = len(kept_maddeler) != len(mudahale["maddeler"])

        if not diff:
            if had_pending:
                mudahale["maddeler"] = kept_maddeler
                mudahale["surum"] = int(mudahale.get("surum", 0)) + 1
                write_json_atomic(job_dir / "panel" / "mudahale.json", mudahale)
            return 200, build_job_state(job_dir)

        existing_ids = {m.get("id") for m in kept_maddeler} | set(islenen.keys())
        new_surum = int(mudahale.get("surum", 0)) + 1
        item_id = f"{tur}:{hedef}:{new_surum}"
        while item_id in existing_ids:
            new_surum += 1
            item_id = f"{tur}:{hedef}:{new_surum}"

        entry: dict[str, Any] = {
            "id": item_id,
            "tur": tur,
            "hedef": hedef,
        }
        entry.update(extra_fields)
        entry["degisim"] = diff
        entry["ozet"] = ozet
        entry["zaman"] = now_iso()

        kept_maddeler.append(entry)
        mudahale["surum"] = new_surum
        mudahale["maddeler"] = kept_maddeler
        write_json_atomic(job_dir / "panel" / "mudahale.json", mudahale)
        return 200, build_job_state(job_dir)


def apply_vazgec(job_dir: Path, item_id: str) -> tuple[int, dict[str, Any]]:
    if not item_id:
        return 400, {"hata": "Müdahale kimliği boş olamaz."}

    with _WRITE_LOCK:
        durum_data = load_durum(job_dir)
        islenen = durum_data["islenen"] if durum_data is not None else {}
        if islenen.get(item_id, {}).get("sonuc") == "uygulandi":
            return 409, {"hata": "Uygulanmış müdahaleden vazgeçilemez."}

        mudahale = load_mudahale(job_dir)
        before = len(mudahale["maddeler"])
        mudahale["maddeler"] = [m for m in mudahale["maddeler"] if m.get("id") != item_id]
        if len(mudahale["maddeler"]) == before:
            return 404, {"hata": "Müdahale bulunamadı."}

        mudahale["surum"] = int(mudahale.get("surum", 0)) + 1
        write_json_atomic(job_dir / "panel" / "mudahale.json", mudahale)
        return 200, build_job_state(job_dir)


def cli_durum(job_dir: Path, adim: str, mesaj: str) -> int:
    if adim not in ADIM_MAP:
        gecerli = ", ".join(k for k, _ in ADIMLAR)
        print(f"Geçersiz adım: {adim}. Geçerli adımlar: {gecerli}", file=sys.stderr)
        return 1
    with _WRITE_LOCK:
        existing = load_durum(job_dir)
        islenen = existing["islenen"] if existing is not None else {}
        payload = {
            "adim": adim,
            "mesaj": mesaj,
            "zaman": now_iso(),
            "islenen": islenen,
        }
        write_json_atomic(job_dir / "panel" / "durum.json", payload)
    print(f"Durum güncellendi: {adim} ({ADIM_MAP[adim]}) — {mesaj}")
    print(format_pending_text(job_dir))
    return 0


def cli_oku(job_dir: Path) -> int:
    print(format_pending_text(job_dir))
    return 0


def cli_bitti(job_dir: Path, item_id: str, sonuc: str, aciklama: str) -> int:
    if sonuc not in ("uygulandi", "yapilamadi"):
        print("Sonuç 'uygulandi' veya 'yapilamadi' olmalı.", file=sys.stderr)
        return 1
    with _WRITE_LOCK:
        existing = load_durum(job_dir)
        if existing is not None and existing["adim"] is not None:
            adim = existing["adim"]
            mesaj = existing["mesaj"]
            zaman = existing["zaman"] or now_iso()
            islenen = dict(existing["islenen"])
        else:
            cut_map = parse_cut_map(read_json_safe(job_dir / "work" / "cut_map.json"))
            words = load_words(job_dir)
            sahneler = load_sahneler(job_dir)
            adim = guess_step(
                job_dir,
                has_words=words is not None,
                has_cut_map=cut_map is not None,
                has_scenes=sahneler is not None,
            )
            mesaj = ""
            zaman = now_iso()
            islenen = dict(existing["islenen"]) if existing is not None else {}

        islenen[item_id] = {
            "sonuc": sonuc,
            "aciklama": aciklama,
            "zaman": now_iso(),
        }
        payload = {
            "adim": adim,
            "mesaj": mesaj,
            "zaman": zaman,
            "islenen": islenen,
        }
        write_json_atomic(job_dir / "panel" / "durum.json", payload)
    if aciklama:
        print(f"İşlendi: {item_id} -> {sonuc}: {aciklama}")
    else:
        print(f"İşlendi: {item_id} -> {sonuc}")
    return 0


class PanelServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        jobs_root: Path,
        index_path: Path,
        quiet: bool = False,
    ) -> None:
        self.jobs_root = jobs_root
        self.index_path = index_path
        self.quiet = quiet
        super().__init__(server_address, PanelHandler)


class PanelHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: PanelServer

    def log_message(self, format: str, *args: Any) -> None:
        if not self.server.quiet:
            super().log_message(format, *args)

    def _check_security(self, *, require_json: bool = False) -> bool:
        port = self.server.server_port
        allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in allowed_hosts:
            self._send_json(403, {"hata": "Yetkisiz Host başlığı."})
            return False

        origin = self.headers.get("Origin")
        if origin is not None:
            allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
            if origin.strip().lower() not in allowed_origins:
                self._send_json(403, {"hata": "Yetkisiz Origin başlığı."})
                return False

        if require_json:
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json(415, {"hata": "İstek Content-Type: application/json olmalı."})
                return False

        return True

    def _send_json(
        self,
        status: int,
        payload: Any,
        *,
        etag: str | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        if etag is not None:
            self.send_header("ETag", etag)
        if status >= 400:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def _read_json_body(self) -> dict[str, Any] | None:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._send_json(400, {"hata": "İstek gövdesi eksik."})
            return None
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(400, {"hata": "Geçersiz Content-Length."})
            return None
        if length < 0 or length > MAX_POST_BYTES:
            self._send_json(413, {"hata": "İstek gövdesi çok büyük."})
            return None
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"hata": "Geçersiz JSON verisi."})
            return None
        if not isinstance(data, dict):
            self._send_json(400, {"hata": "JSON nesnesi bekleniyor."})
            return None
        return data

    def _etag_matches(self, etag: str) -> bool:
        inm = self.headers.get("If-None-Match")
        if not inm:
            return False
        for token in inm.split(","):
            t = token.strip()
            if t == "*":
                return True
            if t.startswith("W/"):
                t = t[2:].strip()
            if t == etag:
                return True
        return False

    def _serve_file_range(self, file_path: Path, mime: str) -> None:
        try:
            file_size = file_path.stat().st_size
        except OSError:
            self._send_json(404, {"hata": "Dosya okunamadı."})
            return

        range_header = self.headers.get("Range")
        start = 0
        end = file_size - 1
        status = 200

        if range_header is not None:
            rh = range_header.strip()
            if not rh.lower().startswith("bytes=") or "," in rh:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            spec = rh[6:].strip()
            parts = spec.split("-", 1)
            if len(parts) != 2:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start_str, end_str = parts[0].strip(), parts[1].strip()
            try:
                if start_str == "" and end_str != "":
                    suffix_len = int(end_str)
                    if suffix_len <= 0 or file_size == 0:
                        raise ValueError
                    start = max(0, file_size - suffix_len)
                    end = file_size - 1
                elif start_str != "":
                    start = int(start_str)
                    end = int(end_str) if end_str != "" else file_size - 1
                    if start < 0 or end < start or start >= file_size:
                        raise ValueError
                    end = min(end, file_size - 1)
                else:
                    raise ValueError
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206

        length = max(0, end - start + 1) if file_size > 0 else 0
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-cache")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.send_header("Content-Length", str(length))
        self.end_headers()

        if self.command == "HEAD" or length == 0:
            return

        try:
            with file_path.open("rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _serve_audio(self, job_dir: Path) -> None:
        cut_map = parse_cut_map(read_json_safe(job_dir / "work" / "cut_map.json"))
        audio_path = find_audio_file(
            job_dir, cut_map["source"] if cut_map else None, cut_map["kaynak_ms"] if cut_map else 0
        )
        if audio_path is None:
            self._send_json(404, {"hata": "Kaynak ses dosyası bulunamadı."})
            return

        suffix = audio_path.suffix.lower()
        mime = AUDIO_MIME_MAP.get(suffix) or mimetypes.guess_type(str(audio_path))[0] or "application/octet-stream"
        self._serve_file_range(audio_path, mime)

    def _serve_video(self, job_dir: Path, dosya: str) -> None:
        video_path = resolve_job_video(job_dir, dosya)
        if video_path is None:
            self._send_json(404, {"hata": "Video dosyası bulunamadı."})
            return
        self._serve_file_range(video_path, "video/mp4")

    def _serve_efekt(self, job_dir: Path, item_id: str) -> None:
        if not _is_valid_item_id(item_id):
            self._send_json(404, {"hata": "Efekt dosyası bulunamadı."})
            return
        _, efektler = load_efektler(job_dir)
        found = next((e for e in efektler if e["id"] == item_id), None)
        if found is None or not found["path"].is_file():
            self._send_json(404, {"hata": "Efekt dosyası bulunamadı."})
            return
        suffix = found["path"].suffix.lower()
        mime = AUDIO_MIME_MAP.get(suffix) or mimetypes.guess_type(str(found["path"]))[0] or "audio/wav"
        self._serve_file_range(found["path"], mime)

    def _serve_taslak(self, job_dir: Path, item_id: str) -> None:
        if not _is_valid_item_id(item_id):
            self._send_json(404, {"hata": "Taslak dosyası bulunamadı."})
            return
        taslaklar = load_taslaklar(job_dir)
        found = next((t for t in taslaklar if t["id"] == item_id), None)
        if found is None or not found["path"].is_file():
            self._send_json(404, {"hata": "Taslak dosyası bulunamadı."})
            return
        suffix = found["path"].suffix.lower()
        mime = IMAGE_MIME_MAP.get(suffix) or "application/octet-stream"
        self._serve_file_range(found["path"], mime)

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        if not self._check_security(require_json=False):
            return

        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

        if path == "/" or path == "/index.html":
            try:
                html_bytes = self.server.index_path.read_bytes()
            except OSError:
                self._send_json(500, {"hata": "Arayüz dosyası okunamadı."})
                return
            self._send_bytes(200, html_bytes, "text/html; charset=utf-8")
            return

        if path == "/api/isler":
            self._send_json(200, list_jobs(self.server.jobs_root))
            return

        if path == "/api/is":
            ad = (qs.get("ad") or [""])[0]
            job_dir = resolve_job_dir_http(self.server.jobs_root, ad)
            if job_dir is None:
                self._send_json(404, {"hata": "İş bulunamadı."})
                return
            state = build_job_state(job_dir, ad=ad)
            body = json.dumps(state, ensure_ascii=False).encode("utf-8")
            etag = f'"{hashlib.sha256(body).hexdigest()[:24]}"'
            if self._etag_matches(etag):
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                return
            self._send_bytes(
                200,
                body,
                "application/json; charset=utf-8",
                extra_headers={"ETag": etag},
            )
            return

        if path == "/api/ses":
            ad = (qs.get("ad") or [""])[0]
            job_dir = resolve_job_dir_http(self.server.jobs_root, ad)
            if job_dir is None:
                self._send_json(404, {"hata": "İş bulunamadı."})
                return
            self._serve_audio(job_dir)
            return

        if path == "/api/video":
            ad = (qs.get("ad") or [""])[0]
            dosya = (qs.get("dosya") or [""])[0]
            job_dir = resolve_job_dir_http(self.server.jobs_root, ad)
            if job_dir is None:
                self._send_json(404, {"hata": "İş bulunamadı."})
                return
            self._serve_video(job_dir, dosya)
            return

        if path == "/api/efekt":
            ad = (qs.get("ad") or [""])[0]
            item_id = (qs.get("id") or [""])[0]
            job_dir = resolve_job_dir_http(self.server.jobs_root, ad)
            if job_dir is None:
                self._send_json(404, {"hata": "İş bulunamadı."})
                return
            self._serve_efekt(job_dir, item_id)
            return

        if path == "/api/taslak":
            ad = (qs.get("ad") or [""])[0]
            item_id = (qs.get("id") or [""])[0]
            job_dir = resolve_job_dir_http(self.server.jobs_root, ad)
            if job_dir is None:
                self._send_json(404, {"hata": "İş bulunamadı."})
                return
            self._serve_taslak(job_dir, item_id)
            return

        self._send_json(404, {"hata": "Sayfa bulunamadı."})

    def do_POST(self) -> None:
        if not self._check_security(require_json=True):
            return

        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path not in ("/api/kurgu", "/api/not", "/api/vazgec", "/api/oge"):
            self._send_json(404, {"hata": "Uç nokta bulunamadı."})
            return

        data = self._read_json_body()
        if data is None:
            return

        ad = data.get("ad")
        if not isinstance(ad, str):
            self._send_json(404, {"hata": "İş bulunamadı."})
            return
        job_dir = resolve_job_dir_http(self.server.jobs_root, ad)
        if job_dir is None:
            self._send_json(404, {"hata": "İş bulunamadı."})
            return

        if path == "/api/kurgu":
            if "kalan" not in data:
                self._send_json(400, {"hata": "Kalan listesi eksik."})
                return
            status, body = apply_kurgu(job_dir, data.get("kalan"))
            self._send_json(status, body)
            return

        if path == "/api/not":
            sahne = data.get("sahne")
            metin = data.get("metin")
            kaynak_ms = data.get("kaynak_ms") if "kaynak_ms" in data else None
            if not isinstance(metin, str) or (sahne is not None and not isinstance(sahne, str)):
                self._send_json(400, {"hata": "Sahne ve not metni gerekli."})
                return
            status, body = apply_not(job_dir, sahne, metin, kaynak_ms=kaynak_ms)
            self._send_json(status, body)
            return

        if path == "/api/oge":
            status, body = apply_oge(
                job_dir,
                data.get("tur"),
                data.get("hedef"),
                data.get("degisim"),
            )
            self._send_json(status, body)
            return

        if path == "/api/vazgec":
            item_id = data.get("id")
            if not isinstance(item_id, str) or not item_id.strip():
                self._send_json(400, {"hata": "Müdahale kimliği eksik."})
                return
            status, body = apply_vazgec(job_dir, item_id.strip())
            self._send_json(status, body)
            return


def create_server(
    jobs_root: Path = DEFAULT_JOBS_DIR,
    port: int = DEFAULT_PORT,
    *,
    index_path: Path | None = None,
    quiet: bool = False,
) -> PanelServer:
    idx = index_path or (Path(__file__).resolve().parent / "index.html")
    return PanelServer((DEFAULT_HOST, port), Path(jobs_root), idx, quiet=quiet)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Kurgu Paneli sunucusu ve komut satırı aracı")
    parser.add_argument(
        "--jobs",
        default=str(DEFAULT_JOBS_DIR),
        help=f"İş klasörü kökü (varsayılan: {DEFAULT_JOBS_DIR})",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Sunucu portu (varsayılan: {DEFAULT_PORT})",
    )

    sub = parser.add_subparsers(dest="komut")

    p_durum = sub.add_parser("durum", help="Kurgucunun adımını bildirir ve bekleyen müdahaleleri yazar")
    p_durum.add_argument("is_arg", help="İş adı veya tam klasör yolu")
    p_durum.add_argument("adim", help="Adım kimliği (dinle, kes, planla, sahneler, render, kontrol, bitti)")
    p_durum.add_argument("mesaj", nargs="?", default="", help="Kısa durum mesajı")
    p_durum.add_argument("--jobs", default=argparse.SUPPRESS)

    p_oku = sub.add_parser("oku", help="Bekleyen müdahaleleri düz metin yazdırır")
    p_oku.add_argument("is_arg", help="İş adı veya tam klasör yolu")
    p_oku.add_argument("--jobs", default=argparse.SUPPRESS)

    p_bitti = sub.add_parser("bitti", help="Bir müdahaleyi işlendi olarak işaretler")
    p_bitti.add_argument("is_arg", help="İş adı veya tam klasör yolu")
    p_bitti.add_argument("id", help="Müdahale kimliği")
    p_bitti.add_argument("sonuc", choices=["uygulandi", "yapilamadi"], help="Sonuç")
    p_bitti.add_argument("aciklama", nargs="?", default="", help="Kısa açıklama")
    p_bitti.add_argument("--jobs", default=argparse.SUPPRESS)

    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = build_arg_parser()
    args = parser.parse_args(argv)
    jobs_root = Path(args.jobs)

    if args.komut in ("durum", "oku", "bitti"):
        job_dir = resolve_job_dir_cli(jobs_root, args.is_arg)
        if job_dir is None:
            print(f"İş klasörü bulunamadı: {args.is_arg}", file=sys.stderr)
            return 1
        if args.komut == "durum":
            return cli_durum(job_dir, args.adim, args.mesaj)
        if args.komut == "oku":
            return cli_oku(job_dir)
        return cli_bitti(job_dir, args.id, args.sonuc, args.aciklama)

    server = create_server(jobs_root=jobs_root, port=args.port)
    print(f"Kurgu Paneli çalışıyor: http://{DEFAULT_HOST}:{server.server_port}/")
    print(f"İş klasörü: {jobs_root}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
