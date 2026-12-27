"""Resolve paginated Codex rollout prefixes, without following paths from metadata."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from typing import BinaryIO, Callable, ContextManager

from backports import zstd


class HistoryError(ValueError):
    """A portable conversation cannot be made from these segments."""


_UUID = r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}"
ROLLOUT_SUFFIXES = (".jsonl", ".jsonl.zst")
_ROLLOUT = re.compile(rf"rollout-(?:.+-)?({_UUID})(?:_({_UUID}))?\.jsonl", re.I)


def rollout_ids(filename: str) -> tuple[str, str] | None:
    match = _ROLLOUT.fullmatch(filename.removesuffix(".zst"))
    if match:
        logical, physical = match.groups()
        return logical.lower(), (physical or logical).lower()
    return None


@dataclass(frozen=True)
class Source:
    name: str
    open: Callable[[], ContextManager[BinaryIO]]
    size: int | None  # Compressed ancestors only have a known decoded prefix length.


@contextmanager
def decoded(stream, name):
    """Read native Zstd rollouts without modifying the original Codex home."""
    if not name.endswith(".jsonl.zst"):
        yield stream
        return
    try:
        with zstd.ZstdFile(stream, "rb", options={zstd.DecompressionParameter.window_log_max: 27}) as reader:
            yield reader
    except (zstd.ZstdError, EOFError) as exc:
        raise HistoryError("Codex 压缩会话损坏或被截断，无法完整读取") from exc


def _file_stamp(stream):
    """Use the open handle, not a path that may already name a different file."""
    remote_stat = getattr(stream, "stat", None)
    if callable(remote_stat):
        info = remote_stat()
    else:
        try:
            info = os.fstat(stream.fileno())
        except (AttributeError, io.UnsupportedOperation):
            return None  # ZIP members and in-memory streams have no file identity.
    return tuple(getattr(info, field, None) for field in (
        "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_mtime", "st_ctime_ns",
    ))


class _Header(dict):
    """Carry the file stamp separately from the JSON that will be exported."""
    stamp: tuple | None


def header_digest(header):
    # Keep a bounded snapshot even when a long chain has very large headers.
    return hashlib.sha256(json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode()).digest()


def _parse(raw: bytes) -> dict:
    try:
        item = json.loads(raw)
        if isinstance(item, dict):
            return item
    except (UnicodeDecodeError, json.JSONDecodeError):
        pass
    raise HistoryError("Codex 分页历史包含无效记录，已停止迁移")


def read_header(stream: BinaryIO, limit: int) -> dict | None:
    # Match session_migration._codex_header: the first nonempty session_meta
    # wins. Bound the entire scan, not just each individual preamble line.
    remaining = limit
    nonblank_prefix = False
    for _ in range(200):
        line = stream.readline(remaining + 1)
        if not line:
            break
        if len(line) > remaining:
            if b"session_meta" in line[:1024]:
                raise HistoryError("Codex 分页历史头部过长")
            break
        remaining -= len(line)
        text = line.decode("utf-8-sig", errors="replace").strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            obj = None
        if (not isinstance(obj, dict) or obj.get("type") != "session_meta"
                or not isinstance(obj.get("payload"), dict) or not obj["payload"]):
            nonblank_prefix = True
            continue
        if nonblank_prefix and depends_on_history(obj):
            # Never silently drop other records in order to flatten a segment.
            raise HistoryError("Codex 分页历史头部之前存在非空记录，无法安全合并")
        header = _Header(obj)
        header.stamp = _file_stamp(stream)
        return header
    return None


def depends_on_history(header: dict | None) -> bool:
    if not header:
        return False
    meta = header["payload"]
    return meta.get("history_base") is not None or (
        meta.get("history_mode") == "paginated" and header.get("ordinal", 0) != 0
    )


@dataclass(frozen=True)
class Segment:
    source: Source
    start: int
    end: int | None
    length: int
    header_digest: bytes
    stamp: tuple | None


@dataclass
class History:
    header: dict
    segments: list[Segment]
    missing: str = ""

    @classmethod
    def resolve(cls, leaf, header, lookup, *, line_limit: int, byte_limit: int):
        """Follow immutable rollout IDs, retaining the exact byte cut of each parent."""
        result = cls(header, [])
        seen = set()
        ids = rollout_ids(leaf.name)
        if ids and str(header["payload"].get("id", "")).lower() != ids[0]:
            raise HistoryError("Codex 当前历史身份不匹配，已取消合并")
        src, head, end, length = leaf, header, None, leaf.size
        while True:
            start = head.get("ordinal", 0)
            if type(start) is not int or start < 0 or (end is not None and start >= end):
                raise HistoryError("Codex 分页历史起始序号无效")
            if (length is None or length <= 0 or length > byte_limit
                    or (src.size is not None and length > src.size)):
                raise HistoryError("Codex 分页历史被截断或超过迁移包上限")
            byte_limit -= length
            result.segments.append(Segment(src, start, end, length, header_digest(head), getattr(head, "stamp", None)))
            base = head["payload"].get("history_base")
            if base is None:
                if start:
                    result.missing = "未知来源"
                break
            if not isinstance(base, dict):
                raise HistoryError("Codex 分页引用无效")
            parent = base.get("thread_id")
            end, length = base.get("end_ordinal_exclusive"), base.get("end_byte_offset")
            if (not isinstance(parent, str) or not re.fullmatch(_UUID, parent, re.I)
                    or type(end) is not int or end != start or end <= 0
                    or type(length) is not int or length <= 0):
                raise HistoryError("Codex 分页历史引用、序号或字节边界无效")
            parent = parent.lower()
            if parent in seen or len(seen) >= 1024:
                raise HistoryError("Codex 分页历史引用循环或层数过多")
            seen.add(parent)
            src = lookup(parent)
            if src is None:
                result.missing = parent
                break
            with src.open() as handle:
                head = read_header(handle, line_limit)
            ids = rollout_ids(src.name)
            if (not head or not ids or ids[1] != parent
                    or str(head["payload"].get("id", "")).lower() != ids[0]):
                raise HistoryError("Codex 前段历史身份不匹配，已取消合并")
        result.segments.reverse()
        return result

    def write(self, target, *, line_limit: int, byte_limit: int) -> int:
        """Emit one self-contained JSONL with the leaf's identity and contiguous ordinals."""
        written = count = 0

        def emit(item):
            nonlocal written, count
            item["ordinal"] = count
            data = json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
            if len(data) > line_limit or written + len(data) > byte_limit:
                raise HistoryError("合并后的 Codex 分页历史超出大小限制")
            if target.write(data) != len(data):
                raise HistoryError("Codex 分页历史写入不完整")
            written += len(data)
            count += 1

        meta = dict(self.header["payload"])
        meta.pop("history_base", None)
        boundary = meta.get("subagent_history_start_ordinal")
        if type(boundary) is int:
            # A boundary in an ancestor must not shift for headers after it.
            removed = sum(segment.start < boundary for segment in self.segments[1:])
            meta["subagent_history_start_ordinal"] = max(
                1, boundary - self.segments[0].start - removed,
            )
        emit({**self.header, "payload": meta})
        for segment in self.segments:
            left, ordinal = segment.length, segment.start
            with segment.source.open() as source:
                if segment.stamp is not None and _file_stamp(source) != segment.stamp:
                    raise HistoryError("Codex 分页历史文件已变化，请重新导出")
                while left:
                    raw = source.readline(min(left, line_limit + 1))
                    if not raw or len(raw) > min(left, line_limit):
                        raise HistoryError("Codex 分页历史被截断或单行过长")
                    left -= len(raw)
                    if not left and segment.end is not None and not raw.endswith(b"\n") and source.read(1):
                        raise HistoryError("Codex 分页历史前缀未在行边界结束")
                    # Empty preamble lines consume bytes but no ordinals.
                    if ordinal == segment.start and not raw.removeprefix(b"\xef\xbb\xbf").strip():
                        if not left:
                            raise HistoryError("Codex 分页历史缺少头部")
                        continue
                    item = _parse(raw)
                    if type(item.get("ordinal")) is not int or item["ordinal"] != ordinal:
                        raise HistoryError("Codex 分页历史序号不连续")
                    if ordinal == segment.start:
                        if item.get("type") != "session_meta" or header_digest(item) != segment.header_digest:
                            raise HistoryError("Codex 分页历史头部已变化，请重新导出")
                    else:
                        emit(item)
                    ordinal += 1
                if segment.end is not None and ordinal != segment.end:
                    raise HistoryError("Codex 分页历史字节边界与序号不符")
                if segment.end is None and source.read(1):
                    raise HistoryError("Codex 会话仍在写入，请稍后重试")
                if segment.stamp is not None and _file_stamp(source) != segment.stamp:
                    raise HistoryError("Codex 分页历史文件已变化，请重新导出")
        return written
