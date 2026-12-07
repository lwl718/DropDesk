"""DropDesk 本地持久化存储、文件安全落盘与缩略图生成模块。

核心约束：
- SQLite 必须开启 WAL 模式，所有写操作通过 RLock 收口至单一写入层，彻底防止跨线程 database is locked；
- 文件落盘严格过滤非法字符与路径穿越，重名自动编号，上传先落 .part 后原子 os.replace；
- 图片通过 Pillow 生成轻量 WebP 缩略图（含 EXIF 方向矫正），绝不修改原图字节；
- 删除/清空历史默认仅删除记录；即使用户勾选删除磁盘文件，也绝不删除电脑零拷贝引用（storage_mode='ref'）的用户原文件。
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
import uuid
import weakref
import zipfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
}

WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
DISK_SAFETY_MARGIN = 1024 * 1024 * 1024  # 1 GB 磁盘安全水位，避免写满拖垮 SQLite WAL
MAX_UPLOAD_FILE_SIZE = 20 * 1024 * 1024 * 1024  # 20 GB 单文件上传上限


class DiskSpaceError(OSError):
    """目标磁盘剩余空间低于安全水位或写入遇 ENOSPC 时抛出。"""

    def __init__(self, message: str = "电脑磁盘剩余空间不足，无法继续上传"):
        super().__init__(errno.ENOSPC, message)


def is_enospc_error(exc: BaseException) -> bool:
    if isinstance(exc, DiskSpaceError):
        return True
    if isinstance(exc, OSError):
        return exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) == 112
    return False


def get_app_data_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        base = Path(local_app_data) / "DropDesk"
    else:
        base = Path.home() / ".dropdesk"
    base.mkdir(parents=True, exist_ok=True)
    return base


def load_optional_config(project_dir: Path | None = None) -> dict[str, Any]:
    """读取可选的 config.json（支持 save_dir / port 覆盖），无文件时返回空字典。"""
    candidates: list[Path] = []
    if project_dir is not None:
        candidates.append(project_dir / "config.json")
    candidates.append(get_app_data_dir() / "config.json")

    for cfg_path in candidates:
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    logging.info("已加载外部配置: %s", cfg_path)
                    return data
            except Exception as exc:
                logging.warning("读取配置 %s 失败，使用默认配置: %s", cfg_path, exc)
    return {}


def _get_windows_downloads_dir() -> Path | None:
    """通过 Windows 原生 SHGetKnownFolderPath(FOLDERID_Downloads) 获取真实「下载」目录。"""
    if os.name != "nt":
        return None
    try:
        folder_id = ctypes.create_string_buffer(
            uuid.UUID("{374DE290-123F-4565-9164-39C4925E467B}").bytes_le, 16
        )
        path_ptr = ctypes.c_wchar_p()
        hr = ctypes.windll.shell32.SHGetKnownFolderPath(
            folder_id, 0, None, ctypes.byref(path_ptr)
        )
        if hr == 0 and path_ptr.value:
            resolved = Path(path_ptr.value)
            ctypes.windll.ole32.CoTaskMemFree(path_ptr)
            return resolved
    except Exception as exc:
        logging.warning("读取 Windows KnownFolder Downloads 失败，将降级到默认路径: %s", exc)
    return None


def get_default_save_dir() -> Path:
    downloads_root = _get_windows_downloads_dir() or (Path.home() / "Downloads")
    save_dir = downloads_root / "DropDesk"
    save_dir.mkdir(parents=True, exist_ok=True)
    return save_dir


def sanitize_filename(raw_name: str, fallback_prefix: str = "file") -> str:
    """安全清洗文件名，防止路径穿越和 Windows 非法文件名。"""
    name = (raw_name or "").replace("\\", "/").split("/")[-1]
    name = INVALID_FILENAME_RE.sub("_", name).strip().rstrip(".")
    if not name or name in {".", ".."}:
        name = f"{fallback_prefix}_{int(time.time())}"

    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    else:
        ext = f".{ext[:16]}"

    if stem.upper() in WINDOWS_RESERVED_NAMES:
        stem = f"_{stem}"

    max_stem_len = max(16, 150 - len(ext))
    if len(stem) > max_stem_len:
        stem = stem[:max_stem_len].rstrip(". ")

    cleaned = f"{stem}{ext}"
    return cleaned or f"{fallback_prefix}_{int(time.time())}"


def guess_mime_type(file_name: str) -> str:
    mime, _ = mimetypes.guess_type(file_name)
    return mime or "application/octet-stream"


def is_image_filename(file_name: str) -> bool:
    return Path(file_name).suffix.lower() in IMAGE_EXTENSIONS


class Storage:
    """SQLite (WAL) 单一写入层与文件存储管理器。"""

    def __init__(
        self,
        db_path: Path | None = None,
        save_dir: Path | None = None,
        thumbs_dir: Path | None = None,
    ):
        app_data = get_app_data_dir()
        self.db_path = db_path or (app_data / "dropdesk.db")
        self.save_dir = (save_dir or get_default_save_dir()).resolve()
        self.thumbs_dir = (thumbs_dir or (app_data / "thumbs")).resolve()

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.save_dir.mkdir(parents=True, exist_ok=True)
        self.thumbs_dir.mkdir(parents=True, exist_ok=True)
        self.chunks_dir = (self.save_dir / ".dropdesk_uploads").resolve()
        self.tmp_zips_dir = (self.save_dir / ".dropdesk_tmp_zips").resolve()

        self._lock = threading.RLock()
        self._chunk_locks: weakref.WeakValueDictionary[str, threading.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._closed = False
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_db()
        self.cleanup_stale_chunked_uploads()
        self.cleanup_stale_root_parts()
        self.cleanup_stale_tmp_zips()

    def _init_db(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute("PRAGMA busy_timeout=5000;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    msg_type TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    file_name TEXT NOT NULL DEFAULT '',
                    file_size INTEGER NOT NULL DEFAULT 0,
                    mime_type TEXT NOT NULL DEFAULT '',
                    file_path TEXT NOT NULL DEFAULT '',
                    storage_mode TEXT NOT NULL DEFAULT 'none',
                    thumb_name TEXT NOT NULL DEFAULT '',
                    width INTEGER NOT NULL DEFAULT 0,
                    height INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_created ON messages(created_at)"
            )
            self._conn.commit()
            mode = cur.execute("PRAGMA journal_mode;").fetchone()[0]
            logging.info("SQLite 已就绪 (journal_mode=%s, path=%s)", mode, self.db_path)

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("存储服务已关闭")

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            if self._closed:
                return default
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row and row["value"] is not None else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self._ensure_open()
            self._conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                (key, str(value)),
            )
            self._conn.commit()

    def get_or_create_auth_secret(self) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = 'auth_secret'"
            ).fetchone()
            if row and row["value"]:
                return str(row["value"])
            secret = secrets.token_hex(32)
            self._conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('auth_secret', ?)",
                (secret,),
            )
            self._conn.commit()
            return secret

    def rotate_auth_secret(self) -> str:
        with self._lock:
            secret = secrets.token_hex(32)
            self._conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('auth_secret', ?)",
                (secret,),
            )
            self._conn.commit()
            logging.info("服务端签名密钥已轮换")
            return secret

    def create_part_path(self) -> Path:
        self.save_dir.mkdir(parents=True, exist_ok=True)
        return self.save_dir / f".dropdesk_{uuid.uuid4().hex}.part"

    def check_disk_space(
        self, required_bytes: int, safety_margin: int = DISK_SAFETY_MARGIN
    ) -> tuple[bool, int]:
        """检查保存目录所在分区是否满足 required_bytes + safety_margin。"""
        self.save_dir.mkdir(parents=True, exist_ok=True)
        free_bytes = shutil.disk_usage(self.save_dir).free
        needed = max(0, int(required_bytes)) + max(0, int(safety_margin))
        return free_bytes >= needed, free_bytes

    def cleanup_stale_root_parts(self, max_age_seconds: float = 48 * 3600) -> int:
        """启动时清理 save_dir 根目录下遗留超过 max_age_seconds 的 multipart .part 孤儿文件。"""
        if not self.save_dir.is_dir():
            return 0
        now = time.time()
        cleaned = 0
        for item in list(self.save_dir.glob(".dropdesk_*.part")):
            if not item.is_file():
                continue
            try:
                if now - item.stat().st_mtime > max_age_seconds:
                    item.unlink(missing_ok=True)
                    cleaned += 1
            except Exception:
                pass
        if cleaned:
            logging.info("已自动清理 %d 个过期临时上传 .part 文件", cleaned)
        return cleaned

    # ---------------- 分片断点续传管理 ----------------

    @staticmethod
    def compute_upload_id(
        sender: str,
        file_name: str,
        file_size: int,
        last_modified: int,
        content_sample_hash: str = "",
    ) -> str:
        clean_name = sanitize_filename(file_name)
        sample = str(content_sample_hash or "").strip().lower()
        raw = f"{sender}|{clean_name}|{int(file_size)}|{int(last_modified)}|{sample}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    @staticmethod
    def is_valid_upload_id(upload_id: str) -> bool:
        return bool(re.fullmatch(r"[0-9a-f]{32}", upload_id or ""))

    def get_chunk_lock(self, upload_id: str) -> threading.Lock:
        with self._lock:
            lock = self._chunk_locks.get(upload_id)
            if lock is None:
                lock = threading.Lock()
                self._chunk_locks[upload_id] = lock
            return lock

    def _chunk_paths(self, upload_id: str, ensure_dir: bool = False) -> tuple[Path, Path]:
        if ensure_dir:
            self.chunks_dir.mkdir(parents=True, exist_ok=True)
        return (
            self.chunks_dir / f"{upload_id}.part",
            self.chunks_dir / f"{upload_id}.meta.json",
        )

    def init_chunked_upload(
        self,
        sender: str,
        file_name: str,
        file_size: int,
        last_modified: int,
        content_sample_hash: str = "",
    ) -> dict[str, Any]:
        """初始化或恢复分片续传会话；预检磁盘余量，若已有合法断点则显式截断半截脏字节。"""
        clean_name = sanitize_filename(file_name)
        sample_hash = str(content_sample_hash or "").strip().lower()
        upload_id = self.compute_upload_id(
            sender, clean_name, file_size, last_modified, sample_hash
        )
        part_path, meta_path = self._chunk_paths(upload_id, ensure_dir=True)

        with self.get_chunk_lock(upload_id):
            offset = 0
            resumed = False
            if meta_path.is_file() and part_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if (
                        meta.get("file_size") == int(file_size)
                        and meta.get("file_name") == clean_name
                        and meta.get("sender") == sender
                        and str(meta.get("sample_hash", "")) == sample_hash
                    ):
                        safe_offset = self.truncate_part_to_offset(upload_id)
                        if safe_offset is not None:
                            offset = safe_offset
                            resumed = offset > 0
                except Exception as exc:
                    logging.warning("读取断点续传元数据失败，将重新开始 (%s): %s", upload_id, exc)
                    offset = 0

            # 磁盘空间防线：剩余空间至少覆盖本次仍需写入的字节 + 1GB 安全水位
            remaining_bytes = max(0, int(file_size) - offset)
            has_space, free_bytes = self.check_disk_space(remaining_bytes)
            if not has_space:
                logging.error(
                    "分片上传空间预检失败 (%s): need=%d + margin=%d, free=%d",
                    clean_name,
                    remaining_bytes,
                    DISK_SAFETY_MARGIN,
                    free_bytes,
                )
                raise DiskSpaceError(
                    "电脑保存目录所在磁盘剩余空间不足（需预留至少 1 GB 安全空间），请清理磁盘后重试"
                )

            if not resumed and offset == 0:
                with open(part_path, "wb"):
                    pass

            meta_data = {
                "upload_id": upload_id,
                "sender": sender,
                "file_name": clean_name,
                "file_size": int(file_size),
                "last_modified": int(last_modified),
                "sample_hash": sample_hash,
                "offset": offset,
                "updated_at": time.time(),
            }
            tmp_meta = meta_path.with_suffix(".tmp")
            tmp_meta.write_text(
                json.dumps(meta_data, ensure_ascii=False), encoding="utf-8"
            )
            os.replace(tmp_meta, meta_path)
            return {
                "upload_id": upload_id,
                "file_name": clean_name,
                "file_size": int(file_size),
                "offset": offset,
                "resumed": resumed,
                "part_path": part_path,
            }

    def get_chunked_session(self, upload_id: str) -> dict[str, Any] | None:
        """严格只读查询分片会话状态（绝不修改或截断磁盘上的 .part 文件）。"""
        if not self.is_valid_upload_id(upload_id):
            return None
        part_path, meta_path = self._chunk_paths(upload_id)
        if not meta_path.is_file() or not part_path.is_file():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            disk_size = part_path.stat().st_size
            safe_offset = max(
                0, min(int(meta.get("offset", 0)), disk_size, int(meta["file_size"]))
            )
            meta["offset"] = safe_offset
            meta["disk_size"] = disk_size
            meta["part_path"] = part_path
            meta["meta_path"] = meta_path
            return meta
        except Exception as exc:
            logging.warning("读取分片会话失败 (%s): %s", upload_id, exc)
            return None

    def truncate_part_to_offset(self, upload_id: str) -> int | None:
        """显式将 .part 截断到 meta 已确认的安全偏移量。调用方必须已持有该 upload_id 的 chunk lock。"""
        if not self.is_valid_upload_id(upload_id):
            return None
        part_path, meta_path = self._chunk_paths(upload_id)
        if not meta_path.is_file() or not part_path.is_file():
            return None
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        disk_size = part_path.stat().st_size
        safe_offset = max(
            0, min(int(meta.get("offset", 0)), disk_size, int(meta["file_size"]))
        )
        if disk_size != safe_offset:
            with open(part_path, "r+b") as fp:
                fp.truncate(safe_offset)
        return safe_offset

    def remove_chunked_files(self, upload_id: str) -> bool:
        """清理分片临时文件（.part / .meta.json / .tmp）。调用方必须已持有该 upload_id 的 chunk lock。"""
        if not self.is_valid_upload_id(upload_id):
            return False
        part_path, meta_path = self._chunk_paths(upload_id)
        removed = False
        for p in (part_path, meta_path, meta_path.with_suffix(".tmp")):
            if p.exists():
                try:
                    p.unlink(missing_ok=True)
                    removed = True
                except Exception:
                    pass
        return removed

    def save_chunked_offset(self, upload_id: str, new_offset: int) -> None:
        _, meta_path = self._chunk_paths(upload_id)
        if not meta_path.is_file():
            return
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["offset"] = int(new_offset)
        meta["updated_at"] = time.time()
        tmp_meta = meta_path.with_suffix(".tmp")
        tmp_meta.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_meta, meta_path)

    def abort_chunked_upload(
        self, upload_id: str, expected_sender: str | None = None
    ) -> bool:
        if not self.is_valid_upload_id(upload_id):
            return False
        part_path, meta_path = self._chunk_paths(upload_id)
        lock = self.get_chunk_lock(upload_id)
        if not lock.acquire(True, 3.0):
            raise TimeoutError("文件分片正在写入中，请稍后再取消")
        removed = False
        try:
            if expected_sender is not None and meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if meta.get("sender") != expected_sender:
                        raise PermissionError("无权取消其他设备的上传会话")
                except PermissionError:
                    raise
                except Exception:
                    pass
            removed = self.remove_chunked_files(upload_id)
        finally:
            lock.release()
        return removed

    def complete_chunked_upload(
        self, upload_id: str, expected_sender: str | None = None
    ) -> tuple[Path, str, str]:
        """校验分片归属与完整落盘后原子转正到 save_dir，返回 (final_path, final_name, sender)。"""
        if not self.is_valid_upload_id(upload_id):
            raise ValueError("无效的上传会话 ID")
        lock = self.get_chunk_lock(upload_id)
        if not lock.acquire(True, 10.0):
            raise TimeoutError("文件分片正在写入中，请稍后重试")
        try:
            session = self.get_chunked_session(upload_id)
            if not session:
                raise FileNotFoundError("上传会话不存在或已过期")
            sender = str(session["sender"])
            if expected_sender is not None and sender != expected_sender:
                raise PermissionError("会话权限不匹配")
            part_path: Path = session["part_path"]
            meta_path: Path = session["meta_path"]
            expected_size = int(session["file_size"])
            actual_size = part_path.stat().st_size
            if actual_size != expected_size or int(session["offset"]) != expected_size:
                raise ValueError(
                    f"文件尚未上传完整 ({actual_size}/{expected_size} 字节)"
                )
            final_path, final_name = self.finalize_part_file(
                part_path, str(session["file_name"])
            )
            meta_path.unlink(missing_ok=True)
            return final_path, final_name, sender
        finally:
            lock.release()

    def cleanup_stale_chunked_uploads(self, max_age_seconds: float = 48 * 3600) -> int:
        """启动时自动清理超过 max_age_seconds（默认 48 小时）的废弃断点碎片。"""
        if not self.chunks_dir.is_dir():
            return 0
        now = time.time()
        cleaned = 0
        for item in list(self.chunks_dir.iterdir()):
            if not item.is_file():
                continue
            try:
                if now - item.stat().st_mtime > max_age_seconds:
                    item.unlink(missing_ok=True)
                    cleaned += 1
            except Exception:
                pass
        if cleaned:
            logging.info("已自动清理 %d 个过期断点续传临时文件", cleaned)
        return cleaned

    def finalize_part_file(self, part_path: Path, raw_filename: str) -> tuple[Path, str]:
        """将上传完成的 .part 文件原子重命名到目标路径，冲突时自动追加编号。"""
        clean_name = sanitize_filename(raw_filename)
        stem = Path(clean_name).stem
        suffix = Path(clean_name).suffix

        with self._lock:
            self.save_dir.mkdir(parents=True, exist_ok=True)
            target = self.save_dir / clean_name
            idx = 1
            while target.exists():
                candidate_name = f"{stem} ({idx}){suffix}"
                target = self.save_dir / candidate_name
                idx += 1
            os.replace(part_path, target)
            return target, target.name

    def generate_thumbnail(self, source_path: Path) -> tuple[str, int, int]:
        """对图片生成轻量 WebP 缩略图（绝不改动原图）。先原地缩放再旋转以压低高像素图内存峰值。"""
        if not is_image_filename(source_path.name):
            return "", 0, 0
        try:
            with Image.open(source_path) as img:
                orig_w, orig_h = img.size
                orientation = 1
                try:
                    orientation = int(img.getexif().get(274, 1))
                except Exception:
                    orientation = 1
                if orientation in (5, 6, 7, 8):
                    orig_w, orig_h = orig_h, orig_w

                img.thumbnail((480, 480), Image.Resampling.LANCZOS)
                img = ImageOps.exif_transpose(img)
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
                thumb_name = f"{uuid.uuid4().hex}.webp"
                thumb_path = self.thumbs_dir / thumb_name
                self.thumbs_dir.mkdir(parents=True, exist_ok=True)
                img.save(thumb_path, format="WEBP", quality=80, method=4)
                return thumb_name, int(orig_w), int(orig_h)
        except Exception as exc:
            logging.warning("图片缩略图生成失败，将降级为普通文件 (%s): %s", source_path.name, exc)
            return "", 0, 0

    def add_text_message(self, sender: str, content: str) -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        with self._lock:
            self._ensure_open()
            cur = self._conn.execute(
                """
                INSERT INTO messages (msg_type, sender, content, storage_mode, created_at)
                VALUES ('text', ?, ?, 'none', ?)
                """,
                (sender, content, now_ms),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return dict(row)

    def add_file_message(
        self,
        sender: str,
        file_path: Path,
        display_name: str,
        storage_mode: str,
    ) -> dict[str, Any]:
        """登记已落盘文件（saved）或电脑零拷贝引用文件（ref）。"""
        resolved = file_path.resolve()
        file_size = resolved.stat().st_size
        mime_type = guess_mime_type(display_name)

        thumb_name, width, height = self.generate_thumbnail(resolved)
        msg_type = "image" if thumb_name else "file"
        now_ms = int(time.time() * 1000)

        try:
            with self._lock:
                self._ensure_open()
                cur = self._conn.execute(
                    """
                    INSERT INTO messages (
                        msg_type, sender, content, file_name, file_size,
                        mime_type, file_path, storage_mode, thumb_name,
                        width, height, created_at
                    )
                    VALUES (?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        msg_type,
                        sender,
                        display_name,
                        int(file_size),
                        mime_type,
                        str(resolved),
                        storage_mode,
                        thumb_name,
                        width,
                        height,
                        now_ms,
                    ),
                )
                self._conn.commit()
                row = self._conn.execute(
                    "SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)
                ).fetchone()
                return dict(row)
        except Exception:
            if thumb_name:
                self._safe_delete_thumb(thumb_name)
            raise

    def get_message(self, msg_id: int) -> dict[str, Any] | None:
        with self._lock:
            if self._closed:
                return None
            row = self._conn.execute(
                "SELECT * FROM messages WHERE id = ?", (msg_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_messages(
        self,
        limit: int = 50,
        before_id: int | None = None,
        after_id: int | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        limit = max(1, min(int(limit), 200))
        with self._lock:
            if self._closed:
                return [], False
            if after_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE id > ?
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (after_id, limit + 1),
                ).fetchall()
                has_more = len(rows) > limit
                items = [dict(r) for r in rows[:limit]]
                return items, has_more

            if before_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE id < ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (before_id, limit + 1),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM messages
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (limit + 1,),
                ).fetchall()

            has_more = len(rows) > limit
            items = [dict(r) for r in reversed(rows[:limit])]
            return items, has_more

    def _safe_delete_saved_file(self, file_path_str: str, storage_mode: str) -> None:
        """安全删除文件：仅允许删除 storage_mode == 'saved' 且确实在 save_dir 内的文件。"""
        if storage_mode != "saved" or not file_path_str:
            return
        try:
            target = Path(file_path_str).resolve()
            if self.save_dir in target.parents and target.is_file():
                target.unlink(missing_ok=True)
        except Exception as exc:
            logging.warning("删除已保存文件失败 (%s): %s", file_path_str, exc)

    def _safe_delete_thumb(self, thumb_name: str) -> None:
        if not thumb_name:
            return
        try:
            thumb_path = (self.thumbs_dir / Path(thumb_name).name).resolve()
            if self.thumbs_dir in thumb_path.parents and thumb_path.is_file():
                thumb_path.unlink(missing_ok=True)
        except Exception as exc:
            logging.warning("删除缩略图失败 (%s): %s", thumb_name, exc)

    def delete_message(self, msg_id: int, delete_saved_file: bool = False) -> bool:
        deleted = self.delete_messages_batch([msg_id], delete_saved_files=delete_saved_file)
        return len(deleted) > 0

    def delete_messages_batch(
        self, msg_ids: list[int], delete_saved_files: bool = False
    ) -> list[int]:
        """事务内批量删除多条消息记录；即使用户勾选删文件，也绝不删除电脑零拷贝引用（ref）原文件。"""
        clean_ids = sorted({int(i) for i in msg_ids if int(i) > 0})
        if not clean_ids:
            return []
        placeholders = ",".join("?" for _ in clean_ids)
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(
                f"SELECT id, file_path, storage_mode, thumb_name FROM messages WHERE id IN ({placeholders})",
                clean_ids,
            ).fetchall()
            if not rows:
                return []
            deleted_ids = [int(r["id"]) for r in rows]
            self._conn.execute(
                f"DELETE FROM messages WHERE id IN ({placeholders})",
                clean_ids,
            )
            self._conn.commit()

        for row in rows:
            self._safe_delete_thumb(str(row["thumb_name"] or ""))
            if delete_saved_files:
                self._safe_delete_saved_file(
                    str(row["file_path"] or ""), str(row["storage_mode"] or "none")
                )
        return deleted_ids

    def cleanup_stale_tmp_zips(self, max_age_seconds: float = 1800) -> int:
        if not self.tmp_zips_dir.is_dir():
            return 0
        now = time.time()
        cleaned = 0
        for item in list(self.tmp_zips_dir.iterdir()):
            if not item.is_file():
                continue
            try:
                if max_age_seconds <= 0 or (now - item.stat().st_mtime > max_age_seconds):
                    item.unlink(missing_ok=True)
                    cleaned += 1
            except Exception:
                pass
        return cleaned

    def create_batch_zip(
        self, msg_ids: list[int]
    ) -> tuple[Path, str, int, list[str]]:
        """将多条文件/图片消息用 ZIP_STORED 极速打包为临时 ZIP，返回 (zip_path, zip_id, packed_count, missing_names)。"""
        clean_ids = [int(i) for i in dict.fromkeys(msg_ids) if int(i) > 0]
        if not clean_ids:
            raise ValueError("未选择任何文件")

        self.cleanup_stale_tmp_zips(1800)
        placeholders = ",".join("?" for _ in clean_ids)
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(
                f"SELECT id, msg_type, file_name, file_path FROM messages WHERE id IN ({placeholders}) ORDER BY id ASC",
                clean_ids,
            ).fetchall()

        valid_entries: list[tuple[Path, str]] = []
        missing_names: list[str] = []
        used_arcnames: set[str] = set()

        for row in rows:
            if row["msg_type"] not in ("image", "file") or not row["file_path"]:
                continue
            p = Path(str(row["file_path"]))
            base_name = sanitize_filename(str(row["file_name"] or p.name))
            if not p.is_file():
                missing_names.append(base_name)
                continue
            # 防止压缩包内重名冲突
            arcname = base_name
            stem = Path(base_name).stem
            suffix = Path(base_name).suffix
            idx = 1
            while arcname.lower() in used_arcnames:
                arcname = f"{stem} ({idx}){suffix}"
                idx += 1
            used_arcnames.add(arcname.lower())
            valid_entries.append((p, arcname))

        if not valid_entries:
            raise FileNotFoundError("所选项目中没有可下载的有效文件（可能已被移动或删除）")

        total_bytes = sum(p.stat().st_size for p, _ in valid_entries)
        self.save_dir.mkdir(parents=True, exist_ok=True)
        free_bytes = shutil.disk_usage(self.save_dir).free
        # 预留 100 MB 磁盘安全缓冲，避免打包大文件撑爆目标分区
        if free_bytes < total_bytes + 100 * 1024 * 1024:
            raise OSError("保存目录所在磁盘剩余空间不足，无法打包所选文件")

        self.tmp_zips_dir.mkdir(parents=True, exist_ok=True)
        zip_id = f"{uuid.uuid4().hex}.zip"
        zip_path = (self.tmp_zips_dir / zip_id).resolve()
        tmp_path = zip_path.with_suffix(".zip.part")

        try:
            with zipfile.ZipFile(
                tmp_path, mode="w", compression=zipfile.ZIP_STORED, allowZip64=True
            ) as zf:
                for src_path, arcname in valid_entries:
                    zf.write(src_path, arcname=arcname)
            os.replace(tmp_path, zip_path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

        return zip_path, zip_id, len(valid_entries), missing_names

    def get_tmp_zip_path(self, zip_id: str) -> Path | None:
        if not re.fullmatch(r"[0-9a-f]{32}\.zip", zip_id or ""):
            return None
        candidate = (self.tmp_zips_dir / zip_id).resolve()
        if self.tmp_zips_dir in candidate.parents and candidate.is_file():
            return candidate
        return None

    def clear_messages(self, delete_saved_files: bool = False) -> int:
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(
                "SELECT file_path, storage_mode, thumb_name FROM messages"
            ).fetchall()
            count = len(rows)
            self._conn.execute("DELETE FROM messages")
            self._conn.commit()

        for row in rows:
            self._safe_delete_thumb(str(row["thumb_name"] or ""))
            if delete_saved_files:
                self._safe_delete_saved_file(
                    str(row["file_path"] or ""), str(row["storage_mode"] or "none")
                )
        return count

    def get_thumb_path(self, thumb_name: str) -> Path | None:
        if not thumb_name:
            return None
        candidate = (self.thumbs_dir / Path(thumb_name).name).resolve()
        if self.thumbs_dir in candidate.parents and candidate.is_file():
            return candidate
        return None

    def close(self) -> None:
        self.cleanup_stale_tmp_zips(0)
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except Exception:
                pass
            try:
                self._conn.close()
                logging.info("SQLite 连接已关闭")
            except Exception as exc:
                logging.warning("关闭 SQLite 异常: %s", exc)
