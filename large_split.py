#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""large_split.py —— 大文件检测、流式切块与分块上传（git / GitHub API / Aliyun Codeup）。

为什么需要它
------------
git_logic.py 的 --max-commit-size 只按“文件”装桶，单个文件不可再分：
一个 5GB 文件始终自成一段，普通 git 推送又会被 GitHub 的 100MiB 单文件上限、
2GiB 单次 pack 上限挡死。所以超大单文件必须做“文件级切块”。

设计目标
--------
* 内存恒定：按 READ_BLOCK（默认 4MiB）逐段读写，永不把整文件读进内存。
* 本地占用可控：块文件写完立即上传，成功即删；生产者受 --cache-budget 限流，
  本地通常只保留“在传块 + 少量排队块”（默认 800MiB 预算）。
* 可恢复：每块完成立即原子写 state.json；中断后重跑同一条命令会跳过已完成块。
* 不污染源目录：git 后端在 --work-dir 下为每块建临时仓库，推送完立即删除，
  源目录不会出现 .git；--backend release 走 GitHub Releases API，完全不碰 git 仓库。
* 多线程：--workers N 个块并行上传；失败按 --retry 重试，成功后回收缓存腾出预算。
* 可审计：每块 commit message 自带原始文件名/大小/整文件 SHA-256/块号/原始块哈希/
  存储哈希与压缩方式；全部完成后另推/另传 large-split.json + RESTORE.md 清单，
  状态文件丢了也能用 restore --manifest-ref 还原。
* 后端解耦：切块/压缩/状态与传输分离，UploadBackend 接口现有
  git / release（GitHub Releases）/ github（GitHub Contents API）/
  codeup（阿里云 Codeup，直接复用 aliyun_git.py）。

GitHub 限制（决定默认参数）
--------------------------
* 普通 git 推送单文件 >100MiB 会被拒绝  → git 后端块默认 100MiB，硬上限 100MiB。
* Releases 单个资产 ≤2GiB               → release 后端块默认 900MiB，硬上限 1900MiB。
* 单次 push 的 pack ≤2GiB               → 每块单独 push，天然规避。

压缩
----
先做“值不值得压”的检测（魔数 / 扩展名 / Shannon 熵 / zlib 采样试压），
已压缩或高熵数据直接跳过压缩；可压缩数据默认 zstd（更快更好），未安装则回退 gzip。
压缩是“逐块流式”的，不增加内存与本地磁盘峰值。

常用示例
--------
    # 1) 只看检测报告（文件或目录）
    python large_split.py detect D:/gcode/part.gcode
    python large_split.py detect D:/gcode --threshold 100mb

    # 2) 只切块到本地（不联网），产出 part.gcode.part.0001 ...
    python large_split.py split D:/gcode/part.gcode --out D:/gcode/parts --chunk-size 900mb

    # 3) 切块 + 多线程推到 git 仓库（每块一个 refs/heads/large-split/<key>/0001）
    python large_split.py upload D:/gcode/part.gcode ^
        --remote https://user:ghp_xxx@github.com/owner/repo.git ^
        --backend git --chunk-size 90mb --workers 3

    # 4) 几 GB 单文件：走 Releases（每块 ≤2GB，并发上传，无需 .git）
    python large_split.py upload D:/data/model.bin ^
        --remote https://user:ghp_xxx@github.com/owner/repo.git ^
        --backend release --chunk-size 900mb --workers 3

    # 4b) GitHub Contents API（无 Release，块 ≤75MB，提交到专用分支）
    python large_split.py upload D:/data/model.bin ^
        --remote https://user:ghp_xxx@github.com/owner/repo.git ^
        --backend github --chunk-size 40mb --workers 3

    # 4c) 阿里云 Codeup（复用 aliyun_git.py；≤50MB 走 OpenAPI，>50MB 自动走 LFS）
    python large_split.py upload D:/data/model.bin ^
        --backend codeup --chunk-size 512mb --workers 3 --cache-budget 1600mb

    # 5) 还原并逐块 + 全文件校验
    python large_split.py restore D:/gcode/part.gcode --out D:/tmp/part.gcode ^
        --remote https://user:ghp_xxx@github.com/owner/repo.git

    # 6) 查看状态（很小的 JSON，可随仓库一起提交）
    python large_split.py status D:/gcode/part.gcode
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import logging
import lzma
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlparse, urlunparse
from urllib.request import (HTTPRedirectHandler, ProxyHandler, Request,
                            build_opener)

try:  # 可选依赖：没有 zstandard 时自动回退 gzip
    import zstandard as zstd
except ImportError:  # pragma: no cover - 取决于运行环境
    zstd = None


LOGGER = logging.getLogger("LargeSplit")

READ_BLOCK = 4 * 1024 * 1024          # 流式读写块大小
SAMPLE_SIZE = 1024 * 1024             # 熵 / 试压采样大小
GIT_CHUNK_DEFAULT = 100 * 1024 ** 2   # GitHub 只拒绝 >100MiB，等于 100MiB 可用
GIT_CHUNK_LIMIT = 100 * 1024 ** 2
RELEASE_CHUNK_DEFAULT = 900 * 1024 ** 2
RELEASE_CHUNK_LIMIT = 1900 * 1024 ** 2
GITHUB_CONTENT_CHUNK_DEFAULT = 74 * 1000 * 1000   # 75MB 安全线：base64 后请求体 <100MB
GITHUB_CONTENT_CHUNK_LIMIT = 74 * 1000 * 1000
CODEUP_CHUNK_DEFAULT = 512 * 1024 ** 2          # >50MB 自动走 Git LFS
CODEUP_CHUNK_LIMIT = 2048 * 1024 ** 2           # LFS 单对象上限按 2GiB 控制
DEFAULT_CACHE_BUDGET = 800 * 1024 ** 2
STATE_VERSION = 1

COMPRESS_SUFFIX = {"none": "", "zstd": ".zst", "xz": ".xz", "gzip": ".gz"}

# 清单文件：任何一块的 commit 都指向它，里面是完整的分块/还原信息
MANIFEST_FILE = "large-split.json"
MANIFEST_DOC = "RESTORE.md"

# 已是压缩 / 媒体格式的魔数：再压没有收益
MAGIC_TYPES = (
    (b"PK\x03\x04", "zip"),
    (b"PK\x05\x06", "zip"),
    (b"PK\x07\x08", "zip"),
    (b"7z\xbc\xaf\x27\x1c", "7z"),
    (b"Rar!\x1a\x07", "rar"),
    (b"\x1f\x8b", "gzip"),
    (b"\xfd7zXZ\x00", "xz"),
    (b"\x28\xb5\x2f\xfd", "zstd"),
    (b"BZh", "bzip2"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpeg"),
    (b"GIF8", "gif"),
    (b"RIFF", "riff"),
    (b"\x00\x00\x00\x18ftyp", "mp4"),
    (b"\x00\x00\x00\x1cftyp", "mp4"),
    (b"\x00\x00\x00 ftyp", "mp4"),
    (b"\x1aE\xdf\xa3", "mkv"),
    (b"OggS", "ogg"),
    (b"ID3", "mp3"),
    (b"fLaC", "flac"),
    (b"%PDF-", "pdf"),
    (b"SQLite format 3\x00", "sqlite"),
    (b"PAR1", "parquet"),
)

COMPRESSED_TYPES = {
    "zip", "7z", "rar", "gzip", "xz", "zstd", "bzip2", "png", "jpeg", "gif",
    "riff", "mp4", "mkv", "ogg", "mp3", "flac", "pdf", "sqlite", "parquet",
}

COMPRESSED_EXTS = {
    ".zip", ".7z", ".rar", ".gz", ".tgz", ".xz", ".txz", ".zst", ".bz2",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".mkv", ".mov", ".avi",
    ".mp3", ".flac", ".ogg", ".pdf", ".docx", ".xlsx", ".pptx", ".apk",
    ".jar", ".whl", ".nupkg", ".sqlite", ".db",
}


class SplitError(RuntimeError):
    """可预期的业务错误：打印后以非 0 退出。"""


class FatalUploadError(SplitError):
    """不可重试的硬限制（仓库容量、配额等），应立即停止整个上传。"""


def is_hard_limit_error(error: BaseException) -> bool:
    text = str(error).lower()
    markers = ("[413]", "capacity of your repository",
               "exceeded the recommended threshold", "quota exceeded",
               "storage limit", "仓库容量", "容量已满")
    return any(marker in text for marker in markers)


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

VERBOSE_LEVEL = 2


def debug_network() -> bool:
    """-v 3 时输出类似 curl -vvv 的连接/请求/响应详情。"""
    return VERBOSE_LEVEL >= 3


_URL_CRED = re.compile(r"(https?://[^/\s:@]+:)[^@\s]+@")
_AUTH_HEADER = re.compile(r"(?i)(authorization\s*:\s*(?:basic|token|bearer)\s+)\S+")


def strip_shell_wrapping(value: str, label: str) -> str:
    """容忍从 cmd/PowerShell 粘贴时带进来的反引号或成对引号。"""
    text = (value or "").strip()
    while len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    if "`" in text:
        LOGGER.warning(f"{label} 含有反引号（cmd/PowerShell 里反引号不是引号），已自动去掉")
        text = text.replace("`", "").strip()
    return text


def redact_text(text: str) -> str:
    text = _AUTH_HEADER.sub(r"\1***", text)
    return _URL_CRED.sub(r"\1***@", text)


def setup_logging(verbosity: int) -> None:
    global VERBOSE_LEVEL
    VERBOSE_LEVEL = verbosity
    levels = {0: logging.ERROR, 1: logging.WARNING, 2: logging.INFO, 3: logging.DEBUG}
    level = levels.get(verbosity, logging.DEBUG)
    handler = _LiveStreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(
        fmt="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    LOGGER.setLevel(level)
    LOGGER.handlers[:] = [handler]
    LOGGER.propagate = False
    if verbosity >= 3:
        # requests / urllib3（Codeup 后端）的连接池、请求行、响应头详情
        for name in ("urllib3", "urllib3.connectionpool", "requests"):
            extra = logging.getLogger(name)
            extra.setLevel(logging.DEBUG)
            extra.handlers[:] = [handler]
            extra.propagate = False


ACTIVE_LIVE: "LiveProgress | None" = None
_LIVE_IO_LOCK = threading.Lock()


class _LiveStreamHandler(logging.StreamHandler):
    """日志输出前在同一把锁内擦掉速度行，避免速度尾巴粘到日志后面。"""

    def emit(self, record: logging.LogRecord) -> None:
        with _LIVE_IO_LOCK:
            live = ACTIVE_LIVE
            if live is not None:
                try:
                    live.clear_line_locked()
                except Exception:
                    pass
            super().emit(record)


def fmt_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds >= 3600:
        return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"
    if seconds >= 60:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds}s"


class LiveProgress:
    """把所有并发块的上传统计汇总到同一行，原地刷新，避免多行交错。"""

    def __init__(self, total_chunks: int, total_bytes: int, done_chunks: int,
                 serialized: bool = False):
        self.total_chunks = max(1, total_chunks)
        self.total_bytes = max(0, total_bytes)
        self.done_chunks = done_chunks
        self.serialized = serialized
        self.inflight = 0
        self.sent = 0
        self.byte_hook = False
        self.started = time.time()
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True,
                                       name="ls-progress")
        self.stream = sys.stdout
        try:
            self.is_tty = bool(self.stream.isatty())
        except Exception:
            self.is_tty = False
        self.line_len = 0
        self.speed = 0.0
        self._sample_time = self.started
        self._sample_sent = 0
        self._last_print = 0.0

    # --- 统计接口（多线程调用） ---
    def add(self, count: int) -> None:
        if count <= 0:
            return
        with self.lock:
            self.sent += count
            now = time.time()
            elapsed = now - self._sample_time
            if elapsed >= 0.4:
                sample = (self.sent - self._sample_sent) / elapsed
                self.speed = sample if self.speed <= 0 else self.speed * 0.6 + sample * 0.4
                self._sample_time = now
                self._sample_sent = self.sent

    def start_chunk(self) -> None:
        with self.lock:
            self.inflight += 1

    def chunk_end(self) -> None:
        with self.lock:
            self.inflight = max(0, self.inflight - 1)

    def chunk_done(self, stored_size: int) -> None:
        with self.lock:
            self.done_chunks += 1
        if not self.byte_hook:
            self.add(stored_size or 0)

    # --- 展示 ---
    def start(self) -> None:
        global ACTIVE_LIVE
        ACTIVE_LIVE = self
        self.thread.start()

    def stop(self) -> None:
        global ACTIVE_LIVE
        self.stop_event.set()
        if self.thread.is_alive():
            self.thread.join(timeout=2)
        ACTIVE_LIVE = None
        self.clear_line()
        if self.is_tty:
            try:
                self.stream.write("\n")
                self.stream.flush()
            except Exception:
                pass

    def clear_line(self) -> None:
        with _LIVE_IO_LOCK:
            self.clear_line_locked()

    def clear_line_locked(self) -> None:
        if not self.is_tty or not self.line_len:
            return
        try:
            self.stream.write("\r" + " " * self.line_len + "\r")
            self.stream.flush()
        except Exception:
            pass
        self.line_len = 0

    def _run(self) -> None:
        while not self.stop_event.wait(0.5):
            self._render()

    def _render(self) -> None:
        with self.lock:
            inflight = self.inflight
            sent = self.sent
            done = self.done_chunks
            speed = self.speed
        elapsed = max(time.time() - self.started, 1e-6)
        average = sent / elapsed
        if self.serialized and inflight > 1:
            concurrency = f"并发 {inflight}（实际 1，{inflight - 1} 个等提交锁）"
        else:
            concurrency = f"并发 {inflight}"
        text = (f"⏫ {concurrency} | 当前 {human_bytes(speed)}/s | "
                f"平均 {human_bytes(average)}/s | 本次已传 {human_bytes(sent)} | "
                f"块 {done}/{self.total_chunks}（{done / self.total_chunks:.1%}）")
        if speed > 0 and done < self.total_chunks:
            remain = self.total_bytes * (self.total_chunks - done) / self.total_chunks
            text += f" | 剩余约 {fmt_duration(remain / speed)}"
        with _LIVE_IO_LOCK:
            if self.is_tty:
                padded = text.ljust(max(self.line_len, len(text)))
                try:
                    self.stream.write("\r" + padded)
                    self.stream.flush()
                except Exception:
                    return
                self.line_len = len(padded)
                return
            # 非终端（重定向/日志文件）每 5 秒输出一行完整状态
            now = time.time()
            if now - self._last_print >= 5:
                self._last_print = now
                try:
                    self.stream.write(text + "\n")
                    self.stream.flush()
                except Exception:
                    pass


def human_bytes(value: float) -> str:
    units = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")
    index = 0
    while value >= 1024 and index < len(units) - 1:
        value /= 1024
        index += 1
    return f"{int(value)} {units[index]}" if index == 0 else f"{value:.2f} {units[index]}"


def parse_size_str(value: str | int | None, default: int | None = None) -> int | None:
    if value is None or value == "":
        return default
    if isinstance(value, int):
        return value
    text = str(value).strip().lower()
    multiplier = 1
    for suffix, factor in (("gib", 1024 ** 3), ("gb", 1024 ** 3), ("g", 1024 ** 3),
                           ("mib", 1024 ** 2), ("mb", 1024 ** 2), ("m", 1024 ** 2),
                           ("kib", 1024), ("kb", 1024), ("k", 1024), ("b", 1), ("", 1)):
        if text.endswith(suffix):
            text = text[: -len(suffix)] if suffix else text
            multiplier = factor
            break
    try:
        return int(float(text) * multiplier)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"无法解析大小: {value}") from error


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def redact_url(value: str) -> str:
    if not value:
        return value
    try:
        parsed = urlparse(value)
    except ValueError:
        return value
    if not parsed.scheme or "@" not in parsed.netloc:
        return value
    userinfo, host = parsed.netloc.rsplit("@", 1)
    user = userinfo.split(":", 1)[0]
    return urlunparse(parsed._replace(netloc=f"{user}:***@{host}"))


def scrub(text: str, remote: str) -> str:
    """git/HTTP 的错误输出可能回显完整 URL，落日志前把凭据替换掉。"""
    if not text or not remote or "://" not in remote:
        return text
    return text.replace(remote, redact_url(remote))


def state_key(source: Path) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", source.name).strip("-.")[:48] or "file"
    digest = hashlib.sha1(
        os.path.normcase(str(source)).encode("utf-8", "surrogateescape")
    ).hexdigest()[:10]
    return f"{base}-{digest}"


def entropy_bits(sample: bytes) -> float:
    if not sample:
        return 0.0
    total = len(sample)
    return -sum((count / total) * math.log2(count / total)
                for count in Counter(sample).values())


# ---------------------------------------------------------------------------
# 检测：类型 / 熵 / 压缩收益
# ---------------------------------------------------------------------------

def sniff_magic(head: bytes) -> str:
    for magic, name in MAGIC_TYPES:
        if head.startswith(magic):
            return name
    return ""


def sample_regions(fp, size: int, sample: int = SAMPLE_SIZE) -> list[bytes]:
    offsets = {0}
    if size > sample:
        offsets.add(max(0, (size - sample) // 2))
        offsets.add(max(0, size - sample))
    regions = []
    for offset in sorted(offsets):
        fp.seek(offset)
        data = fp.read(min(sample, size - offset))
        if data:
            regions.append(data)
    return regions


def judge_compression(type_name: str, suffix: str, entropy: float,
                      ratio: float) -> tuple[bool, str]:
    if type_name in COMPRESSED_TYPES:
        return False, f"类型 {type_name} 本身已是压缩/媒体格式"
    if suffix in COMPRESSED_EXTS:
        return False, f"扩展名 {suffix} 已是压缩格式"
    if entropy >= 7.5:
        return False, f"样本熵 {entropy:.2f} bit/byte ≥ 7.5，疑似已压缩或加密"
    if ratio >= 0.9:
        return False, f"zlib 采样试压比 {ratio:.1%} ≥ 90%，压缩收益很低"
    return True, f"样本熵 {entropy:.2f} bit/byte，zlib 试压比 {ratio:.1%}，压缩有收益"


def inspect_file(path: Path) -> dict:
    size = path.stat().st_size
    with open(path, "rb") as fp:
        head = fp.read(64)
        regions = sample_regions(fp, size)
    type_name = sniff_magic(head) or (path.suffix.lower().lstrip(".") or "unknown")
    suffix = path.suffix.lower()
    entropy = max((entropy_bits(region) for region in regions), default=0.0)
    raw_total = sum(len(region) for region in regions)
    packed_total = sum(len(zlib.compress(region, 6)) for region in regions)
    ratio = packed_total / raw_total if raw_total else 1.0
    worth, reason = judge_compression(type_name, suffix, entropy, ratio)
    return {
        "path": str(path),
        "size": size,
        "type": type_name,
        "entropy": round(entropy, 3),
        "sample_ratio": round(ratio, 4),
        "worth_compress": worth,
        "reason": reason,
    }


def recommended_backend(size: int) -> tuple[str, str]:
    if size <= 0:
        return "git", "空文件"
    if size > RELEASE_CHUNK_LIMIT:
        return "release", "单块上限 2GiB，超大文件只能走 Releases / 外部存储"
    if size > 1024 ** 3:
        return "release", "单文件 >1GiB，Releases 资产数更少、没有 git 分支污染"
    return "git", "块 ≤100MiB 时普通 git 推送即可，不需要 LFS 配额"


def print_detect_report(info: dict, chunk_size: int | None = None) -> None:
    size = info["size"]
    backend, why = recommended_backend(size)
    default_chunk = GIT_CHUNK_DEFAULT if backend == "git" else RELEASE_CHUNK_DEFAULT
    effective_chunk = chunk_size or default_chunk
    chunks = max(1, math.ceil(size / effective_chunk)) if size else 0
    print(f"文件      : {info['path']}")
    print(f"大小      : {human_bytes(size)} ({size} 字节)")
    print(f"类型      : {info['type']}（魔数/扩展名判断）")
    print(f"样本熵    : {info['entropy']} bit/byte（≥7.5 视为已压缩/加密）")
    print(f"试压比    : {info['sample_ratio']:.1%}（zlib level 6，头/中/尾各 ≤1MiB）")
    print(f"压缩建议  : {'值得压缩' if info['worth_compress'] else '不要压缩'} —— {info['reason']}")
    print(f"切块建议  : {human_bytes(effective_chunk)}/块，共 {chunks} 块")
    print(f"上传后端  : {backend} —— {why}")


def detect_path(target: Path, threshold: int, top: int, full_sha: bool) -> int:
    if target.is_file():
        info = inspect_file(target)
        if full_sha:
            digest = hashlib.sha256()
            with open(target, "rb") as fp:
                while True:
                    block = fp.read(READ_BLOCK)
                    if not block:
                        break
                    digest.update(block)
            info["sha256"] = digest.hexdigest()
        print_detect_report(info)
        if full_sha:
            print(f"SHA-256   : {info['sha256']}")
        return 0
    if not target.is_dir():
        raise SplitError(f"路径不存在: {target}")

    found: list[tuple[int, Path]] = []
    for dirpath, dirnames, filenames in os.walk(target):
        # 跳过 .git 与裸仓库（remote.git）内部对象，它们不是待上传的业务数据。
        dirnames[:] = [name for name in dirnames
                       if name != ".git" and not name.endswith(".git")]
        for name in filenames:
            path = Path(dirpath) / name
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                file_size = path.stat().st_size
            except OSError:
                continue
            if file_size >= threshold:
                found.append((file_size, path))
    found.sort(key=lambda item: item[0], reverse=True)
    if not found:
        LOGGER.info(f"未发现 ≥ {human_bytes(threshold)} 的文件: {target}")
        return 0

    total = sum(file_size for file_size, _ in found)
    LOGGER.info(f"目录 {target} 中 ≥ {human_bytes(threshold)} 的文件有 {len(found)} 个，"
                f"合计 {human_bytes(total)}")
    print(f"{'大小':>12} | {'类型':<8} | {'熵':>5} | {'试压比':>7} | {'压缩':<6} | 路径")
    print("-" * 100)
    for file_size, path in found[:top]:
        info = inspect_file(path)
        print(f"{human_bytes(file_size):>12} | {info['type'][:8]:<8} | "
              f"{info['entropy']:>5.2f} | {info['sample_ratio']:>6.1%} | "
              f"{'是' if info['worth_compress'] else '否':<6} | {path}")
    if len(found) > top:
        print(f"... 其余 {len(found) - top} 个文件省略（--top 可调）")
    backend, why = recommended_backend(found[0][0])
    print(f"\n最大文件建议后端: {backend} —— {why}")
    return 0


# ---------------------------------------------------------------------------
# 压缩 / 解压（逐块流式，内存恒定）
# ---------------------------------------------------------------------------

def new_compressor(algo: str, zstd_level: int):
    if algo == "none":
        return None
    if algo == "zstd":
        if zstd is None:
            raise SplitError("未安装 zstandard（pip install zstandard），或改用 --compress gzip/xz")
        return zstd.ZstdCompressor(level=zstd_level, threads=0).compressobj()
    if algo == "xz":
        return lzma.LZMACompressor(format=lzma.FORMAT_XZ, preset=6)
    if algo == "gzip":
        return zlib.compressobj(6, zlib.DEFLATED, 31)
    raise SplitError(f"未知压缩算法: {algo}")


def new_decompressor(algo: str):
    if algo == "none":
        return None
    if algo == "zstd":
        if zstd is None:
            raise SplitError("状态文件记录的是 zstd 压缩，但当前环境未安装 zstandard")
        return zstd.ZstdDecompressor().decompressobj()
    if algo == "xz":
        return lzma.LZMADecompressor(format=lzma.FORMAT_XZ)
    if algo == "gzip":
        return zlib.decompressobj(31)
    raise SplitError(f"未知压缩算法: {algo}")


def resolve_compression(requested: str, info: dict) -> str:
    if requested != "auto":
        if requested == "zstd" and zstd is None:
            raise SplitError("未安装 zstandard（pip install zstandard），或改用 --compress gzip/xz")
        return requested
    if not info["worth_compress"]:
        LOGGER.info(f"跳过压缩：{info['reason']}")
        return "none"
    if zstd is not None:
        LOGGER.info(f"自动选择 zstd（{info['reason']}）")
        return "zstd"
    LOGGER.warning(f"未安装 zstandard，回退 gzip（{info['reason']}）；"
                   "安装后可更快且压缩率更高：pip install zstandard")
    return "gzip"


def cut_chunk(source: Path, entry: dict, dest: Path, algo: str, zstd_level: int,
              whole_hasher=None) -> dict:
    """从 source 的 offset 读取 size 字节，流式压缩写入 dest，返回校验信息。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp = dest.with_name(dest.name + ".tmp")
    raw_hash = hashlib.sha256()
    stored_hash = hashlib.sha256()
    stored_size = 0
    codec = new_compressor(algo, zstd_level)
    try:
        with open(source, "rb") as src, open(temp, "wb") as out:
            src.seek(entry["offset"])
            remaining = entry["size"]
            while remaining > 0:
                data = src.read(min(READ_BLOCK, remaining))
                if not data:
                    raise SplitError(
                        f"源文件在 {entry['offset'] + entry['size'] - remaining} 处提前结束，"
                        "文件可能已被修改")
                remaining -= len(data)
                raw_hash.update(data)
                if whole_hasher is not None:
                    whole_hasher.update(data)
                payload = data if codec is None else codec.compress(data)
                if payload:
                    out.write(payload)
                    stored_hash.update(payload)
                    stored_size += len(payload)
            if codec is not None:
                tail = codec.flush()
                if tail:
                    out.write(tail)
                    stored_hash.update(tail)
                    stored_size += len(tail)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, dest)
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise
    return {
        "sha256": raw_hash.hexdigest(),
        "stored_sha256": stored_hash.hexdigest(),
        "stored_size": stored_size,
        "path": str(dest),
    }


# ---------------------------------------------------------------------------
# 状态文件：很小的 JSON，原子写入，可随仓库提交
# ---------------------------------------------------------------------------

class StateFile:
    def __init__(self, path: Path):
        self.path = path
        self.data: dict = {}
        self._lock = threading.Lock()

    def read(self) -> dict | None:
        if not self.path.is_file():
            return None
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            LOGGER.warning(f"状态文件无法解析，将重建: {error}")
            return None

    def init(self, **fields) -> None:
        self.data = {
            "version": STATE_VERSION,
            "created": now_iso(),
            "updated": now_iso(),
            **fields,
        }
        self.save()

    def save(self) -> None:
        with self._lock:
            self._write_locked()

    def _write_locked(self) -> None:
        self.data["updated"] = now_iso()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + ".tmp")
        payload = json.dumps(self.data, ensure_ascii=False, indent=1)
        with open(temp, "w", encoding="utf-8", newline="\n") as fp:
            fp.write(payload)
            fp.write("\n")
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(temp, self.path)

    def entry(self, index: int) -> dict:
        return self.data["chunks"][index - 1]

    def update(self, index: int, **fields) -> dict:
        with self._lock:
            item = self.data["chunks"][index - 1]
            item.update(fields)
            item["updated"] = now_iso()
            self._write_locked()
            return dict(item)

    def set_global(self, **fields) -> None:
        with self._lock:
            self.data.update(fields)
            self._write_locked()


def build_entries(size: int, chunk_size: int, key: str, suffix: str,
                  ref_prefix: str) -> list[dict]:
    total = max(1, math.ceil(size / chunk_size))
    entries = []
    for index in range(1, total + 1):
        offset = (index - 1) * chunk_size
        entries.append({
            "index": index,
            "offset": offset,
            "size": min(chunk_size, size - offset),
            "name": f"{key}.part.{index:04d}{suffix}",
            "ref": f"refs/heads/{ref_prefix}/{index:04d}",
            "status": "pending",
            "attempts": 0,
            "sha256": None,
            "stored_sha256": None,
            "stored_size": None,
            "path": None,
            "asset_url": None,
            "download_url": None,
            "web_url": None,
            "remote_path": None,
        })
    return entries


def prepare_state(state: StateFile, source: Path, size: int, mtime_ns: int,
                  chunk_size: int, compression: str, backend: str, key: str,
                  entries_factory, reset: bool,
                  allow_backend_change: bool = True) -> dict:
    existing = None if reset else state.read()
    carried_sha = None
    if existing and existing.get("version") == STATE_VERSION:
        previous_backend = existing.get("backend")
        differences = []
        if existing.get("size") != size:
            differences.append(f"size {existing.get('size')} → {size}")
        if existing.get("chunk_size") != chunk_size:
            differences.append(f"chunk_size {existing.get('chunk_size')} → {chunk_size}")
        if existing.get("compression") != compression:
            differences.append(f"compression {existing.get('compression')} → {compression}")
        backend_changed = (allow_backend_change and backend and previous_backend
                           and previous_backend != backend)
        if differences or backend_changed:
            reason = "；".join(differences) or f"backend {previous_backend} → {backend}"
            uploaded = sum(1 for item in existing["chunks"]
                           if item.get("status") == "uploaded")
            if uploaded:
                raise SplitError(f"源文件/切块参数/后端与已有状态不一致（{reason}），"
                                 f"且已有 {uploaded} 块上传完成。为避免远端出现两套块，"
                                 "请确认后加 --reset 重新开始。")
            LOGGER.warning(f"切块参数或后端变化（{reason}），无已上传块，自动重建状态")
            if existing.get("size") == size:
                carried_sha = existing.get("sha256")   # 源文件没变，沿用整文件哈希
            existing = None
        else:
            if existing.get("mtime_ns") != mtime_ns:
                LOGGER.warning("源文件 mtime 变化但大小一致，按原状态继续（如需重切加 --reset）")
            state.data = existing
            LOGGER.info(f"续传状态: {state.path}（已完成 "
                        f"{sum(1 for item in existing['chunks'] if item.get('status') == 'uploaded')}"
                        f"/{len(existing['chunks'])} 块）")
            return existing
    state.init(source=str(source), size=size, mtime_ns=mtime_ns,
               chunk_size=chunk_size, compression=compression, backend=backend,
               key=key, sha256=carried_sha, remote_hint="",
               chunks=entries_factory())
    return state.data


def redact_url_keep_user(value: str) -> str:
    """状态文件里只保留可公开的地址（去掉密码/ token），避免把凭据写进仓库。"""
    if not value:
        return ""
    try:
        parsed = urlparse(value)
    except ValueError:
        return ""
    if not parsed.scheme or "@" not in parsed.netloc:
        return value
    userinfo, host = parsed.netloc.rsplit("@", 1)
    user = userinfo.split(":", 1)[0]
    return urlunparse(parsed._replace(netloc=f"{user}@{host}"))


def hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fp:
        while True:
            block = fp.read(READ_BLOCK)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def state_path_for(state_dir: Path, source: Path) -> Path:
    return state_dir / f"{state_key(source)}.json"


def load_state_for(source: Path, state_dir: Path) -> dict:
    path = state_path_for(state_dir, source)
    data = StateFile(path).read()
    if not data:
        raise SplitError(f"找不到状态文件: {path}（先执行 upload/split）")
    if data.get("source") and os.path.normcase(data["source"]) != os.path.normcase(str(source)):
        LOGGER.warning(f"状态记录的源路径是 {data['source']}，当前是 {source}")
    return data


# ---------------------------------------------------------------------------
# git 后端：每块一个临时仓库 → push 一个独立 ref → 删除临时仓库
# ---------------------------------------------------------------------------

def find_git(explicit: str | None) -> str:
    candidates = [explicit, os.environ.get("GIT"), os.environ.get("GIT_PATH"),
                  shutil.which("git.exe" if os.name == "nt" else "git"),
                  shutil.which("git")]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(candidate)
    raise SplitError("找不到 git 可执行文件：用 --git 指定，或设置 GIT_PATH")


def git_env() -> dict:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"   # 多线程里绝不能弹交互式认证
    env["GIT_FLUSH"] = "1"
    if debug_network():
        env["GIT_CURL_VERBOSE"] = "1"       # 类似 curl -vvv 的连接/请求/响应头
        env["GIT_TRACE"] = "1"
        env["GIT_TRACE_CURL_NO_DATA"] = "1"  # 绝不把包正文打进日志
    return env


def run_git(git: str, args: list[str], cwd: Path | str | None = None,
            timeout: int | None = None) -> subprocess.CompletedProcess:
    if debug_network():
        LOGGER.debug(f"$ git {redact_text(' '.join(args))}")
    try:
        result = subprocess.run([git, *args], cwd=cwd, env=git_env(),
                                capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired as error:
        result = subprocess.CompletedProcess([git, *args], 124,
                                             stdout=error.stdout or "",
                                             stderr=f"timeout after {timeout}s")
    except OSError as error:
        result = subprocess.CompletedProcess([git, *args], 127, stdout="", stderr=str(error))
    if debug_network():
        for line in ((result.stdout or "") + (result.stderr or "")).splitlines():
            if line.strip():
                LOGGER.debug(f"  {redact_text(line)}")
    return result


def git_or_fail(git: str, args: list[str], cwd: Path, timeout: int | None = None) -> str:
    result = run_git(git, args, cwd=cwd, timeout=timeout)
    if result.returncode != 0:
        raise SplitError(f"git {' '.join(args[:3])} 失败: "
                         f"{(result.stderr or result.stdout or '').strip()[-800:]}")
    return result.stdout


def network_config(proxy: str) -> list[str]:
    config = ["-c", "http.connectTimeout=45",
              "-c", "http.lowSpeedLimit=1000",
              "-c", "http.lowSpeedTime=30"]
    if proxy:
        config[0:0] = ["-c", f"http.proxy={proxy}"]
    return config


def link_or_copy(chunk_path: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(chunk_path, target)
    except OSError:
        shutil.copy2(chunk_path, target)


def manifest_payload(data: dict) -> dict:
    """去掉本机缓存路径、错误与凭据，得到可公开/可跨机器还原的清单。"""
    payload = json.loads(json.dumps(data, ensure_ascii=False))
    for secret in ("token", "proxy", "remote"):
        payload.pop(secret, None)
    for item in payload.get("chunks", []):
        item.pop("path", None)
        item.pop("error", None)
    return payload


def build_restore_doc(payload: dict) -> str:
    backend = payload.get("backend", "git")
    total = len(payload.get("chunks", []))
    lines = [
        f"# {Path(payload.get('source', '')).name} 分块还原说明",
        "",
        f"- 原始文件: `{payload.get('source')}`",
        f"- 原始大小: {payload.get('size')} 字节（{human_bytes(payload.get('size') or 0)}）",
        f"- 整文件 SHA-256: `{payload.get('sha256') or '未记录'}`",
        f"- 分块: {total} 块 × {human_bytes(payload.get('chunk_size') or 0)}，"
        f"压缩 {payload.get('compression')}，后端 {backend}",
        "",
        "## 一条命令还原",
        "",
        "```bash",
        "python large_split.py restore <原文件路径> \\",
        "  --remote <仓库地址> --out <输出文件>",
        "```",
        "",
        "## 清单丢失时（git 后端）",
        "",
        "```bash",
        "python large_split.py restore --out <输出文件> \\",
        f"  --remote <仓库地址> --manifest-ref refs/heads/"
        f"{payload.get('ref_prefix') or 'large-split/<key>'}/manifest",
        "```",
        "",
        "## 分块明细",
        "",
        "| # | 原始大小 | 原始 SHA-256 | 块文件 | ref / asset |",
        "|---|---|---|---|---|",
    ]
    for item in payload.get("chunks", []):
        lines.append(
            f"| {item['index']} | {item.get('size')} | `{item.get('sha256') or '-'}` | "
            f"`{item['name']}` | `{item.get('ref') or item.get('asset_name') or ''}` |")
    lines += ["", "逐块校验 sha256，再按编号顺序解压/拼接即可还原。", ""]
    return "\n".join(lines)


def print_locations(data: dict, backend: str, impl, remote: str, total: int) -> None:
    """打印项目地址；如果只切了一块，再打印该文件的直接下载地址。"""
    lines = []
    try:
        if backend == "codeup":
            domain = getattr(impl, "domain", "") or data.get("domain", "")
            org = getattr(impl, "org_id", "") or data.get("org_id", "")
            repo = getattr(impl, "repo_name", "") or data.get("repo_name", "")
            branch = getattr(impl, "branch", "") or data.get("branch", "")
            web = (getattr(impl, "web_url", "") or data.get("web_url")
                   or f"https://{domain}/codeup/{org}/{repo}")
            lines.append(f"项目地址 : {web}")
            root = getattr(impl, "root", "") or f"large-split/{data.get('key', '')}"
            lines.append(f"分块目录 : {web}/tree/{branch}/{root}")
            if total == 1:
                entry = data["chunks"][0]
                path = entry.get("remote_path") or entry["name"]
                lines.append(f"文件地址 : {web}/blob/{branch}/{path}")
            else:
                samples = sorted({0, total // 2, total - 1})
                for index in samples:
                    entry = data["chunks"][index]
                    path = entry.get("remote_path") or entry["name"]
                    lines.append(f"分块样本 : {web}/blob/{branch}/{path}")
        elif backend == "release":
            owner, repo = impl.owner, impl.repo
            lines.append(f"项目地址 : https://github.com/{owner}/{repo}/releases/tag/{impl.tag}")
            if total == 1:
                entry = data["chunks"][0]
                lines.append(f"文件地址 : {entry.get('download_url') or entry.get('asset_url') or '-'}")
        elif backend == "github":
            owner, repo = impl.owner, impl.repo
            lines.append(f"项目地址 : https://github.com/{owner}/{repo}/tree/"
                         f"{impl.branch}/{impl.root}")
            if total == 1:
                entry = data["chunks"][0]
                path = entry.get("remote_path") or f"{impl.root}/{entry['name']}"
                lines.append("文件地址 : https://raw.githubusercontent.com/"
                             f"{owner}/{repo}/{impl.branch}/{quote(path)}")
        else:
            lines.append(f"仓库地址 : {redact_url(remote) or '-'}")
            try:
                owner, repo, _ = parse_github_remote(remote, "x")
                lines.append(f"网页入口 : https://github.com/{owner}/{repo}")
                if total == 1:
                    entry = data["chunks"][0]
                    ref = (entry.get("ref") or "").replace("refs/heads/", "")
                    lines.append("文件地址 : https://raw.githubusercontent.com/"
                                 f"{owner}/{repo}/{ref}/{quote(entry['name'])}")
            except SplitError:
                pass
    except (KeyError, TypeError):
        return
    prefix = data.get("ref_prefix") or ""
    if backend == "git" and prefix:
        lines.append(f"清单     : refs/heads/{prefix}/manifest")
    elif data.get("manifest"):
        lines.append(f"清单     : {data['manifest']}")
    if lines:
        print("\n".join(lines))


def rmtree_force(path: Path | str | None) -> None:
    """Windows 上 git 对象是只读的，rmtree 会静默失败；这里先改权限再删。"""
    if not path:
        return
    target = Path(path)
    if not target.exists():
        return

    def onerror(func, failed_path, _exc_info):
        try:
            os.chmod(failed_path, 0o700)
            func(failed_path)
        except Exception:
            pass

    shutil.rmtree(target, onerror=onerror)


def chunk_commit_body(cfg, entry: dict) -> str:
    """commit message 自带还原所需的全部关键信息。"""
    backend = getattr(cfg, "backend", "")
    if backend == "git":
        manifest_loc = f"refs/heads/{cfg.ref_prefix}/manifest ({MANIFEST_FILE})"
    elif backend in ("github", "codeup"):
        manifest_loc = f"large-split/{cfg.key}/{MANIFEST_FILE}（分支 {cfg.branch}）"
    else:
        manifest_loc = f"Release 资产 {cfg.key}.manifest.json"
    return "\n".join([
        f"large-split {entry['index']:04d}/{cfg.total_chunks:04d}: "
        f"{cfg.source_name} ({human_bytes(cfg.total_size)})",
        f"原始文件: {cfg.source_name}",
        f"原始大小: {cfg.total_size} 字节",
        f"整文件 SHA-256: {cfg.whole_sha or '见清单（本次未记录）'}",
        f"块: {entry['index']}/{cfg.total_chunks} offset={entry['offset']} "
        f"raw_size={entry['size']}",
        f"块 SHA-256: {entry['sha256']}",
        f"存储: {entry['name']} size={entry['stored_size']} "
        f"sha256={entry['stored_sha256']} compression={cfg.compression}",
        f"清单: {manifest_loc}",
        "还原: python large_split.py restore <原文件路径> --remote <仓库> --out <输出>",
    ])


def git_upload_chunk(cfg, entry: dict, chunk_path: Path) -> dict:
    """把单块作为独立提交推到独立 ref；每块一个临时仓库，成功/失败都清理。"""
    git = cfg.git
    last_error = ""
    for attempt in range(1, cfg.retry + 1):
        repo_dir = Path(tempfile.mkdtemp(prefix="ls-repo-", dir=cfg.work_dir))
        try:
            git_or_fail(git, ["init", "-q"], repo_dir)
            link_or_copy(chunk_path, repo_dir / entry["name"])
            git_or_fail(git, ["add", "-A"], repo_dir)
            git_or_fail(git, ["-c", "user.name=large-split",
                              "-c", "user.email=large-split@localhost",
                              "commit", "-q", "-m", chunk_commit_body(cfg, entry)],
                        repo_dir)
            push = run_git(git, network_config(cfg.proxy) +
                           ["push", "--progress", cfg.remote,
                            f"HEAD:{entry['ref']}"],
                           cwd=repo_dir, timeout=cfg.timeout)
            if push.returncode == 0:
                return {"status": "uploaded", "attempts": attempt, "ref": entry["ref"]}
            last_error = scrub((push.stderr or push.stdout or "").strip()[-800:], cfg.remote)
            lowered = last_error.lower()
            # 连接在提交确认阶段被重置时，远端 ref 可能已经创建；
            # 用 ls-remote 对比本地 HEAD，避免把已成功的块当失败重传 100MB。
            try:
                local_sha = git_or_fail(git, ["rev-parse", "HEAD"], repo_dir).strip()
                probe = run_git(git, network_config(cfg.proxy) +
                                ["ls-remote", cfg.remote, entry["ref"]],
                                cwd=repo_dir, timeout=min(cfg.timeout, 60))
                remote_sha = ""
                if probe.returncode == 0:
                    for line in (probe.stdout or "").splitlines():
                        parts = line.split()
                        if len(parts) >= 2 and parts[1] == entry["ref"]:
                            remote_sha = parts[0]
                            break
                if remote_sha and remote_sha == local_sha:
                    LOGGER.info(f"✅ [{entry['index']:04d}] 远端已存在该 ref"
                                f"（连接在确认阶段被重置，按成功处理）")
                    return {"status": "uploaded", "attempts": attempt, "ref": entry["ref"]}
            except SplitError:
                pass
            transient_markers = (
                "empty reply from server", "connection was reset", "connection reset",
                "recv failure", "send failure", "could not connect",
                "connection timed out", "operation timed out", "unexpected eof",
                "ssl_connect", "tls", "broken pipe",
            )
            fatal_markers = (
                "invalid username or token", "bad credentials", "permission denied",
                "403", "repository not found", "invalid username or password",
            )
            is_transient = any(token in lowered for token in transient_markers)
            # “Empty reply / 连接重置”时 git 常附带 Authentication failed，
            # 这类是网络层中断，不能当权限问题直接放弃，应重试。
            if not is_transient and any(token in lowered for token in fatal_markers):
                raise SplitError(f"git 推送被拒绝（认证/权限问题，不重试）: {cfg.redacted}\n"
                                 f"{last_error}\n"
                                 "提示：确认 token 有效；--remote 请用双引号包住，"
                                 "不要把反引号或尖括号一起粘进去。")
            if is_transient:
                LOGGER.warning(f"第 {entry['index']:04d} 块网络中断（{attempt}/{cfg.retry}）: "
                               f"{last_error.splitlines()[-1] if last_error else '未知错误'}")
            else:
                LOGGER.warning(f"第 {entry['index']:04d} 块推送失败（{attempt}/{cfg.retry}）: "
                               f"{last_error.splitlines()[-1] if last_error else '未知错误'}")
        finally:
            rmtree_force(repo_dir)
        if attempt < cfg.retry:
            time.sleep(min(30, 2 ** attempt))
    raise SplitError(f"第 {entry['index']:04d} 块推送失败（已重试 {cfg.retry} 次）: {last_error}")


def git_push_manifest(cfg, data: dict) -> str:
    """把所有块的清单 + 还原说明推到一个独立 manifest 分支（可重复覆盖）。"""
    payload = manifest_payload(data)
    payload.setdefault("ref_prefix", cfg.ref_prefix)
    repo_dir = Path(tempfile.mkdtemp(prefix="ls-manifest-", dir=cfg.work_dir))
    ref = f"refs/heads/{cfg.ref_prefix}/manifest"
    try:
        git_or_fail(cfg.git, ["init", "-q"], repo_dir)
        (repo_dir / MANIFEST_FILE).write_text(
            json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        (repo_dir / MANIFEST_DOC).write_text(build_restore_doc(payload), encoding="utf-8")
        git_or_fail(cfg.git, ["add", "-A"], repo_dir)
        message = "\n".join([
            f"large-split manifest: {cfg.source_name} ({human_bytes(cfg.total_size)})",
            f"分块: {cfg.total_chunks} × {human_bytes(payload.get('chunk_size') or 0)}"
            f" | 压缩 {payload.get('compression')}",
            f"整文件 SHA-256: {payload.get('sha256') or '未记录'}",
            f"清单: {MANIFEST_FILE} / {MANIFEST_DOC}",
        ])
        git_or_fail(cfg.git, ["-c", "user.name=large-split",
                              "-c", "user.email=large-split@localhost",
                              "commit", "-q", "-m", message], repo_dir)
        push = run_git(cfg.git, network_config(cfg.proxy) +
                       ["push", "--progress", cfg.remote, f"+HEAD:{ref}"],
                       cwd=repo_dir, timeout=cfg.timeout)
        if push.returncode != 0:
            raise SplitError(scrub((push.stderr or push.stdout or "").strip()[-500:], cfg.remote))
        return ref
    finally:
        rmtree_force(repo_dir)


class UploadBackend:
    """上传后端接口：切块/压缩/状态与网络传输完全解耦。

    新后端只需实现三个方法：
    * ensure()                       : 一次性准备（建 Release、探测仓库等）
    * upload(entry, chunk_path)      : 上传单块，返回要写回 state 的字段
    * finalize(data)                 : 全部完成后上传清单，返回清单标识
    """

    name = ""
    # 是否能提供字节级上传进度（用于实时速度）；默认按块完成统计
    supports_byte_progress = False

    def is_serialized(self, chunk_size: int) -> bool:
        """该后端在此块大小下是否只能串行上传（--workers 失效）。"""
        return False

    def serialization_hint(self) -> str:
        return ""

    def attach_progress(self, callback) -> None:
        pass

    def detach_progress(self) -> None:
        pass

    def ensure(self) -> None:
        pass

    def upload(self, entry: dict, chunk_path: Path) -> dict:
        raise NotImplementedError

    def download(self, entry: dict, sink) -> None:
        raise NotImplementedError

    def finalize(self, data: dict) -> str:
        return ""


class GitBackend(UploadBackend):
    """git 传输后端：每块一个临时仓库 + 独立 ref，最后补一个 manifest ref。"""

    name = "git"

    def __init__(self, cfg):
        self.cfg = cfg

    def ensure(self) -> None:
        """GitHub 远端：仓库不存在时用 token 自动创建（参考 git/network.py）。"""
        remote = self.cfg.remote
        try:
            owner, repo, token = parse_github_remote(remote, self.cfg.token)
        except SplitError:
            # 本地 bare 仓库或非 github.com：保持原来的推送流程
            return
        api_base = "https://api.github.com"
        timeout = min(self.cfg.timeout, 60)
        status, body = api_request("GET", f"{api_base}/repos/{owner}/{repo}", token,
                                   timeout=timeout, proxy=self.cfg.proxy)
        if status == 200:
            LOGGER.info(f"GitHub 仓库已存在: {owner}/{repo}")
            return
        if status == 401:
            raise SplitError("GitHub token 无效或已过期（401 Bad credentials）："
                             "请重新生成带 repo 权限的 token")
        if status != 404:
            LOGGER.warning(f"查询 GitHub 仓库失败（HTTP {status}），继续尝试推送: "
                           f"{body.decode('utf-8', 'replace')[:200]}")
            return
        status, body = api_request("GET", f"{api_base}/user", token,
                                   timeout=timeout, proxy=self.cfg.proxy)
        login = ""
        if status == 200:
            try:
                login = json.loads(body).get("login", "") or ""
            except ValueError:
                login = ""
        create_url = (f"{api_base}/user/repos"
                      if login and login.lower() == owner.lower()
                      else f"{api_base}/orgs/{owner}/repos")
        status, body = api_request("POST", create_url, token,
                                   {"name": repo, "private": True},
                                   timeout=timeout, proxy=self.cfg.proxy)
        if status in (200, 201):
            LOGGER.info(f"✅ 已自动创建 GitHub 仓库: {owner}/{repo}（private）")
            return
        raise SplitError(f"自动创建 GitHub 仓库 {owner}/{repo} 失败（HTTP {status}）: "
                         f"{body.decode('utf-8', 'replace')[:300]}")

    def upload(self, entry: dict, chunk_path: Path) -> dict:
        return git_upload_chunk(self.cfg, entry, chunk_path)

    def finalize(self, data: dict) -> str:
        ref = git_push_manifest(self.cfg, data)
        LOGGER.info(f"清单已推送: {ref}（{MANIFEST_FILE} / {MANIFEST_DOC}）")
        return ref


# ---------------------------------------------------------------------------
# GitHub Releases 后端：无需 .git，资产 ≤2GiB，可并发上传
# ---------------------------------------------------------------------------

class AuthStrippingRedirect(HTTPRedirectHandler):
    """GitHub 资产下载会 302 到 S3 签名地址；跨域时不能把 Authorization 带过去。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_request is not None:
            old_host = urlparse(req.full_url).netloc
            new_host = urlparse(newurl).netloc
            if old_host != new_host:
                new_request.remove_header("Authorization")
        return new_request


def build_opener_for(proxy: str):
    handler = AuthStrippingRedirect()
    if proxy and proxy.startswith(("http://", "https://")):
        return build_opener(handler, ProxyHandler({"http": proxy, "https": proxy}))
    if proxy:
        LOGGER.warning(f"Release 后端不支持 SOCKS 代理 {proxy.split('://', 1)[0]}://，本次直连")
    return build_opener(handler)


def api_request(method: str, url: str, token: str, payload: dict | None = None,
                timeout: int = 60, proxy: str = "") -> tuple[int, bytes]:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"token {token}",
        "User-Agent": "large_split.py",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=headers, method=method)
    if debug_network():
        LOGGER.debug(f"→ {method} {url}")
        for key, value in headers.items():
            shown = "***" if key.lower() == "authorization" else value
            LOGGER.debug(f"  > {key}: {shown}")
        if payload is not None:
            LOGGER.debug(f"  > JSON body: {len(data)} bytes")
    try:
        with build_opener_for(proxy).open(request, timeout=timeout) as response:
            if debug_network():
                LOGGER.debug(f"← {response.status} {method} {url}")
                for key, value in response.headers.items():
                    LOGGER.debug(f"  < {key}: {value}")
            return response.status, response.read(2 * 1024 * 1024)
    except HTTPError as error:
        if debug_network():
            LOGGER.debug(f"← {error.code} {method} {url}")
            for key, value in error.headers.items():
                LOGGER.debug(f"  < {key}: {value}")
        return error.code, error.read(2 * 1024 * 1024)
    except OSError as error:
        return 0, str(error).encode("utf-8", "replace")


def upload_file_stream(url: str, token: str, file_path: Path, timeout: int,
                       proxy: str) -> tuple[int, bytes]:
    """流式 POST：按 Content-Length 分块发送，900MiB 的块也不会进内存。"""
    parsed = urlparse(url)
    host = parsed.hostname
    port = parsed.port
    path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    if parsed.scheme == "https":
        if proxy and proxy.startswith(("http://", "https://")):
            proxy_parsed = urlparse(proxy)
            connection = http.client.HTTPSConnection(proxy_parsed.hostname,
                                                      proxy_parsed.port or 8080,
                                                      timeout=timeout)
            connection.set_tunnel(host, port or 443)
        else:
            connection = http.client.HTTPSConnection(host, port or 443, timeout=timeout)
    else:
        connection = http.client.HTTPConnection(host, port or 80, timeout=timeout)
    try:
        size = file_path.stat().st_size
        if debug_network():
            LOGGER.debug(f"→ POST {url} （流式 {size} 字节）")
            LOGGER.debug(f"  > Host: {host}")
            LOGGER.debug("  > Authorization: token ***")
            LOGGER.debug(f"  > Content-Type: application/octet-stream")
            LOGGER.debug(f"  > Content-Length: {size}")
        connection.putrequest("POST", path)
        connection.putheader("Accept", "application/vnd.github+json")
        connection.putheader("Authorization", f"token {token}")
        connection.putheader("User-Agent", "large_split.py")
        connection.putheader("Content-Type", "application/octet-stream")
        connection.putheader("Content-Length", str(size))
        connection.endheaders()
        with open(file_path, "rb") as fp:
            while True:
                block = fp.read(READ_BLOCK)
                if not block:
                    break
                connection.send(block)
        response = connection.getresponse()
        if debug_network():
            LOGGER.debug(f"← {response.status} POST {url}")
            for key, value in response.getheaders():
                LOGGER.debug(f"  < {key}: {value}")
        return response.status, response.read(2 * 1024 * 1024)
    finally:
        connection.close()


class ReleaseBackend(UploadBackend):
    """在指定 GitHub 仓库的一个 release 下，把每块作为一个资产上传。"""

    name = "release"

    def __init__(self, cfg):
        self.cfg = cfg
        owner, repo, token = parse_github_remote(cfg.remote, cfg.token)
        self.owner, self.repo, self.token = owner, repo, token
        self.api_base = "https://api.github.com"
        self.tag = f"large-split-{cfg.key}"
        self.release_id = None
        self.upload_url = None

    def _api(self, method: str, path: str, payload: dict | None = None) -> tuple[int, bytes]:
        return api_request(method, f"{self.api_base}{path}", self.token, payload,
                           timeout=min(self.cfg.timeout, 120), proxy=self.cfg.proxy)

    def ensure(self) -> None:
        self._api("GET", f"/repos/{self.owner}/{self.repo}")
        status, body = self._api("GET", f"/repos/{self.owner}/{self.repo}/releases/tags/{self.tag}")
        if status == 404:
            status, body = self._api("POST", f"/repos/{self.owner}/{self.repo}/releases", {
                "tag_name": self.tag,
                "name": self.tag,
                "body": "large_split.py 分块资产（按 part 编号顺序拼接后校验 sha256）",
            })
        if status not in (200, 201):
            raise SplitError(f"创建/查询 Release 失败（HTTP {status}）: "
                             f"{body.decode('utf-8', 'replace')[:500]}")
        release = json.loads(body)
        self.release_id = release["id"]
        self.upload_url = release["upload_url"].split("{", 1)[0]
        LOGGER.info(f"Release 就绪: {self.tag} (id={self.release_id})")

    def _delete_asset(self, name: str) -> None:
        status, body = self._api(
            "GET", f"/repos/{self.owner}/{self.repo}/releases/{self.release_id}/assets?per_page=100")
        if status != 200:
            return
        for asset in json.loads(body):
            if asset.get("name") == name:
                self._api("DELETE", f"/repos/{self.owner}/{self.repo}/releases/assets/{asset['id']}")
                LOGGER.warning(f"删除同名旧资产后重传: {name}")
                return

    def _upload_named(self, name: str, path: Path) -> dict:
        url = f"{self.upload_url}?name={quote(name)}"
        status, body = upload_file_stream(url, self.token, path,
                                          timeout=self.cfg.timeout, proxy=self.cfg.proxy)
        if status == 422:
            self._delete_asset(name)
            status, body = upload_file_stream(url, self.token, path,
                                              timeout=self.cfg.timeout, proxy=self.cfg.proxy)
        if status not in (200, 201):
            raise SplitError(f"资产 {name} 上传失败（HTTP {status}）: "
                             f"{body.decode('utf-8', 'replace')[:500]}")
        return json.loads(body)

    def upload(self, entry: dict, chunk_path: Path) -> dict:
        asset = self._upload_named(entry["name"], chunk_path)
        return {"status": "uploaded", "attempts": 1, "asset_url": asset.get("url"),
                "download_url": asset.get("browser_download_url"),
                "asset_name": asset.get("name")}

    def finalize(self, data: dict) -> str:
        payload = manifest_payload(data)
        payload.setdefault("ref_prefix", self.cfg.ref_prefix)
        temp = Path(tempfile.mkdtemp(prefix="ls-manifest-", dir=self.cfg.work_dir))
        try:
            json_path = temp / f"{self.cfg.key}.manifest.json"
            doc_path = temp / f"{self.cfg.key}.RESTORE.md"
            json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n",
                                 encoding="utf-8")
            doc_path.write_text(build_restore_doc(payload), encoding="utf-8")
            self._upload_named(json_path.name, json_path)
            self._upload_named(doc_path.name, doc_path)
            LOGGER.info(f"清单已上传: {json_path.name} / {doc_path.name}")
            return json_path.name
        finally:
            rmtree_force(temp)

    def download(self, entry: dict, sink) -> None:
        asset_url = entry.get("asset_url")
        if not asset_url:
            raise SplitError(f"状态里缺少第 {entry['index']:04d} 块的资产地址，无法下载")
        request = Request(asset_url, headers={
            "Accept": "application/octet-stream",
            "Authorization": f"token {self.token}",
            "User-Agent": "large_split.py",
        })
        with build_opener_for(self.cfg.proxy).open(request, timeout=self.cfg.timeout) as response:
            while True:
                block = response.read(READ_BLOCK)
                if not block:
                    break
                sink(block)


def parse_github_remote(remote: str, token_override: str | None) -> tuple[str, str, str]:
    parsed = urlparse(remote)
    if parsed.scheme not in ("http", "https") or parsed.hostname != "github.com":
        raise SplitError("release 后端只支持 https://github.com/<owner>/<repo>.git")
    path = parsed.path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    if len(parts) < 2:
        raise SplitError("无法从远程地址解析 owner/repo")
    owner, repo = parts[0], parts[1]
    token = (token_override or os.environ.get("GITHUB_TOKEN")
             or unquote(parsed.password or ""))
    if not token and parsed.username and parsed.username.startswith(("ghp_", "github_pat_")):
        token = unquote(parsed.username)
    if not token:
        raise SplitError("release 后端需要 token：--token、GITHUB_TOKEN 或 URL 里的 user:token")
    return owner, repo, token


_SILENT_LOCK = threading.Lock()
_SILENT_STATE = {"count": 0, "old": None, "devnull": None}


class silent_stdout:
    """把 aliyun_git.py 的进度打印暂时吞掉（线程安全，首个进入/最后一个恢复）。"""

    def __enter__(self):
        with _SILENT_LOCK:
            if _SILENT_STATE["count"] == 0:
                _SILENT_STATE["old"] = sys.stdout
                _SILENT_STATE["devnull"] = open(os.devnull, "w", encoding="utf-8")
                sys.stdout = _SILENT_STATE["devnull"]
            _SILENT_STATE["count"] += 1

    def __exit__(self, *exc):
        with _SILENT_LOCK:
            _SILENT_STATE["count"] -= 1
            if _SILENT_STATE["count"] == 0:
                sys.stdout = _SILENT_STATE["old"]
                _SILENT_STATE["devnull"].close()
                _SILENT_STATE["old"] = None
                _SILENT_STATE["devnull"] = None
        return False


def parse_codeup_repo(remote: str, explicit: str = "", required: bool = False) -> str:
    if explicit:
        return explicit
    if not remote:
        if required:
            raise SplitError("codeup 后端需要 --remote <仓库名或 Codeup 地址>，或 --repo-name")
        return ""
    parsed = urlparse(remote)
    path = parsed.path if parsed.scheme and parsed.path else remote
    name = path.rstrip("/").split("/")[-1]
    return name[:-4] if name.endswith(".git") else name


def load_aliyun_config() -> dict:
    """读取 aliyun_git.py 同目录的 !config.json（DEFAULT_TOKEN/DEFAULT_DOMAIN）。"""
    path = Path(__file__).resolve().parent / "!config.json"
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


class GitHubContentsBackend(UploadBackend):
    """GitHub Contents API：把每块作为文件提交进仓库的一个专用分支，无需 Release。"""

    name = "github"

    def __init__(self, cfg):
        owner, repo, token = parse_github_remote(cfg.remote, cfg.token)
        self.cfg = cfg
        self.owner, self.repo, self.token = owner, repo, token
        self.branch = cfg.branch or f"large-split/{cfg.key}"
        self.root = f"large-split/{cfg.key}"
        self.api_base = "https://api.github.com"

    def _api(self, method: str, path: str, payload: dict | None = None) -> tuple[int, bytes]:
        return api_request(method, f"{self.api_base}{path}", self.token, payload,
                           timeout=min(self.cfg.timeout, 120), proxy=self.cfg.proxy)

    def ensure(self) -> None:
        status, body = self._api("GET", f"/repos/{self.owner}/{self.repo}")
        if status != 200:
            raise SplitError(f"仓库不可用（HTTP {status}）: {body.decode('utf-8', 'replace')[:300]}")
        default = json.loads(body).get("default_branch") or "main"
        status, _ = self._api("GET", f"/repos/{self.owner}/{self.repo}/git/ref/heads/{self.branch}")
        if status == 404:
            status, body = self._api(
                "GET", f"/repos/{self.owner}/{self.repo}/git/ref/heads/{quote(default)}")
            if status != 200:
                raise SplitError(f"读取默认分支失败（HTTP {status}）")
            sha = json.loads(body)["object"]["sha"]
            status, body = self._api("POST", f"/repos/{self.owner}/{self.repo}/git/refs", {
                "ref": f"refs/heads/{self.branch}", "sha": sha})
            if status not in (200, 201):
                raise SplitError(f"创建分支 {self.branch} 失败（HTTP {status}）: "
                                 f"{body.decode('utf-8', 'replace')[:300]}")
        elif status != 200:
            raise SplitError(f"查询分支 {self.branch} 失败（HTTP {status}）")
        LOGGER.info(f"Contents 分支就绪: {self.branch}（目录 {self.root}/）")

    def _put_file(self, path: str, content: bytes, message: str) -> None:
        payload = {
            "message": message,
            "content": base64.b64encode(content).decode("ascii"),
            "branch": self.branch,
        }
        url_path = f"/repos/{self.owner}/{self.repo}/contents/{quote(path)}"
        status, body = self._api("PUT", url_path, payload)
        if status == 422:  # 文件已存在：取 sha 后覆盖
            get_status, get_body = self._api(
                "GET", f"{url_path}?ref={quote(self.branch)}")
            if get_status == 200:
                payload["sha"] = json.loads(get_body)["sha"]
                status, body = self._api("PUT", url_path, payload)
        if status not in (200, 201):
            raise SplitError(f"Contents 写入 {path} 失败（HTTP {status}）: "
                             f"{body.decode('utf-8', 'replace')[:300]}")

    def upload(self, entry: dict, chunk_path: Path) -> dict:
        path = f"{self.root}/{entry['name']}"
        self._put_file(path, chunk_path.read_bytes(), chunk_commit_body(self.cfg, entry))
        return {"status": "uploaded", "attempts": 1, "remote_path": path}

    def download(self, entry: dict, sink) -> None:
        path = entry.get("remote_path") or f"{self.root}/{entry['name']}"
        url_path = f"/repos/{self.owner}/{self.repo}/contents/{quote(path)}"
        status, body = self._api("GET", f"{url_path}?ref={quote(self.branch)}")
        if status != 200:
            raise SplitError(f"读取 {path} 失败（HTTP {status}）")
        sha = json.loads(body).get("sha")
        status, body = self._api("GET", f"/repos/{self.owner}/{self.repo}/git/blobs/{sha}")
        if status != 200:
            raise SplitError(f"读取 blob 失败（HTTP {status}）")
        sink(base64.b64decode(json.loads(body).get("content") or ""))

    def finalize(self, data: dict) -> str:
        payload = manifest_payload(data)
        payload.setdefault("ref_prefix", self.cfg.ref_prefix)
        payload["branch"] = self.branch
        self._put_file(f"{self.root}/{MANIFEST_FILE}",
                       (json.dumps(payload, ensure_ascii=False, indent=1) + "\n").encode("utf-8"),
                       f"large-split manifest: {self.cfg.source_name}")
        self._put_file(f"{self.root}/{MANIFEST_DOC}",
                       build_restore_doc(payload).encode("utf-8"),
                       f"large-split restore doc: {self.cfg.source_name}")
        LOGGER.info(f"清单已提交: {self.root}/{MANIFEST_FILE} / {MANIFEST_DOC}")
        return f"{self.root}/{MANIFEST_FILE}"


class CodeupBackend(UploadBackend):
    """Aliyun Codeup 后端：直接复用 aliyun_git.py（OpenAPI，单块 ≤50MB）。"""

    name = "codeup"

    def __init__(self, cfg):
        self.cfg = cfg
        config = load_aliyun_config()
        self.domain = cfg.domain or config.get("DEFAULT_DOMAIN") or "codeup.aliyuncs.com"
        self.org_id = cfg.org_id or self.domain.split("-")[0]
        self.token = cfg.token or config.get("DEFAULT_TOKEN") or ""
        self.branch = cfg.branch or "master"
        # 仓库名优先级：--repo-name > --remote > !config.json 里 aliyun_git 的默认仓库
        self.repo_name = parse_codeup_repo(
            cfg.remote, getattr(cfg, "repo_name", "") or "") or "qpsu-repo"
        self.root = f"large-split/{cfg.key}"
        # Codeup 同一分支同一时刻只允许一个提交：否则并发 CreateFile 会 403
        self._commit_lock = threading.Lock()

    supports_byte_progress = True
    SERIALIZED_LIMIT = 50 * 1024 ** 2

    def is_serialized(self, chunk_size: int) -> bool:
        # OpenAPI 的“上传+提交”是一个请求，只能整体串行；LFS 仅指针提交串行
        return chunk_size <= self.SERIALIZED_LIMIT

    def serialization_hint(self) -> str:
        return "要并行请用 --chunk-size 512mb 走 LFS"

    def attach_progress(self, callback) -> None:
        self._module().PROGRESS_HOOK = callback

    def detach_progress(self) -> None:
        try:
            self._module().PROGRESS_HOOK = None
        except Exception:
            pass

    def _module(self):
        sys._qgb_dict = getattr(sys, "_qgb_dict", {})
        aliyun_cfg = sys._qgb_dict.setdefault("aliyun_git", {})
        token = self.token or aliyun_cfg.get("DEFAULT_TOKEN", "")
        if not token:
            # 与 aliyun_git.py 相同的兜底：脚本同目录 !config.json
            config_path = Path(__file__).resolve().parent / "!config.json"
            if config_path.is_file():
                try:
                    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
                    token = config.get("DEFAULT_TOKEN") or config.get("TOKEN") or ""
                except (OSError, ValueError):
                    token = ""
        if token:
            aliyun_cfg["DEFAULT_TOKEN"] = token
        aliyun_cfg["DEFAULT_DOMAIN"] = self.domain
        self.token = token
        sys._qgb_dict["aliyun_git"] = aliyun_cfg
        script_dir = str(Path(__file__).resolve().parent)
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
        try:
            import aliyun_git
        except ImportError as error:
            raise SplitError("codeup 后端需要 aliyun_git.py 与 requests："
                             "pip install requests") from error
        except SystemExit as error:
            raise SplitError(f"aliyun_git 配置不可用（需要 DEFAULT_TOKEN/DEFAULT_DOMAIN）: "
                             f"{error}") from error
        return aliyun_git

    def _call(self, func, *args, **kwargs):
        with silent_stdout():
            try:
                return func(*args, **kwargs)
            except SplitError:
                raise
            except Exception as error:
                raise SplitError(f"codeup 调用失败: {error}") from error

    def _put(self, path: str, content, message: str, commit_lock=None) -> str:
        module = self._module()
        data = str(content) if isinstance(content, Path) else content
        return self._call(module.upload, data,
                          repo_name=self.repo_name, file_path=path, token=self.token,
                          domain=self.domain, org_id=self.org_id, branch=self.branch,
                          commit_message=message, overwrite=True, timeout=self.cfg.timeout,
                          commit_lock=commit_lock)

    def ensure(self) -> None:
        module = self._module()
        self._call(module._ensure_repo, self.repo_name, token=self.token,
                   domain=self.domain, org_id=self.org_id, return_id=False)
        self.web_url = ""
        try:
            with silent_stdout():
                base, headers, _ = module._base(self.token, self.domain, self.org_id)
                rid = f"{self.org_id}%2F{self.repo_name}"
                response = module._req("GET", f"{base}/repositories/{rid}",
                                       headers=headers, verify=False,
                                       timeout=self.cfg.timeout)
            if response.status_code == 200:
                info = response.json()
                self.web_url = info.get("webUrl") or ""
                if not self.cfg.branch and info.get("defaultBranch"):
                    self.branch = info["defaultBranch"]
                try:
                    self.repo_size_mb = float(info.get("repositorySize") or 0)
                except (TypeError, ValueError):
                    self.repo_size_mb = 0.0
                if self.repo_size_mb:
                    LOGGER.info(f"Codeup 仓库已用容量: "
                                f"{human_bytes(self.repo_size_mb * 1024 * 1024)}"
                                f"（默认单库 10GiB：5GiB Git + 5GiB LFS；"
                                f"OpenAPI 普通文件占 Git 5GiB 额度）")
        except Exception as error:
            LOGGER.warning(f"读取仓库信息失败（不影响上传）: {error}")
        LOGGER.info(f"Codeup 仓库就绪: {self.repo_name}@{self.domain} 分支 {self.branch}"
                    f"（目录 {self.root}/）")

    def upload(self, entry: dict, chunk_path: Path) -> dict:
        path = f"{self.root}/{entry['name']}"
        size = entry.get("stored_size") or chunk_path.stat().st_size
        if size > 50 * 1024 ** 2:
            LOGGER.info(f"Codeup LFS 上传: {entry['name']}（{human_bytes(size)}）")
        retries = max(1, self.cfg.retry)
        last_error = None
        for attempt in range(1, retries + 1):
            try:
                if size > 50 * 1024 ** 2:
                    # LFS：二进制可以并发传，只把指针提交串行化
                    web_url = self._put(path, chunk_path,
                                        chunk_commit_body(self.cfg, entry),
                                        commit_lock=self._commit_lock)
                else:
                    # OpenAPI：上传和提交是一个请求，整体串行，避免并发 CreateFile 403
                    with self._commit_lock:
                        web_url = self._put(path, chunk_path,
                                            chunk_commit_body(self.cfg, entry))
                return {"status": "uploaded", "attempts": attempt, "remote_path": path,
                        "web_url": web_url}
            except SplitError as error:
                last_error = error
                if is_hard_limit_error(error):
                    raise FatalUploadError(
                        f"Codeup 仓库容量/配额已达硬限制，停止上传: {error}") from error
                if attempt >= retries:
                    break
                delay = min(30, 2 ** attempt) + (entry.get("index", 0) % 3) * 0.8
                LOGGER.warning(f"Codeup 上传第 {entry['index']} 块失败"
                               f"（{attempt}/{retries}），{delay:.1f}s 后重试: "
                               f"{str(error)[:180]}")
                time.sleep(delay)
        raise SplitError(f"Codeup 上传失败（已重试 {retries} 次）: {last_error}")

    def download(self, entry: dict, sink) -> None:
        module = self._module()
        path = entry.get("remote_path") or f"{self.root}/{entry['name']}"
        temp_dir = Path(getattr(self.cfg, "work_dir", tempfile.gettempdir()))
        temp_dir.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(prefix="ls-dl-", dir=str(temp_dir))
        os.close(handle)
        try:
            self._call(module.download, file_path=path, repo_name=self.repo_name,
                       token=self.token, domain=self.domain, org_id=self.org_id,
                       branch=self.branch, timeout=self.cfg.timeout,
                       save_to=temp_name, max_show_bytes_size=0)
            with open(temp_name, "rb") as fp:
                while True:
                    block = fp.read(READ_BLOCK)
                    if not block:
                        break
                    sink(block)
        finally:
            try:
                os.unlink(temp_name)
            except OSError:
                pass

    def finalize(self, data: dict) -> str:
        payload = manifest_payload(data)
        payload.setdefault("ref_prefix", self.cfg.ref_prefix)
        payload["repo_name"] = self.repo_name
        payload["branch"] = self.branch
        self._put(f"{self.root}/{MANIFEST_FILE}",
                  (json.dumps(payload, ensure_ascii=False, indent=1) + "\n").encode("utf-8"),
                  f"large-split manifest: {self.cfg.source_name}")
        self._put(f"{self.root}/{MANIFEST_DOC}",
                  build_restore_doc(payload).encode("utf-8"),
                  f"large-split restore doc: {self.cfg.source_name}")
        LOGGER.info(f"清单已提交: {self.root}/{MANIFEST_FILE} / {MANIFEST_DOC}")
        return f"{self.root}/{MANIFEST_FILE}"


BACKENDS = {"git": GitBackend, "release": ReleaseBackend,
            "github": GitHubContentsBackend, "codeup": CodeupBackend}
BACKEND_ALIASES = {"aliyun": "codeup"}


def normalize_backend(name: str) -> str:
    return BACKEND_ALIASES.get(name, name)


def create_backend(name: str, cfg) -> UploadBackend:
    try:
        return BACKENDS[name](cfg)
    except KeyError as error:
        raise SplitError(f"未知上传后端: {name}（可选: {', '.join(sorted(BACKENDS))}）") from error


# ---------------------------------------------------------------------------
# 上传流水线：流式切块 + 有界缓存 + 多线程（与具体网络后端无关）
# ---------------------------------------------------------------------------

class UploadConfig:
    def __init__(self, **fields):
        self.__dict__.update(fields)


def resolve_chunk_size(requested: int | None, backend: str, size: int) -> int:
    policy = {
        "git": (GIT_CHUNK_DEFAULT, GIT_CHUNK_LIMIT,
                "请改用 --backend release/github，或把块降到 ≤100MiB。"),
        "release": (RELEASE_CHUNK_DEFAULT, RELEASE_CHUNK_LIMIT,
                    "Releases 单资产上限 2GiB，请减小 --chunk-size。"),
        "github": (GITHUB_CONTENT_CHUNK_DEFAULT, GITHUB_CONTENT_CHUNK_LIMIT,
                   "Contents API 走 base64，单块请降到 ≤75MB。"),
        "codeup": (CODEUP_CHUNK_DEFAULT, CODEUP_CHUNK_LIMIT,
                   "Codeup 单块上限 2GiB；≤50MB 走 OpenAPI，>50MB 自动走 Git LFS。"
                   "若仓库未启用 LFS，请把 --chunk-size 降到 45mb 以内。"),
    }
    default, limit, hint = policy.get(backend, policy["release"])
    value = requested or default
    if value > limit:
        raise SplitError(f"{backend} 后端单块上限 {human_bytes(limit)}，"
                         f"当前 {human_bytes(value)}。{hint}")
    return min(value, max(size, 1))


def existing_chunk_ok(entry: dict) -> bool:
    path = entry.get("path")
    if not path or not entry.get("stored_sha256") or entry.get("stored_size") is None:
        return False
    try:
        return Path(path).is_file() and Path(path).stat().st_size == entry["stored_size"]
    except OSError:
        return False


def run_upload(args) -> int:
    source = Path(args.file).expanduser().resolve()
    if not source.is_file():
        raise SplitError(f"文件不存在: {source}")
    size = source.stat().st_size
    if size == 0:
        raise SplitError("空文件无需切块")

    info = inspect_file(source)
    key = state_key(source)
    state = StateFile(state_path_for(Path(args.state_dir), source))
    previous = None if args.reset else state.read()
    if previous and previous.get("version") != STATE_VERSION:
        previous = None

    # 无参数重跑时，后端/切块/压缩/远端全部沿用状态文件里的“网络层信息”
    backend = normalize_backend(args.backend or "")
    if not backend:
        backend = (previous or {}).get("backend") or "git"
        if backend == "local":
            backend = "git"
    same_size = bool(previous) and previous.get("size") == size
    if args.chunk_size:
        chunk_size = resolve_chunk_size(args.chunk_size, backend, size)
    elif same_size and previous.get("chunk_size"):
        try:
            chunk_size = resolve_chunk_size(previous["chunk_size"], backend, size)
        except SplitError:
            LOGGER.warning(f"状态里的块大小 {human_bytes(previous['chunk_size'])} "
                           f"超出 {backend} 上限，改用该后端默认块大小")
            chunk_size = resolve_chunk_size(None, backend, size)
    else:
        chunk_size = resolve_chunk_size(None, backend, size)

    if args.compress == "auto" and same_size and previous.get("compression"):
        compression = previous["compression"]
        if compression == "zstd" and zstd is None:
            raise SplitError("状态里记录的是 zstd 压缩，但当前环境未安装 zstandard")
        LOGGER.info(f"沿用状态里的压缩方式: {compression}")
    else:
        compression = resolve_compression(args.compress, info)
    suffix = COMPRESS_SUFFIX[compression]
    ref_prefix = args.ref_prefix or (previous or {}).get("ref_prefix") or f"large-split/{key}"

    remote = strip_shell_wrapping(
        args.remote or (previous or {}).get("remote") or os.environ.get("GIT_REMOTE", ""),
        "--remote")
    token = strip_shell_wrapping(
        args.token or (previous or {}).get("token")
        or os.environ.get("GITHUB_TOKEN") or os.environ.get("ALIYUN_TOKEN") or "",
        "--token")
    proxy = strip_shell_wrapping(
        args.proxy or (previous or {}).get("proxy") or os.environ.get("GIT_PROXY", ""),
        "--proxy")
    domain = args.domain or (previous or {}).get("domain") or ""
    org_id = args.org_id or (previous or {}).get("org_id") or ""
    repo_name = args.repo_name or (previous or {}).get("repo_name") or ""
    branch = args.branch or (previous or {}).get("branch") or ""
    if backend != "codeup" and not remote:
        raise SplitError(f"{backend} 后端需要 --remote <仓库地址>（状态文件里也没有可用远端）")
    stored_repo = (previous or {}).get("repo_name")
    if stored_repo and repo_name and stored_repo != repo_name and not args.reset:
        uploaded_before = sum(1 for item in previous.get("chunks", [])
                              if item.get("status") == "uploaded")
        if uploaded_before:
            raise SplitError(f"仓库从 {stored_repo} 换成 {repo_name}，但已有 "
                             f"{uploaded_before} 块上传完成；换仓库请加 --reset 重新上传")

    entries_factory = lambda: build_entries(size, chunk_size, key, suffix, ref_prefix)
    data = prepare_state(state, source, size, source.stat().st_mtime_ns,
                         chunk_size, compression, backend, key, entries_factory,
                         args.reset)
    fresh_run = previous is None or data.get("created") != previous.get("created")
    state.set_global(backend=backend, remote=remote,
                     remote_hint=redact_url_keep_user(remote),
                     token=token, proxy=proxy, domain=domain, org_id=org_id,
                     repo_name=repo_name, branch=branch, ref_prefix=ref_prefix,
                     chunk_size=chunk_size, compression=compression)
    if previous and previous.get("remote") and remote and previous["remote"] != remote:
        uploaded_before = sum(1 for item in previous.get("chunks", [])
                              if item.get("status") == "uploaded")
        if uploaded_before:
            LOGGER.warning("远端地址与状态记录不一致，已上传块可能不在新仓库；"
                           "如确需更换远端请加 --reset")
    # 缓存目录必须带 chunk-size：不同块大小的任务绝不混用目录
    cache_dir = Path(args.work_dir) / f"{key}-{chunk_size}"
    cache_dir.mkdir(parents=True, exist_ok=True)

    def chunk_ready(item: dict) -> bool:
        """只有位于当前 chunk-size 目录下的块才算可复用。"""
        path = item.get("path")
        return bool(path) and Path(path).parent == cache_dir and existing_chunk_ok(item)

    pending = [item for item in data["chunks"] if item["status"] != "uploaded"]
    total = len(data["chunks"])
    reusable = sum(1 for item in pending if chunk_ready(item))
    LOGGER.info(f"文件 {human_bytes(size)} | 块 {human_bytes(chunk_size)} × {total} | "
                f"压缩 {compression} | 后端 {backend} | 待传 {len(pending)} 块"
                f"（可直接复用 {reusable} 块）")
    if args.workers > 1 and chunk_size * args.workers > args.cache_budget:
        LOGGER.warning(f"缓存预算 {human_bytes(args.cache_budget)} 小于 并发×块大小 "
                       f"{human_bytes(chunk_size * args.workers)}，实际上传会受预算限制；"
                       "要真正并发请调大 --cache-budget 或调小 --chunk-size。")

    if args.dry_run:
        print(f"[dry-run] 源文件   : {source}")
        print(f"[dry-run] 总大小   : {human_bytes(size)}")
        print(f"[dry-run] 切块     : {total} × {human_bytes(chunk_size)}")
        print(f"[dry-run] 压缩     : {compression}（{info['reason']}）")
        print(f"[dry-run] 后端     : {backend}")
        print(f"[dry-run] 远端     : {redact_url(remote) or '(codeup 配置默认)'}")
        print(f"[dry-run] 仓库/分支: {repo_name or '-'} / {branch or '-'}")
        print(f"[dry-run] 并发     : {args.workers} | 缓存预算 {human_bytes(args.cache_budget)}")
        print(f"[dry-run] 状态文件 : {state.path}")
        print(f"[dry-run] 缓存目录 : {cache_dir}")
        return 0

    if not pending:
        LOGGER.info("所有块都已完成，无需上传（如需重传加 --reset）")

    if pending and not data.get("sha256") and not args.no_prehash:
        if args.prehash or fresh_run or args.reset:
            # 全新任务才先算整文件哈希：让每块 commit message 都带上原始哈希。
            LOGGER.info("预先计算整文件 SHA-256（为写进每块 commit message，多读一遍源文件）...")
            state.set_global(sha256=hash_file(source))
            LOGGER.info(f"整文件 SHA-256: {data['sha256']}")
        else:
            # 续传：状态里有 hash 就自动跳过；没有也不阻塞，立刻开始传输。
            LOGGER.info("续传模式：跳过整文件预扫描，立即从断点开始传输"
                        "（要补算整文件 SHA-256 可加 --prehash）")

    cfg = UploadConfig(
        git=find_git(args.git) if backend == "git" else "",
        remote=remote,
        redacted=redact_url(remote),
        token=token,
        proxy=proxy,
        retry=max(1, args.retry),
        timeout=args.timeout,
        work_dir=str(Path(args.work_dir).resolve()),
        key=key,
        ref_prefix=ref_prefix,
        source_name=source.name,
        total_size=size,
        total_chunks=total,
        whole_sha=data.get("sha256"),
        compression=compression,
        backend=backend,
        domain=domain,
        org_id=org_id,
        repo_name=repo_name,
        branch=branch,
    )
    Path(cfg.work_dir).mkdir(parents=True, exist_ok=True)
    impl = create_backend(backend, cfg)
    serialized_small = impl.is_serialized(chunk_size)
    if serialized_small and args.workers > 1:
        hint = impl.serialization_hint()
        LOGGER.warning(f"{backend} 后端对 {human_bytes(chunk_size)} 块只能串行提交，"
                       f"--workers {args.workers} 实际等效 1"
                       + (f"；{hint}" if hint else "；要并行请调大 --chunk-size"))
    state.set_global(
        branch=getattr(impl, "branch", "") or branch,
        repo_name=getattr(impl, "repo_name", "") or repo_name,
        domain=getattr(impl, "domain", "") or domain,
        org_id=getattr(impl, "org_id", "") or org_id,
        token=getattr(impl, "token", "") or token,
    )
    if backend in ("git", "release", "github", "codeup") and (
            pending or not state.data.get("manifest")
            or (backend == "codeup" and not state.data.get("web_url"))):
        impl.ensure()
    if backend == "codeup":
        state.set_global(web_url=getattr(impl, "web_url", "")
                         or state.data.get("web_url", ""))
        used = getattr(impl, "repo_size_mb", 0.0) * 1024 * 1024
        done_bytes = sum(item.get("stored_size") or 0 for item in state.data["chunks"]
                         if item.get("status") == "uploaded")
        remaining = max(0, size - done_bytes)
        # 云效默认单库 5GiB Git + 5GiB LFS；OpenAPI 普通文件占用 Git 额度
        if pending and used and used + remaining > 5 * 1024 ** 3:
            raise SplitError(
                f"Codeup 仓库容量不足：已用 {human_bytes(used)}，本次还需 "
                f"{human_bytes(remaining)}，超过单库 5GiB 硬上限（实测会返回 413）。"
                f"请扩容，或换用新的 --repo-name（旧块不会自动迁移）。")

    def finalize_best_effort() -> None:
        # 清单属于附加信息：失败只告警，不影响已经成功的块
        if state.data.get("manifest"):
            return
        try:
            if backend in ("release", "github", "codeup"):
                impl.ensure()
            state.set_global(manifest=impl.finalize(state.data))
        except Exception as error:
            LOGGER.warning(f"清单（{MANIFEST_FILE}/{MANIFEST_DOC}）上传失败，"
                           f"不影响已完成的块；重跑 upload 会自动补传: {error}")

    if not pending:
        finalize_best_effort()
        print_locations(state.data, backend, impl, remote, total)
        return 0

    live = LiveProgress(total, size, total - len(pending),
                        serialized=serialized_small)
    if impl.supports_byte_progress:
        try:
            impl.attach_progress(live.add)
            live.byte_hook = True
        except Exception as error:
            LOGGER.debug(f"无法挂接上行进度回调: {error}")

    budget = max(chunk_size, args.cache_budget)
    # git 后端每块还要在临时仓库里生成 loose object / pack，
    # 按 2× 计入预算，保证 --cache-budget 对“块文件 + git 临时对象”整体生效。
    disk_factor = 2 if backend == "git" else 1
    if disk_factor > 1:
        LOGGER.debug("git 后端临时对象按 2× 块大小计入缓存预算")
    condition = threading.Condition()
    inflight = {"bytes": 0}
    stop = threading.Event()

    def release_bytes(count: int) -> None:
        with condition:
            inflight["bytes"] = max(0, inflight["bytes"] - count)
            condition.notify_all()

    def reserve_bytes(count: int) -> None:
        with condition:
            while inflight["bytes"] > 0 and inflight["bytes"] + count > budget:
                if stop.is_set():
                    return
                condition.wait(timeout=1)
            inflight["bytes"] += count

    def upload_one(entry: dict, chunk_path: Path) -> None:
        try:
            if stop.is_set():
                return
            LOGGER.info(f"⬆️ [{entry['index']}/{total}] 开始上传 {entry['name']} "
                        f"（{human_bytes(entry['stored_size'] or entry['size'])}）")
            live.start_chunk()
            result = impl.upload(entry, chunk_path)
            result.setdefault("asset_url", entry.get("asset_url"))
            state.update(entry["index"], **result)
            live.chunk_done(entry["stored_size"] or 0)
            if not args.keep_chunks:
                try:
                    chunk_path.unlink()
                except OSError:
                    pass
                state.update(entry["index"], path=None)
            LOGGER.info(f"✅ [{entry['index']}/{total}] 已上传 {entry['name']} "
                        f"({human_bytes(entry['stored_size'] or 0)})")
            done_now = sum(1 for item in state.data["chunks"]
                           if item.get("status") == "uploaded")
            LOGGER.info(f"   └─ 进度 {done_now}/{total}（{done_now / total:.1%}）")
        except BaseException as error:
            stop.set()
            try:
                state.update(entry["index"], status="failed",
                             error=str(error)[:1000], attempts=entry.get("attempts", 0))
            except Exception:
                pass
            raise
        finally:
            live.chunk_end()
            release_bytes((entry["stored_size"] or 0) * disk_factor)

    whole_hasher = (hashlib.sha256()
                    if len(pending) == total and reusable == 0 else None)
    errors: list[BaseException] = []
    produced = 0
    futures = {}
    def run_pipeline() -> None:
        nonlocal produced
        with ThreadPoolExecutor(max_workers=max(1, args.workers),
                                thread_name_prefix="ls-upload") as pool:
            for entry in pending:
                if stop.is_set():
                    break
                dest = cache_dir / entry["name"]
                if chunk_ready(entry):
                    chunk_path = Path(entry["path"])
                    # 已切好的块也计入预算：上传时 git 还会生成临时对象
                    reserve_bytes((entry["stored_size"] or entry["size"]) * disk_factor)
                    if entry["status"] != "cut":
                        state.update(entry["index"], status="cut")
                else:
                    reserve_bytes(entry["size"] * disk_factor)
                    if stop.is_set():
                        break
                    try:
                        result = cut_chunk(source, entry, dest, compression,
                                           args.zstd_level, whole_hasher)
                    except BaseException:
                        release_bytes(entry["size"] * disk_factor)
                        state.update(entry["index"], status="failed")
                        raise
                    state.update(entry["index"], status="cut", **result)
                    adjust = ((result["stored_size"] or 0) - entry["size"]) * disk_factor
                    if adjust:
                        with condition:
                            inflight["bytes"] = max(0, inflight["bytes"] + adjust)
                    chunk_path = dest
                    produced += 1
                    LOGGER.info(f"📦 [{entry['index']}/{total}] 切块完成 "
                                f"{human_bytes(entry['size'])} → "
                                f"{human_bytes(result['stored_size'])}，已入队上传")
                futures[pool.submit(upload_one, dict(entry), chunk_path)] = entry

            for future in as_completed(futures):
                try:
                    future.result()
                except BaseException as error:
                    errors.append(error)

    live.start()
    try:
        run_pipeline()
    finally:
        live.stop()
        try:
            impl.detach_progress()
        except Exception:
            pass

    if whole_hasher is not None and produced == total:
        state.set_global(sha256=whole_hasher.hexdigest())
        LOGGER.info(f"整文件 SHA-256: {whole_hasher.hexdigest()}")

    if errors:
        hard = next((item for item in errors
                     if isinstance(item, FatalUploadError)), None)
        if hard is not None:
            LOGGER.error(f"遇到硬限制，已立即停止且不再重试：{hard}")
            return 2
        LOGGER.error(f"{len(errors)} 个块失败，已完成状态已保存，"
                     f"重跑本命令即可续传: {errors[0]}")
        return 1
    done = sum(1 for item in state.data["chunks"] if item["status"] == "uploaded")
    if backend == "git":
        target = ref_prefix
    elif backend == "release":
        target = f"release {impl.tag}"
    else:
        target = f"{backend} {getattr(impl, 'root', '')}"
    finalize_best_effort()
    LOGGER.info(f"✅ 全部完成：{done}/{total} 块已上传（{target}）")
    print_locations(state.data, backend, impl, remote, total)
    return 0


def nearest_existing_dir(path: Path) -> Path:
    current = path
    while not current.exists():
        parent = current.parent
        if parent == current:
            break
        current = parent
    return current


def run_split(args) -> int:
    source = Path(args.file).expanduser().resolve()
    if not source.is_file():
        raise SplitError(f"文件不存在: {source}")
    size = source.stat().st_size
    if size == 0:
        raise SplitError("空文件无需切块")

    info = inspect_file(source)
    chunk_size = resolve_chunk_size(args.chunk_size, "release", size)
    compression = resolve_compression(args.compress, info)
    suffix = COMPRESS_SUFFIX[compression]
    key = state_key(source)
    out_dir = Path(args.out).expanduser().resolve() if args.out else source.with_name(source.name + ".parts")

    entries_factory = lambda: build_entries(size, chunk_size, key, suffix, f"large-split/{key}")
    state = StateFile(state_path_for(Path(args.state_dir), source))
    data = prepare_state(state, source, size, source.stat().st_mtime_ns,
                         chunk_size, compression, "local", key, entries_factory,
                         args.reset, allow_backend_change=False)

    pending = [item for item in data["chunks"]
               if item["status"] not in ("cut", "uploaded")]
    total = len(data["chunks"])
    LOGGER.info(f"切块 {human_bytes(size)} → {total} 块 × {human_bytes(chunk_size)}，"
                f"压缩 {compression}，输出 {out_dir}")

    to_write = [item for item in pending if not existing_chunk_ok(item)]
    remaining_bytes = sum(item["size"] for item in to_write)
    margin = 64 * 1024 ** 2
    probe = nearest_existing_dir(out_dir)
    try:
        free = shutil.disk_usage(probe).free
    except OSError as error:
        raise SplitError(f"无法读取磁盘剩余空间（{probe}）: {error}") from error

    if args.dry_run:
        print(f"[dry-run] 将生成 {total} 个块到 {out_dir}")
        print(f"[dry-run] 需写盘   : {human_bytes(remaining_bytes)}"
              f"（另预留 {human_bytes(margin)}）")
        print(f"[dry-run] 可用空间 : {human_bytes(free)} @ {probe}")
        return 0

    if not pending:
        LOGGER.info("状态里所有块都已完成（上传后默认会删除本地块文件）；"
                    "如需本地块可用 restore 还原，或加 --reset 重新切块")
        return 0

    if to_write:
        need = remaining_bytes + margin
        LOGGER.info(f"磁盘检查: 需写入 {human_bytes(remaining_bytes)}"
                    f"（预留 {human_bytes(margin)}），可用 {human_bytes(free)} @ {probe}")
        if need > free:
            raise SplitError(
                f"磁盘空间不足：需要约 {human_bytes(need)}，可用 {human_bytes(free)}"
                f"（{probe}）。请把 --out 指到空间更大的磁盘。")
        if not getattr(args, "yes", False):
            if sys.stdin.isatty():
                print(f"即将向 {out_dir} 写入约 {human_bytes(remaining_bytes)}，"
                      f"可用 {human_bytes(free)}；确认继续？[y/N] ", end="", flush=True)
                answer = sys.stdin.readline().strip().lower()
                if answer not in ("y", "yes", "是"):
                    LOGGER.info("已取消写盘（未写入任何块）")
                    return 1
            else:
                LOGGER.warning("非交互环境：跳过写盘确认（脚本调用建议显式加 --yes）")

    reusable = sum(1 for item in pending if existing_chunk_ok(item))
    whole_hasher = hashlib.sha256() if len(pending) == total and reusable == 0 else None
    written = 0
    for entry in pending:
        dest = out_dir / entry["name"]
        if existing_chunk_ok(entry) and Path(entry["path"]) == dest:
            LOGGER.info(f"↻ 复用已有块 {entry['name']}")
            continue
        probe_now = out_dir if out_dir.exists() else probe
        try:
            free_now = shutil.disk_usage(probe_now).free
        except OSError:
            free_now = None
        if free_now is not None and free_now < entry["size"] + 16 * 1024 ** 2:
            raise SplitError(
                f"写第 {entry['index']} 块前磁盘空间不足：可用 {human_bytes(free_now)}，"
                f"该块需要 {human_bytes(entry['size'])}（另留 16MiB 余量）。已停止写盘。")
        result = cut_chunk(source, entry, dest, compression, args.zstd_level, whole_hasher)
        state.update(entry["index"], status="cut", **result)
        written += 1
        LOGGER.info(f"📦 [{entry['index']}/{total}] {entry['name']} "
                    f"{human_bytes(entry['size'])} → {human_bytes(result['stored_size'])}")
    if whole_hasher is not None and written == total:
        state.set_global(sha256=whole_hasher.hexdigest())
        LOGGER.info(f"整文件 SHA-256: {whole_hasher.hexdigest()}")
    LOGGER.info(f"✅ 切块完成 {written} 个，状态: {state.path}")
    return 0


# ---------------------------------------------------------------------------
# 还原：逐块下载 → 解压 → 追加写入 → 逐块与整文件校验
# ---------------------------------------------------------------------------

def run_restore(args) -> int:
    source = Path(args.file).expanduser().resolve() if args.file else None
    manifest_repo = None
    if args.manifest_ref:
        if not args.remote:
            raise SplitError("--manifest-ref 需要同时提供 --remote <仓库地址>")
        git_bin = find_git(args.git)
        work_dir = Path(args.work_dir).expanduser().resolve()
        work_dir.mkdir(parents=True, exist_ok=True)
        manifest_repo = Path(tempfile.mkdtemp(prefix="ls-manifest-", dir=work_dir))
        try:
            git_or_fail(git_bin, ["init", "-q"], manifest_repo)
            fetch = run_git(git_bin, network_config(args.proxy) +
                            ["fetch", "--no-tags", args.remote,
                             f"+{args.manifest_ref}:{args.manifest_ref}"],
                            cwd=manifest_repo, timeout=args.timeout)
            if fetch.returncode != 0:
                raise SplitError("拉取 manifest 失败: " + scrub(
                    (fetch.stderr or fetch.stdout or "").strip()[-500:], args.remote))
            blob = run_git(git_bin, ["cat-file", "blob",
                                     f"{args.manifest_ref}:{MANIFEST_FILE}"],
                           cwd=manifest_repo, timeout=args.timeout)
            if blob.returncode != 0:
                raise SplitError(f"manifest 分支里没有 {MANIFEST_FILE}: "
                                 + (blob.stderr or "").strip()[-300:])
            try:
                data = json.loads(blob.stdout)
            except ValueError as error:
                raise SplitError(f"manifest 不是合法 JSON: {error}")
            if source is None and data.get("source"):
                source = Path(data["source"])
        except BaseException:
            rmtree_force(manifest_repo)
            raise
    elif args.state:
        state_path = Path(args.state).expanduser().resolve()
        data = StateFile(state_path).read()
        if not data:
            raise SplitError(f"状态文件不存在或无法解析: {state_path}")
        if source is None and data.get("source"):
            source = Path(data["source"])
    elif source is not None:
        data = load_state_for(source, Path(args.state_dir))
    else:
        raise SplitError("restore 需要 <源文件路径>、--state 或 --manifest-ref")

    backend = normalize_backend(args.backend)
    if backend == "auto":
        backend = data.get("backend", "git")
    compression = data.get("compression", "none")
    entries = sorted(data["chunks"], key=lambda item: item["index"])
    total = len(entries)
    output = Path(args.out).expanduser().resolve()
    if output.exists() and not args.overwrite:
        raise SplitError(f"输出文件已存在: {output}（加 --overwrite 覆盖）")
    output.parent.mkdir(parents=True, exist_ok=True)

    remote = strip_shell_wrapping(args.remote or data.get("remote") or "", "--remote")
    token = strip_shell_wrapping(args.token or data.get("token") or "", "--token")
    proxy = strip_shell_wrapping(args.proxy or data.get("proxy") or "", "--proxy")
    if backend in ("git", "release", "github") and not remote:
        hint = redact_url_keep_user(data.get("remote_hint", ""))
        raise SplitError(f"{backend} 还原需要 --remote <仓库地址>"
                         + (f"（状态记录: {hint}）" if hint else ""))

    cfg = UploadConfig(
        git=find_git(args.git) if backend == "git" else "",
        remote=remote,
        redacted=redact_url(remote),
        token=token,
        proxy=proxy,
        retry=max(1, args.retry),
        timeout=args.timeout,
        work_dir=str(Path(args.work_dir).resolve()),
        key=data.get("key") or state_key(source or output),
        backend=backend,
        ref_prefix=data.get("ref_prefix", ""),
        source_name=Path(data.get("source", "")).name,
        total_size=data.get("size", 0),
        total_chunks=total,
        whole_sha=data.get("sha256"),
        compression=compression,
        domain=args.domain or data.get("domain", ""),
        org_id=args.org_id or data.get("org_id", ""),
        repo_name=args.repo_name or data.get("repo_name", ""),
        branch=args.branch or data.get("branch", ""),
    )
    Path(cfg.work_dir).mkdir(parents=True, exist_ok=True)
    remote_impl = create_backend(backend, cfg) if backend in (
        "release", "github", "codeup") else None

    repo_dir = None
    if backend == "git":
        repo_dir = manifest_repo or Path(
            tempfile.mkdtemp(prefix="ls-restore-", dir=cfg.work_dir))
        if manifest_repo is None:
            git_or_fail(cfg.git, ["init", "-q"], repo_dir)

    chunk_dir = Path(args.chunk_dir).expanduser().resolve() if args.chunk_dir else None

    whole_hash = hashlib.sha256()
    failed = 0
    try:
        with open(output, "wb") as out:
            total_size = data.get("size") or 0
            if args.keep_going and total_size:
                # 预分配输出：某块失败只留该区间空洞，不挤占后续块的偏移
                out.truncate(total_size)
            for position, entry in enumerate(entries, 1):
                out.seek(entry.get("offset", 0))
                try:
                    raw_size = restore_one_chunk(cfg, backend, compression, entry,
                                                 repo_dir, remote_impl, chunk_dir, out,
                                                 whole_hash)
                    LOGGER.info(f"🧩 [{position}/{total}] {entry['name']} "
                                f"还原 {human_bytes(raw_size)}！")
                except BaseException as error:
                    failed += 1
                    LOGGER.error(f"第 {entry['index']:04d} 块还原失败: {error}"
                                 + ("（该区间留空，其余块偏移不受影响）"
                                    if args.keep_going else ""))
                    if not args.keep_going:
                        raise
            if total_size:
                out.truncate(total_size)
            out.flush()
            os.fsync(out.fileno())
    finally:
        for directory in (repo_dir, manifest_repo):
            if directory:
                rmtree_force(directory)

    if failed:
        LOGGER.error(f"还原未完成：{failed} 块失败，输出文件不完整: {output}")
        return 1

    actual = whole_hash.hexdigest()
    expected = data.get("sha256")
    if expected and expected != actual:
        LOGGER.error(f"整文件校验失败！state={expected} actual={actual}")
        return 1
    LOGGER.info(f"✅ 还原完成 {human_bytes(output.stat().st_size)} → {output}")
    LOGGER.info(f"SHA-256: {actual}" + ("（与状态记录一致）" if expected else "（状态未记录整文件哈希）"))
    return 0


def restore_one_chunk(cfg, backend: str, compression: str, entry: dict,
                      repo_dir: Path | None, remote: UploadBackend | None,
                      chunk_dir: Path | None, out, whole_hash) -> int:
    if entry.get("status") not in ("uploaded", "cut"):
        raise SplitError(f"状态为 {entry.get('status')}，块尚未完成")
    decoder = new_decompressor(compression)
    stored_hash = hashlib.sha256()
    raw_hash = hashlib.sha256()
    raw_size = 0

    def consume(block: bytes) -> None:
        nonlocal raw_size
        stored_hash.update(block)
        payload = block if decoder is None else decoder.decompress(block)
        if payload:
            out.write(payload)
            raw_hash.update(payload)
            whole_hash.update(payload)
            raw_size += len(payload)

    if backend == "local":
        path = Path(entry["path"]) if entry.get("path") else (
            chunk_dir / entry["name"] if chunk_dir else None)
        if path is None or not path.is_file():
            raise SplitError(f"本地块文件不存在: {entry['name']}（用 --chunk-dir 指定块目录）")
        with open(path, "rb") as fp:
            while True:
                block = fp.read(READ_BLOCK)
                if not block:
                    break
                consume(block)
    elif backend == "git":
        if repo_dir is None:
            raise SplitError("内部错误: git 还原缺少临时仓库")
        ref = entry.get("ref")
        if not ref:
            raise SplitError("状态里缺少 ref，无法定位 git 块")
        fetch = run_git(cfg.git, network_config(cfg.proxy) +
                        ["fetch", "--no-tags", cfg.remote, f"+{ref}:{ref}"],
                        cwd=repo_dir, timeout=cfg.timeout)
        if fetch.returncode != 0:
            raise SplitError(scrub((fetch.stderr or fetch.stdout or "").strip()[-500:], cfg.remote))
        proc = subprocess.Popen(
            [cfg.git, "-C", str(repo_dir), "cat-file", "blob", f"{ref}:{entry['name']}"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=git_env())
        try:
            while True:
                block = proc.stdout.read(READ_BLOCK)
                if not block:
                    break
                consume(block)
        finally:
            stderr = proc.stderr.read().decode("utf-8", "replace")
            proc.stdout.close()
            proc.stderr.close()
            if proc.wait() != 0:
                raise SplitError(stderr.strip()[-500:] or "git cat-file 失败")
    else:
        if remote is None:
            raise SplitError(f"内部错误: {backend} 还原缺少 API 客户端")
        remote.download(entry, consume)

    if decoder is not None:
        flush = getattr(decoder, "flush", None)
        if callable(flush):
            tail = flush()
            if tail:
                out.write(tail)
                raw_hash.update(tail)
                whole_hash.update(tail)
                raw_size += len(tail)

    if entry.get("stored_sha256") and stored_hash.hexdigest() != entry["stored_sha256"]:
        raise SplitError(f"存储哈希不匹配（期望 {entry['stored_sha256']}，"
                         f"实际 {stored_hash.hexdigest()}）")
    if entry.get("sha256") and raw_hash.hexdigest() != entry["sha256"]:
        raise SplitError(f"块哈希不匹配（期望 {entry['sha256']}，实际 {raw_hash.hexdigest()}）")
    if entry.get("size") is not None and raw_size != entry["size"]:
        raise SplitError(f"块大小不匹配（期望 {entry['size']}，实际 {raw_size}）")
    return raw_size


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

def run_status(args) -> int:
    source = Path(args.file).expanduser().resolve()
    data = load_state_for(source, Path(args.state_dir))
    entries = data["chunks"]
    done = sum(1 for item in entries if item["status"] == "uploaded")
    if args.json:
        payload = json.loads(json.dumps(data, ensure_ascii=False))
        if payload.get("token"):
            payload["token"] = "***"
        if payload.get("proxy"):
            payload["proxy"] = "***"
        payload["remote"] = redact_url(payload.get("remote") or "")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(f"源文件    : {data.get('source')}")
    print(f"大小      : {human_bytes(data.get('size', 0))}")
    print(f"切块      : {len(entries)} × {human_bytes(data.get('chunk_size', 0))} | "
          f"压缩 {data.get('compression')} | 后端 {data.get('backend')}")
    print(f"远端      : {redact_url(data.get('remote') or '') or '(codeup 配置默认)'}")
    print(f"仓库/分支 : {data.get('repo_name') or '-'} / {data.get('branch') or '-'}")
    print(f"整文件SHA : {data.get('sha256') or '未记录'}")
    print(f"状态文件  : {state_path_for(Path(args.state_dir), source)}")
    print(f"进度      : {done}/{len(entries)} 已上传")
    print()
    print(f"{'#':>4} | {'状态':<9} | {'原始':>10} | {'存储':>10} | 名称")
    print("-" * 90)
    for item in entries:
        print(f"{item['index']:>4} | {item['status']:<9} | "
              f"{human_bytes(item['size']):>10} | "
              f"{human_bytes(item.get('stored_size') or 0):>10} | {item['name']}"
              + (f"  ← {item['error'][:60]}" if item.get("error") else ""))
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-v", "--verbose", type=int, default=2,
                        help="日志级别: 0=Error 1=Warn 2=Info 3=Debug+网络连接详情（类似 curl -vvv）")
    common.add_argument("--state-dir", default=str(Path.home() / ".large_split"),
                        help="状态文件目录（默认 ~/.large_split，JSON 很小，可随仓库提交）")
    common.add_argument("--work-dir", default=str(Path(tempfile.gettempdir()) / "large_split_work"),
                        help="临时仓库与块缓存目录（默认系统临时目录，可在另一个盘）")
    common.add_argument("--git", default=os.environ.get("GIT_PATH") or os.environ.get("GIT") or "",
                        help="git 可执行文件路径")
    common.add_argument("--proxy", default="",
                        help="网络代理，如 http://127.0.0.1:7890（默认沿用状态/环境 GIT_PROXY）")
    common.add_argument("--retry", type=int, default=3, help="单块失败重试次数（默认 3）")
    common.add_argument("--timeout", type=int, default=3600,
                        help="单块上传/下载超时秒数（默认 3600）")
    common.add_argument("--token", default="",
                        help="GitHub/Codeup token（默认沿用状态，其次 GITHUB_TOKEN/"
                             "ALIYUN_TOKEN/!config.json）")
    common.add_argument("--branch", default="",
                        help="目标分支（github/codeup 后端；默认 github 用 large-split/<key>，"
                             "codeup 用 master）")
    common.add_argument("--domain", default=os.environ.get("ALIYUN_DOMAIN", ""),
                        help="Codeup 域名（默认读 !config.json 的 DEFAULT_DOMAIN，"
                             "再退回 codeup.aliyuncs.com）")
    common.add_argument("--org-id", default=os.environ.get("ALIYUN_ORG_ID", ""),
                        help="Codeup 组织 ID（默认取域名的 - 前缀）")
    common.add_argument("--repo-name", default=os.environ.get("ALIYUN_REPO", ""),
                        help="Codeup 仓库名（默认读 --remote；都没有则用 aliyun_git 默认仓库）")

    parser = argparse.ArgumentParser(
        description="大文件检测 / 流式切块 / 分块上传（git 或 GitHub Releases）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    detect = subparsers.add_parser("detect", parents=[common],
                                   help="检测文件类型、熵、压缩收益、切块与后端建议")
    detect.add_argument("target", help="文件或目录")
    detect.add_argument("--threshold", default="100mb",
                        help="目录模式只列 ≥ 该大小的文件（默认 100mb）")
    detect.add_argument("--top", type=int, default=20, help="目录模式最多展示多少个（默认 20）")
    detect.add_argument("--sha256", action="store_true", help="顺带计算整文件 SHA-256（多读一遍）")

    split = subparsers.add_parser("split", parents=[common], help="只做本地流式切块（不联网）")
    split.add_argument("file")
    split.add_argument("--out", default="", help="块输出目录（默认 <文件>.parts）")
    split.add_argument("--chunk-size", type=parse_size_str, default=None,
                       help="每块大小（默认 900mb，支持 300mb/1.5gb 等写法）")
    split.add_argument("--compress", choices=["auto", "none", "gzip", "xz", "zstd"],
                       default="auto", help="压缩算法（默认自动检测后决定）")
    split.add_argument("--zstd-level", type=int, default=10, help="zstd 压缩级别（默认 10）")
    split.add_argument("--dry-run", action="store_true", help="只打印计划（含磁盘空间检查）")
    split.add_argument("--yes", "-y", action="store_true", help="跳过写盘前的人工确认")
    split.add_argument("--reset", action="store_true", help="丢弃旧状态重新切")

    upload = subparsers.add_parser("upload", parents=[common],
                                   help="流式切块 + 多线程分块上传（可断点续传）")
    upload.add_argument("file")
    upload.add_argument("--remote", default="",
                        help="远程仓库地址（含 token 时自动脱敏日志）；"
                             "codeup 后端可省略，自动用 !config.json 的连接信息")
    upload.add_argument("--backend",
                        choices=["git", "release", "github", "codeup", "aliyun"],
                        default="",
                        help="默认沿用状态文件记录（无状态时 git）；"
                             "git=每块一个分支（≤100MiB）；release=GitHub Releases（≤2GiB）；"
                             "github=GitHub Contents（≤75MB）；"
                             "codeup/aliyun=Codeup，≤50MB 走 OpenAPI，>50MB 自动走 LFS（≤2GiB）")
    upload.add_argument("--chunk-size", type=parse_size_str, default=None,
                        help="每块大小（git 默认 100mb，release 默认 900mb，"
                             "github 默认 74mb（75MB 安全线），codeup 默认 512mb）")
    upload.add_argument("--compress", choices=["auto", "none", "gzip", "xz", "zstd"],
                        default="auto", help="压缩算法（默认自动检测后决定）")
    upload.add_argument("--zstd-level", type=int, default=10, help="zstd 压缩级别（默认 10）")
    upload.add_argument("--workers", type=int, default=3, help="并行上传块数（默认 3）")
    upload.add_argument("--cache-budget", type=parse_size_str, default=DEFAULT_CACHE_BUDGET,
                        help="本地在传块总字节预算（默认 800mb），限制临时缓存占用")
    upload.add_argument("--ref-prefix", default="",
                        help="git 后端 ref 前缀（默认 large-split/<key>）")
    upload.add_argument("--keep-chunks", action="store_true",
                        help="上传成功后保留本地块文件（默认删除以省空间）")
    upload.add_argument("--no-prehash", action="store_true",
                        help="跳过整文件 SHA-256 预扫描（省一次全文件读取）")
    upload.add_argument("--prehash", action="store_true",
                        help="续传时也强制先算整文件 SHA-256（默认续传直接开始传输）")
    upload.add_argument("--dry-run", action="store_true", help="只打印计划")
    upload.add_argument("--reset", action="store_true", help="丢弃旧状态重新开始")

    restore = subparsers.add_parser("restore", parents=[common],
                                    help="按顺序下载/读取分块，还原并校验")
    restore.add_argument("file", nargs="?", help="源文件路径（用于定位状态文件）")
    restore.add_argument("--state", default="", help="直接指定状态文件路径")
    restore.add_argument("--remote", default="", help="远程仓库地址")
    restore.add_argument("--backend",
                         choices=["auto", "git", "release", "github", "codeup",
                                  "aliyun", "local"],
                         default="auto", help="默认按状态文件记录的后端还原")
    restore.add_argument("--out", required=True, help="还原输出文件")
    restore.add_argument("--manifest-ref", default="",
                         help="状态文件丢失时，从远端 manifest 分支读取清单并还原，"
                              "如 refs/heads/large-split/<key>/manifest")
    restore.add_argument("--chunk-dir", default="", help="local 后端的块目录（默认用状态里的路径）")
    restore.add_argument("--overwrite", action="store_true", help="允许覆盖已存在的输出文件")
    restore.add_argument("--keep-going", action="store_true",
                         help="单块失败继续尝试其余块（最终仍返回非 0）")

    status = subparsers.add_parser("status", parents=[common], help="查看切块与上传进度")
    status.add_argument("file")
    status.add_argument("--json", action="store_true", help="输出原始状态 JSON")

    return parser


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    commands = {"detect", "split", "upload", "restore", "status"}
    if not raw:
        build_parser().print_help()
        return 0
    if raw[0] not in commands and raw[0] not in ("-h", "--help"):
        # 省略子命令时默认 upload：直接传文件路径即可续传
        raw = ["upload", *raw]
    parser = build_parser()
    args = parser.parse_args(raw)
    setup_logging(args.verbose)
    try:
        if args.command == "detect":
            return detect_path(Path(args.target).expanduser().resolve(),
                               parse_size_str(args.threshold, 100 * 1024 ** 2),
                               max(1, args.top), args.sha256)
        if args.command == "split":
            return run_split(args)
        if args.command == "upload":
            return run_upload(args)
        if args.command == "restore":
            return run_restore(args)
        if args.command == "status":
            return run_status(args)
        parser.error(f"未知命令: {args.command}")
        return 2
    except SplitError as error:
        LOGGER.error(str(error))
        return 1
    except KeyboardInterrupt:
        LOGGER.warning("\n[CANCEL] 已中断；已完成块的状态已保存，重跑同一命令即可续传。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
