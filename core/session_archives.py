"""Content-aware archive destinations and a bounded, read-only archive catalog."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from core import session_clients

_REVISION = re.compile(r"[a-f0-9]{16}")
_ID = re.compile(r"[\w-]{1,256}")
_PREVIEW_LIMIT = 64 * 1024


def _status(base: Path, files: dict[str, bytes]) -> str:
    from core import session_migration as sm

    found = 0
    for name, data in files.items():
        path = sm._safe_destination(base, name)
        if not sm._validate_local_import_destination(base, path):
            continue
        info = sm._validate_local_source_file(path, base)
        if info.st_size != len(data):
            return "different"
        with sm._open_validated_local_source(path, base, info) as stream:
            offset = 0
            while block := stream.read(128 * 1024):
                if block != data[offset:offset + len(block)]:
                    return "different"
                offset += len(block)
            if offset != len(data):
                return "different"
        found += 1
    if name.startswith("opencode/") and sm._local_directory_is_safe(path.parent):
        # An older snapshot may include additional children. Never present
        # those stale imports as part of the new numbered sequence.
        for child in path.parent.iterdir():
            if re.fullmatch(r"\d{4}-ses[\w-]+\.json", child.name) and child.relative_to(base).as_posix() not in files:
                return "different"
    if not found:
        return "new"
    return "identical" if found == len(files) else "different"


def plan(base: Path, provider: str, files: dict[str, bytes]):
    """Keep the original, including user edits. A repeat of a revision is a no-op."""
    if provider not in session_clients.ARCHIVE or not files:
        raise ValueError("无效的会话归档")
    status = _status(base, files)
    if status != "different":
        return files, status
    digest = hashlib.sha256()
    for name, data in sorted(files.items()):
        digest.update(name.encode() + b"\0")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    version = digest.hexdigest()[:16]
    revised = {f"{provider}/versions/{version}/{name.split('/', 1)[1]}": data for name, data in files.items()}
    status = _status(base, revised)
    if status == "different":
        raise ValueError("该版本的归档已被改动或不完整。请先将它移到其他位置，再重新导入。")
    return revised, "revision" if status == "new" else status


@dataclass(frozen=True)
class Archive:
    provider: str
    session_id: str
    title: str
    path: Path
    modified_ns: int
    revision: str

    @property
    def tool(self):
        return session_clients.CLIENTS[self.provider].name


def _folders(root):
    from core.session_migration import _local_directory_is_safe

    if _local_directory_is_safe(root):
        for child in root.iterdir():
            if _local_directory_is_safe(child):
                yield child


def _entries(folder, key):
    if key == "opencode":
        from core.session_migration import _local_directory_is_safe

        for version in ("v1", "v2"):
            for group in _folders(folder / version):
                if re.fullmatch(r"ses[A-Za-z0-9_-]{1,96}", group.name) and _local_directory_is_safe(group):
                    yield group.name, group / f"0001-{group.name}.json"
    else:
        for path in folder.glob(f"{key}-*.md"):
            sid = path.stem[len(key) + 1:]
            if _ID.fullmatch(sid):
                yield sid, path


def _title(path, data):
    if path.suffix == ".json":
        # Do not decode the entire transcript to populate a list row.
        match = re.search(r'"title"\s*:\s*("(?:[^"\\]|\\.){1,1024}")', data)
        return json.loads(match[1]) if match else ""
    if path.name.startswith("zcode-"):
        data = data.partition("## 主对话")[2]
    return next((line.strip() for line in data.splitlines() if line.startswith("    ") and line.strip()), "")


def list_archives():
    """Only known file layouts. No path from a document is ever opened."""
    from core import session_migration as sm

    base = session_clients.archive_root()
    if not sm._local_directory_is_safe(base):
        return []
    records = []
    for key in session_clients.ARCHIVE:
        root = base / key
        if not sm._local_directory_is_safe(root):
            continue
        revisions = [p for p in _folders(root / "versions") if _REVISION.fullmatch(p.name)]
        for folder in [root, *revisions]:
            for sid, path in _entries(folder, key):
                try:
                    info = sm._validate_local_source_file(path, base)
                    if info.st_nlink > 1:
                        continue
                    with sm._open_validated_local_source(path, base, info) as fp:
                        data = fp.read(_PREVIEW_LIMIT).decode("utf-8", "replace")
                    title = " ".join(_title(path, data).split())[:100] or sid
                    records.append(Archive(key, sid, title, path, info.st_mtime_ns,
                                           "" if folder == root else folder.name))
                except (ValueError, OSError):
                    continue
    return sorted(records, key=lambda row: row.modified_ns, reverse=True)


def archive_matches(records, query=""):
    """Yield the newest matching record and all versions in their original order."""
    groups = {}
    terms = query.casefold().split()
    for row in records:
        groups.setdefault((row.provider, row.session_id), []).append(row)
    for group in groups.values():
        if not terms:
            yield group[0], group
            continue
        for row in group:
            text = f"{row.tool} {row.session_id} {row.title}".casefold()
            if all(term in text for term in terms):
                yield row, group
                break


def grouped_archives(records, query=""):
    return [group for _, group in archive_matches(records, query)]


def read_excerpt(path):
    """Read plain text only. A long archive should never freeze the Tk event loop."""
    from core import session_migration as sm

    base = session_clients.archive_root()
    info = sm._validate_local_source_file(path, base)
    if path.suffix != ".md" or info.st_nlink > 1:
        raise ValueError("请选择归档正文。")
    with sm._open_validated_local_source(path, base, info) as fp:
        if info.st_size <= 2 * _PREVIEW_LIMIT:
            return fp.read(2 * _PREVIEW_LIMIT).decode("utf-8")
        head = fp.read(_PREVIEW_LIMIT).decode("utf-8", "ignore")
        fp.seek(-_PREVIEW_LIMIT, 2)
        tail = fp.read(_PREVIEW_LIMIT).decode("utf-8", "ignore")
    return head + "\n\n… 预览仅显示开头和末尾。完整内容请打开归档文档。…\n\n" + tail
