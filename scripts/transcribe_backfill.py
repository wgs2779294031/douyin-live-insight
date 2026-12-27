#!/usr/bin/env python
"""按主播与日期把已闭合 FLV 转为可恢复的 speech_<tag>_<date>.jsonl。

--list 和 --verify 仅读。--all 或 --tag/--date 补缺；--force 完成前保留旧结果。
每句 ts 为分片墙钟加 off 秒，seg 指向原片，dur 为句长。模型选择见 load_model。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from scripts.local_installation import bootstrap_entry, installed_layout
bootstrap_entry()
from file_lock import FileLock
from scripts.local_context import activate_customer_environment, load_customer_context
from scripts import transcript_results as durable

CUSTOMER = load_customer_context()
activate_customer_environment(CUSTOMER)

# 模型缓存/下载走国内源（必须在 import huggingface_hub 之前设）
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")


def _fix_stdio() -> None:
    """保留控制台编码，避免打印 GBK 不支持的状态符号时中断任务。"""
    for stream in (sys.stdout, sys.stderr):
        with suppress(AttributeError, ValueError, OSError):
            stream.reconfigure(errors="replace")   # type: ignore[attr-defined]


def _tee_log(path: Path) -> None:
    """无 shell 重定向时也把 stdout 和 stderr 追加到日志。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a", encoding="utf-8", buffering=1)
    except OSError:
        return

    class _Tee:
        def __init__(self, *streams: Any) -> None:
            self.streams = [s for s in streams if s is not None]

        def write(self, s: str) -> int:
            for st in self.streams:
                with suppress(Exception):
                    st.write(s)
            return len(s)

        def flush(self) -> None:
            for st in self.streams:
                with suppress(Exception):
                    st.flush()

        def isatty(self) -> bool:
            return False

        def __getattr__(self, name: str) -> Any:
            return getattr(self.streams[0], name)

    sys.stdout = _Tee(sys.stdout, fh)   # type: ignore[assignment]
    sys.stderr = _Tee(sys.stderr, fh)   # type: ignore[assignment]


_run_lock: Optional[FileLock] = None


def _release_run_lock() -> None:
    global _run_lock
    if _run_lock is not None:
        _run_lock.release()
        _run_lock = None


def _acquire_run_lock() -> bool:
    """定时任务与下播即转争用同一把锁，非阻塞。"""
    global _run_lock
    if _run_lock is not None:
        return False
    lock = FileLock(DATA / ".transcribe.run", timeout=0)
    if not lock.acquire(blocking=False):
        log("⏭ 已有转写进程在跑，本次退出以免并发写坏进度")
        return False
    _run_lock = lock
    import atexit
    atexit.register(_release_run_lock)
    return True

DATA = Path(CUSTOMER["data"]) if CUSTOMER else ROOT / "data"
LOCAL_MODEL = ROOT / "models" / "faster-whisper-small" if CUSTOMER else Path(r"D:/wb-bin/models/faster-whisper-small")
FFMPEG_CANDIDATES = [os.environ.get("FFMPEG_PATH")] if installed_layout() is not None else [
    os.environ.get("FFMPEG_PATH"),
    None if CUSTOMER else r"D:/wb-bin/ffmpeg/bin/ffmpeg.exe",
    shutil.which("ffmpeg"),
]


def find_ffmpeg() -> Optional[str]:
    installed = installed_layout()
    if installed is not None:
        selected = installed["ffmpeg"]
        return str(selected) if selected.is_file() else None
    for c in FFMPEG_CANDIDATES:
        if c and Path(c).exists():
            return str(c)
    return None


def log(msg: str) -> None:
    print("[%s] %s" % (datetime.now().strftime("%H:%M:%S"), msg), flush=True)


# ------------------------------------------------------------------ 目录发现
def list_audio_dirs(tag: Optional[str] = None, date: Optional[str] = None) -> List[Path]:
    out = []
    for d in sorted(DATA.glob("audio_*_*")):
        if not d.is_dir():
            continue
        # audio_<tag>_<YYYY-MM-DD>
        try:
            dtag, ddate = dir_tag_date(d)
            datetime.strptime(ddate, "%Y-%m-%d")
        except Exception:
            continue
        if (not tag or dtag == tag) and (not date or ddate == date):
            out.append(d)
    return out


def dir_tag_date(d: Path) -> Tuple[str, str]:
    return d.name[len("audio_"):-11], d.name[-10:]


# ------------------------------------------------------------------ ffmpeg
def extract_flac(ffmpeg: str, src: Path, dst: Path) -> bool:
    """兼容只有 FLAC 编码器的精简版 ffmpeg。"""
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
           "-vn", "-ac", "1", "-ar", "16000", "-f", "flac", str(dst)]
    try:
        cp = subprocess.run(cmd, capture_output=True, timeout=300,
                            encoding="utf-8", errors="replace",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return False
    if cp.returncode != 0 or not dst.exists() or dst.stat().st_size < 1024:
        log("  ⚠️ ffmpeg 抽音频失败 %s: %s" % (src.name, (cp.stderr or "")[:160]))
        return False
    return True


# ------------------------------------------------------------------ 转写
MODEL_FILES = ("model.bin", "config.json", "tokenizer.json")


def is_local_path(value: str) -> bool:
    # C://models is a Windows path. Do not probe network or drive-relative URIs.
    return (bool(value.strip()) and not value.startswith(("\\\\", "//"))
            and (not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", value) or bool(re.match(r"^[A-Za-z]:[\\/]", value))))


def _local_model_directory(value: str, source: str) -> str:
    if not is_local_path(value):
        raise ValueError("%s 必须指向本地模型目录，不能留空或使用网络地址" % source)
    try:
        directory = Path(value).expanduser()
        valid_directory = directory.is_dir()
        missing = [name for name in MODEL_FILES if not (directory / name).is_file()
                   or (directory / name).stat().st_size == 0] if valid_directory else []
    except (OSError, ValueError, RuntimeError):
        raise ValueError("%s 本地模型目录无法访问，拒绝回退下载" % source) from None
    if not valid_directory:
        raise ValueError("%s 指定的本地模型目录不存在或不是目录" % source)
    if missing:
        # faster-whisper 缺 tokenizer.json 时会 from_pretrained；仅 local_files_only 不够。
        raise ValueError("%s 本地模型缺少非空文件：%s" % (source, ", ".join(missing)))
    return str(directory)


def _is_explicit_local_model(value: str) -> bool:
    # An unprefixed org/model may be a Hugging Face ID. Use ./org/model to
    # unambiguously request a relative local path, including when it is missing.
    if re.match(r"^[A-Za-z]:", value) or value.startswith(("/", "\\", "~", "./", "../")) or "\\" in value:
        return True
    try:
        return Path(value).exists()
    except (OSError, ValueError):
        raise ValueError("--model 路径无法访问，拒绝回退下载") from None


def load_model(model_arg: str, device: str = "cpu", compute_type: str = "int8", *,
               num_workers: Optional[int] = None, cpu_threads: Optional[int] = None):
    path = model_arg
    local_source = ""
    if model_arg == "auto":
        if "WB_ASR_MODEL" in os.environ:
            path, local_source = os.environ["WB_ASR_MODEL"].strip(), "WB_ASR_MODEL"
        elif CUSTOMER:
            path, local_source = str(LOCAL_MODEL), "customer local model"
        else:
            path = str(LOCAL_MODEL) if LOCAL_MODEL.exists() else "small"
    elif _is_explicit_local_model(model_arg):
        local_source = "--model"
    if local_source:
        path = _local_model_directory(path, local_source)
    from faster_whisper import WhisperModel
    log("加载模型 %s（%s/%s）…" % (path, device, compute_type))
    t0 = time.time()
    options = {"local_files_only": True} if local_source else {}
    if num_workers is not None:
        options["num_workers"] = num_workers
    if cpu_threads is not None:
        options["cpu_threads"] = cpu_threads
    try:
        m = WhisperModel(path, device=device, compute_type=compute_type, **options)
    except Exception as exc:
        if local_source:
            raise RuntimeError("%s 本地模型加载失败，未回退或下载其他模型" % local_source) from exc
        raise
    log("模型就绪，用时 %.1fs" % (time.time() - t0))
    return m


def decode_audio_16k_mono(path: Path):
    """直接用 PyAV 解码为单声道 16k float32，兼容不再支持 metadata_errors 的版本。"""
    import av
    import numpy as np

    with av.open(str(path)) as container:
        if not container.streams.audio:
            raise RuntimeError("无音频轨")
        res = av.AudioResampler(format="s16", layout="mono", rate=16000)

        def samples(frame):
            return (out.to_ndarray().reshape(-1) for out in res.resample(frame))

        pcm_parts = [part for frame in container.decode(container.streams.audio[0]) for part in samples(frame)]
        with suppress(Exception):
            pcm_parts.extend(samples(None))
    if not pcm_parts:
        raise RuntimeError("解不出音频帧")
    pcm = np.concatenate(pcm_parts)
    return pcm.astype("float32") / 32768.0


try:                      # 繁→简（whisper 中文偶尔吐繁体；缺包不影响主流程）
    import zhconv
except Exception:         # pragma: no cover
    zhconv = None


def to_simplified(text: str) -> str:
    if not zhconv or not text:
        return text
    try:
        return zhconv.convert(text, "zh-cn")
    except Exception:
        return text


DEFAULT_PROMPT = ("以下是普通话直播内容，请用简体中文输出。常见词：专业、院校、就业、考研、"
                  "公费师范生、提前批、调剂、保研、志愿填报、分数、位次。")


def transcribe_audio(model, path: Path, prompt: str = DEFAULT_PROMPT):
    pcm = decode_audio_16k_mono(path)
    audio_sec = len(pcm) / 16000.0
    segments, info = model.transcribe(
        pcm, language="zh", task="transcribe",
        initial_prompt=prompt or None,
        beam_size=5, vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500},
        condition_on_previous_text=False,   # 分段独立，防幻觉滚雪球
        without_timestamps=False,
    )
    out = []
    for s in segments:
        text = (s.text or "").strip()
        if not text:
            continue
        out.append({"start": round(float(s.start), 2), "end": round(float(s.end), 2),
                    "text": to_simplified(text)})
    return out, audio_sec


def recognize_with_fallback(model, source, *args, ffmpeg, temp_dir):
    """主进程和补录共用解码流程。仅在直接识别失败后查找 ffmpeg、创建临时文件。"""
    try:
        return transcribe_audio(model, source, *args)
    except Exception as error:
        executable = ffmpeg(error)
        if not executable:
            raise RuntimeError("ffmpeg 兜底不可用或抽取失败") from error
        with tempfile.TemporaryDirectory(prefix="decode-", dir=temp_dir()) as work:
            target = Path(work) / "audio.flac"
            if not extract_flac(executable, source, target):
                raise RuntimeError("ffmpeg 兜底不可用或抽取失败") from error
            return transcribe_audio(model, target, *args)


class TranscriptionError(RuntimeError):
    def __init__(self, completed: int, failed: List[str]) -> None:
        self.completed = completed
        self.failed = failed
        super().__init__("%d 项未完成（分片或投影），保留材料供明确重试" % len(failed))


class _LazyModel:
    """A projection-only repair must not load a model or locate ffmpeg."""
    def __init__(self, name, device, compute_type):
        self.settings = name, device, compute_type
        self.model = None

    def get(self):
        if self.model is None:
            self.model = load_model(*self.settings)
        return self.model


def _directory_status(folder):
    status = durable.directory_status(DATA, folder)
    tag, day = dir_tag_date(folder)
    legacy = (DATA / ("speech_%s_%s.jsonl" % (tag, day)),
              folder / ".transcribed.json", folder / ".transcribed.json.rebuild.pending")
    if not status and any(path.exists() or path.is_symlink() for path in legacy):
        raise durable.ResultError("legacy_conflict")
    return status


def transcribe_dir(model, d: Path, ffmpeg: Optional[str], force: bool, model_name: str,
                  prompt: str = DEFAULT_PROMPT) -> int:
    lazy = isinstance(model, _LazyModel)

    def fallback(error):
        log("  ⚠️ 直接解码失败（%s），转 ffmpeg 兜底" % str(error)[:80])
        return find_ffmpeg() if lazy else ffmpeg

    def recognize(path):
        return recognize_with_fallback(model.get() if lazy else model, path, prompt,
                                       ffmpeg=fallback, temp_dir=lambda: d)

    with durable.writer(DATA):
        completed, failed, repairs = 0, [], []
        for item in _directory_status(d):
            name = item["name"]
            if not force and item["audio_cleaned"] and item["state"] == "projection_pending":
                # Only the directory projection needs repair. Recheck the cleanup proof afterwards.
                repairs.append(name)
                continue
            result = durable.process_segment(DATA, d, name, recognize, model_name, force=force)
            completed += bool(result.get("completed_now"))
            if result.get("state") not in durable.ACCEPTED_STATES:
                failed.append(name)
                log("  ✗ %s: %s" % (name, result.get("reason", result.get("state", "unknown"))))
        try:
            projection = durable.rebuild_projection(DATA, d)
            if not projection.get("projection_ready"):
                failed.append("projection:" + projection.get("reason", "unconfirmed"))
            else:
                for name in repairs:
                    if not durable.cleaned_history(durable.validate_success(DATA, d, name)):
                        failed.append(name)
        except (OSError, ValueError) as error:
            failed.append("projection:" + str(error))
        if failed:
            raise TranscriptionError(completed, failed)
        log("  ✓ 本次提交%d片，兼容投影已验证；未提交片不计成功" % completed)
        return completed


def _print_status(item, directory=None):
    """The read-only commands share one public row and one completion rule."""
    row = {key: value for key, value in item.items() if key != "closed"}
    print(json.dumps(row if directory is None else dict(directory=directory, **row), ensure_ascii=False))
    return item["history_usable"] is True


def verify_speech(tag: Optional[str], date: Optional[str]) -> int:
    """Read-only source/result/projection verification, never format-only success."""
    ok, known = True, set()
    for folder in list_audio_dirs(tag, date):
        folder_tag, folder_date = dir_tag_date(folder)
        known.add("speech_%s_%s.jsonl" % (folder_tag, folder_date))
        try:
            for item in _directory_status(folder):
                if not _print_status(item):
                    ok = False
        except (OSError, ValueError) as error:
            print("来源/结果无法验证：%s" % error)
            ok = False
    for path in DATA.glob("speech_*.jsonl"):
        if ((not tag or path.name.startswith("speech_%s_" % tag))
                and (not date or path.stem.endswith(date)) and path.name not in known):
            print("legacy_conflict: 未确认来源的旧speech保留，不能作为完成或清理依据：%s" % path.name)
            ok = False
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="录制分片 → 主播原话 jsonl")
    ap.add_argument("--tag", default=None)
    ap.add_argument("--date", default=None)
    ap.add_argument("--all", action="store_true", help="处理所有 audio_* 目录")
    ap.add_argument("--list", action="store_true", help="只列待转清单")
    ap.add_argument("--verify", action="store_true", help="体检已产出的 speech_*.jsonl")
    ap.add_argument("--force", action="store_true", help="重做（重建 speech 文件）")
    ap.add_argument("--model", default="auto", help="auto=WB_ASR_MODEL/旧本地 small；显式模型名或路径优先")
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--compute-type", default="int8")
    ap.add_argument("--prompt", default=DEFAULT_PROMPT, help="引导词（压繁体/补领域词），传空串关闭")
    args = ap.parse_args()

    if args.verify:
        return verify_speech(args.tag, args.date)

    dirs = list_audio_dirs(args.tag, args.date)
    if not dirs:
        print("没有匹配的 audio_* 目录")
        return 0

    if args.list:
        total_pending = 0
        for d in dirs:
            try:
                status = _directory_status(d)
            except (OSError, ValueError) as exc:
                log("无法列出来源/结果状态（材料保留）：%s" % exc)
                return 1
            for item in status:
                total_pending += not _print_status(item, directory=d.name)
        print("未确认完成合计 %d 片（含来源未知/投影待恢复；不自动派发）" % total_pending)
        return 0

    if not (args.all or args.tag or args.date):
        ap.error("需要 --tag / --date / --all 之一（或用 --list 先看）")

    try:
        if not _acquire_run_lock():
            log("busy: 未取得全局writer，本次没有分片完成结论")
            return 3
    except OSError as exc:
        log("⛔ 无法取得转写锁，未开始转写：%s" % exc)
        return 2

    try:
        model = _LazyModel(args.model, args.device, args.compute_type)
        model_name = args.model if args.model != "auto" else os.environ.get("WB_ASR_MODEL", str(LOCAL_MODEL))
        grand = 0
        failed_dirs = 0
        for d in dirs:
            tag, date = dir_tag_date(d)
            log("▶ %s / %s" % (tag, date))
            try:
                grand += transcribe_dir(model, d, None, args.force, model_name, args.prompt)
            except TranscriptionError as exc:
                grand += exc.completed
                failed_dirs += 1
                log("  ✗ %s" % exc)
            except durable.WriterBusy:
                log("busy: 未取得全局writer，无完成结论")
                return 3
            except (OSError, ValueError) as exc:
                failed_dirs += 1
                log("  ✗ 转写未完成，原进度保留：%s" % exc)
        if failed_dirs:
            log("未全部完成，本次转写 %d 片，%d 个目录失败（退出码 1）" % (grand, failed_dirs))
            return 1
        log("完成，本次转写 %d 片" % grand)
        return 0
    finally:
        _release_run_lock()


if __name__ == "__main__":
    _fix_stdio()
    _tee_log(DATA / "transcribe.log")
    sys.exit(main())
