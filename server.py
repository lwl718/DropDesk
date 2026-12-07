"""DropDesk 内嵌异步局域网 HTTP + WebSocket 服务端。

核心职责：
- UDP 探测默认路由出口拿本机真实局域网 IP（自动避开常见虚拟/TUN 网段）；
- 固定起始端口 28888，冲突自动递增；
- 扫码配对：5 分钟有效配对码 -> /auth?token=... 校验 -> 种 HttpOnly+SameSite=Lax Cookie -> 302 抹参回首页；
- 避免重复扫码：手机签名密钥持久化于 SQLite，重启不失效，点击「重置口令」轮换密钥使旧 Cookie 集体失效；
- 安卓下载兼容：原生 FileResponse (Range) + Content-Disposition，额外支持单文件 10 分钟短签名防系统 DownloadManager 丢 Cookie 报 403；
- 流式 multipart .part 落盘，中断自动清半截文件；电脑零拷贝路径引用；
- WebSocket 15 秒双向应用层心跳 + HTTP /api/messages?after_id= 增量补齐兜底；
- 干净退出：先断开全部 WS 并 cancel 活跃上传，再短超时停止 Runner 释放端口。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import html
import io
import ipaddress
import json
import logging
import socket
import secrets
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from aiohttp import WSMsgType, web
import segno

from storage import (
    DISK_SAFETY_MARGIN,
    MAX_UPLOAD_FILE_SIZE,
    DiskSpaceError,
    Storage,
    guess_mime_type,
    is_enospc_error,
)

COOKIE_NAME = "dropdesk_session"
COOKIE_MAX_AGE = 30 * 24 * 3600  # 30 天，避免重启软件重复扫码
PAIR_TOKEN_TTL = 300  # 配对码 5 分钟有效（一次性两步消费）
DOWNLOAD_SIG_TTL = 600  # 单文件短下载签名 10 分钟有效
CHUNK_SIZE = 256 * 1024  # 256 KB 流式写盘块大小
RESUME_CHUNK_SIZE = 8 * 1024 * 1024  # 8 MB 分片断点续传单片大小
LARGE_UPLOAD_THRESHOLD = 50 * 1024 * 1024  # > 50 MB 独占 2 个并发槽位
UPLOAD_SLOT_CAPACITY = 2
UPLOAD_SLOT_WAIT_TIMEOUT = 2.0  # 等待并发槽位超时 2 秒直接返回 429
UPLOAD_SAMPLE_MAX_BYTES = 128 * 1024  # 头 64KB + 尾 64KB 采样上限
UPLOAD_SAMPLE_MAX_B64_LEN = 200_000
SAFE_INLINE_IMAGE_MIMES = {
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
    "image/bmp",
}
CLIENT_HEADER_NAME = "X-DropDesk-Client"

UNAUTHORIZED_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover" />
<title>DropDesk - 需要扫码配对</title>
<style>
  body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
         background:#f4f5f7; color:#0f172a; font-family:"Segoe UI Variable","Segoe UI",-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif; padding:24px; box-sizing:border-box; }
  .card { max-width:360px; width:100%; background:#fff; border:1px solid rgba(15,23,42,.08); border-radius:16px; padding:28px 24px; text-align:center; box-shadow:0 12px 32px -8px rgba(15,23,42,.12); }
  .icon { width:48px; height:48px; margin:0 auto 14px; border-radius:14px; background:rgba(220,38,38,.1); color:#dc2626; display:flex; align-items:center; justify-content:center; }
  h1 { font-size:17px; margin:0 0 8px; font-weight:650; }
  p { font-size:14px; line-height:1.6; color:#475569; margin:0; }
  @media (prefers-color-scheme: dark) {
    body { background:#0d0f12; color:#f1f5f9; }
    .card { background:#1c2028; border-color:rgba(255,255,255,.09); box-shadow:0 24px 48px -12px rgba(0,0,0,.6); }
    .icon { background:rgba(229,72,77,.16); color:#f87171; }
    p { color:#94a3b8; }
  }
</style>
</head>
<body>
  <div class="card">
    <div class="icon">
      <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
        <circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/>
      </svg>
    </div>
    <h1>__TITLE__</h1>
    <p>__DESC__</p>
  </div>
</body>
</html>
"""


PAIR_CONFIRM_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover" />
<title>DropDesk - 正在连接</title>
<style>
  body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
         background:#f4f5f7; color:#0f172a; font-family:"Segoe UI Variable","Segoe UI",-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif; padding:24px; box-sizing:border-box; }
  .card { max-width:360px; width:100%; background:#fff; border:1px solid rgba(15,23,42,.08); border-radius:16px; padding:28px 24px; text-align:center; box-shadow:0 12px 32px -8px rgba(15,23,42,.12); }
  .icon { width:48px; height:48px; margin:0 auto 14px; border-radius:14px; background:rgba(16,185,129,.12); color:#059669; display:flex; align-items:center; justify-content:center; }
  h1 { font-size:17px; margin:0 0 8px; font-weight:650; }
  p { font-size:14px; line-height:1.6; color:#475569; margin:0 0 18px; }
  button { width:100%; height:42px; border:none; border-radius:10px; background:#059669; color:#fff; font-size:15px; font-weight:600; cursor:pointer; }
  button:disabled { opacity:.65; cursor:default; }
  @media (prefers-color-scheme: dark) {
    body { background:#0d0f12; color:#f1f5f9; }
    .card { background:#1c2028; border-color:rgba(255,255,255,.09); box-shadow:0 24px 48px -12px rgba(0,0,0,.6); }
    .icon { background:rgba(16,185,129,.18); color:#34d399; }
    p { color:#94a3b8; }
    button { background:#10b981; color:#052e16; }
  }
</style>
</head>
<body>
  <div class="card">
    <div class="icon">
      <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
        <path d="M5 12.55a11 11 0 0 1 14.08 0"/><path d="M8.53 16.11a6 6 0 0 1 6.95 0"/><line x1="12" y1="20" x2="12.01" y2="20"/>
      </svg>
    </div>
    <h1>正在连接 DropDesk</h1>
    <p>验证一次性配对凭证中，如未自动跳转请点击下方按钮确认连接。</p>
    <form id="pair-form" method="post" action="/auth">
      <input type="hidden" name="token" value="__TOKEN__" />
      <button id="pair-btn" type="submit">确认连接</button>
    </form>
  </div>
  <script>
    (function () {
      var form = document.getElementById("pair-form");
      var btn = document.getElementById("pair-btn");
      var submitted = false;
      function submitOnce() {
        if (submitted || !form) return;
        submitted = true;
        if (btn) { btn.disabled = true; btn.textContent = "正在进入..."; }
        form.submit();
      }
      if (form) {
        form.addEventListener("submit", function (e) {
          if (submitted) { e.preventDefault(); return; }
          submitted = true;
          if (btn) { btn.disabled = true; btn.textContent = "正在进入..."; }
        });
      }
      setTimeout(submitOnce, 50);
    })();
  </script>
</body>
</html>
"""


class _UploadSlotLimiter:
    """全局上传权重并发限流器（总槽位 2：普通文件 1 槽、>50MB 占 2 槽，超时不阻塞）。"""

    def __init__(self, capacity: int = UPLOAD_SLOT_CAPACITY):
        self.capacity = max(1, int(capacity))
        self._used = 0
        self._cond = asyncio.Condition()

    async def acquire(
        self, weight: int, timeout: float = UPLOAD_SLOT_WAIT_TIMEOUT
    ) -> bool:
        need = max(1, min(int(weight), self.capacity))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(timeout))
        async with self._cond:
            while self._used + need > self.capacity:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return False
                try:
                    await asyncio.wait_for(self._cond.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    return False
            self._used += need
            return True

    async def release(self, weight: int) -> None:
        need = max(1, min(int(weight), self.capacity))
        async with self._cond:
            self._used = max(0, self._used - need)
            self._cond.notify_all()


def _is_virtual_or_tun_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(ip_str)
    except ValueError:
        return True
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return True
    if ip in ipaddress.IPv4Network("198.18.0.0/15"):
        return True
    if ip in ipaddress.IPv4Network("100.64.0.0/10"):
        return True
    return False


def detect_lan_ip() -> str:
    """用 UDP 探测默认路由出口自动确定局域网 IP，并避开常见虚拟/TUN 网段。"""
    udp_candidates: list[str] = []
    for target in (("223.5.5.5", 80), ("114.114.114.114", 80), ("8.8.8.8", 80)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect(target)
                ip = sock.getsockname()[0]
                if not _is_virtual_or_tun_ip(ip) and ipaddress.IPv4Address(ip).is_private:
                    return ip
                if ip not in udp_candidates:
                    udp_candidates.append(ip)
        except OSError:
            pass

    # 若默认路由落入代理 TUN 网段，从本机地址列表挑出真实私网 IP
    host_ips: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if (
                ip not in host_ips
                and not _is_virtual_or_tun_ip(ip)
                and ipaddress.IPv4Address(ip).is_private
            ):
                host_ips.append(ip)
    except OSError:
        pass

    if host_ips:
        host_ips.sort(
            key=lambda x: (
                0 if x.startswith("192.168.") else (1 if x.startswith("10.") else 2),
                x,
            )
        )
        return host_ips[0]

    return udp_candidates[0] if udp_candidates else "127.0.0.1"


def _make_content_disposition(filename: str, inline: bool = False) -> str:
    disposition = "inline" if inline else "attachment"
    ascii_fallback = "".join(
        ch if 32 <= ord(ch) < 127 and ch not in {'"', "\\", ";"} else "_"
        for ch in filename
    ) or "download"
    utf8_encoded = urllib.parse.quote(filename, safe="")
    return f'{disposition}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{utf8_encoded}'


class DropDeskServer:
    """单进程内嵌 aiohttp 局域网传输服务端。"""

    def __init__(
        self,
        storage: Storage,
        web_dir: Path,
        base_port: int = 28888,
        on_activate_window: Callable[[], None] | None = None,
        bind_host: str = "0.0.0.0",
    ):
        self.storage = storage
        self.web_dir = web_dir.resolve()
        self.base_port = int(base_port)
        self.bind_host = bind_host
        self.port: int = self.base_port
        self.on_activate_window = on_activate_window

        self._secret_lock = threading.Lock()
        self._mobile_secret: str = self.storage.get_or_create_auth_secret()
        self._desktop_secret: str = secrets.token_hex(32)
        self.desktop_boot_key: str = secrets.token_urlsafe(24)
        self.activate_token: str = secrets.token_urlsafe(24)
        self._pair_tokens: dict[str, float] = {}  # token -> expire_monotonic

        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(
            target=self._run_loop, name="dropdesk-http", daemon=True
        )
        self.runner: web.AppRunner | None = None
        self.site: web.TCPSite | None = None

        self.active_ws: dict[web.WebSocketResponse, str] = {}  # ws -> role
        self.active_uploads: set[asyncio.Task[Any]] = set()
        self._upload_limiter = _UploadSlotLimiter(UPLOAD_SLOT_CAPACITY)
        self._ready_event = threading.Event()
        self._start_error: Exception | None = None
        self._stopped = False

    # ---------------- 会话与签名工具 ----------------

    def _get_secret(self, role: str) -> str:
        with self._secret_lock:
            return self._desktop_secret if role == "desktop" else self._mobile_secret

    def _sign_session(self, role: str, issued_at: int | None = None) -> str:
        ts = int(issued_at or time.time())
        payload = f"v1.{role}.{ts}"
        sig = hmac.new(
            self._get_secret(role).encode("utf-8"),
            payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"{payload}.{sig}"

    def _verify_session(self, cookie_val: str | None) -> str | None:
        if not cookie_val:
            return None
        parts = cookie_val.split(".")
        if len(parts) != 4:
            return None
        ver, role, ts_str, sig = parts
        if ver != "v1" or role not in ("desktop", "mobile"):
            return None
        try:
            ts = int(ts_str)
        except ValueError:
            return None
        if role == "mobile" and time.time() - ts > COOKIE_MAX_AGE + 60:
            return None
        expected = self._sign_session(role, ts).rsplit(".", 1)[-1]
        if hmac.compare_digest(sig, expected):
            return role
        return None

    def _sign_download(self, msg_id: int, exp: int | None = None) -> tuple[str, int]:
        expire_ts = int(exp or (time.time() + DOWNLOAD_SIG_TTL))
        payload = f"dl:{msg_id}:{expire_ts}"
        with self._secret_lock:
            secret = self._mobile_secret
        sig = hmac.new(
            secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
        ).hexdigest()[:32]
        return sig, expire_ts

    def _verify_download_sig(self, msg_id: int, sig: str | None, exp_str: str | None) -> bool:
        if not sig or not exp_str:
            return False
        try:
            exp = int(exp_str)
        except ValueError:
            return False
        if time.time() > exp:
            return False
        expected, _ = self._sign_download(msg_id, exp)
        return hmac.compare_digest(sig, expected)

    def _sign_zip(self, zip_id: str, exp: int | None = None) -> tuple[str, int]:
        expire_ts = int(exp or (time.time() + DOWNLOAD_SIG_TTL))
        payload = f"zip:{zip_id}:{expire_ts}"
        with self._secret_lock:
            secret = self._mobile_secret
        sig = hmac.new(
            secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
        ).hexdigest()[:32]
        return sig, expire_ts

    def _verify_zip_sig(self, zip_id: str, sig: str | None, exp_str: str | None) -> bool:
        if not sig or not exp_str:
            return False
        try:
            exp = int(exp_str)
        except ValueError:
            return False
        if time.time() > exp:
            return False
        expected, _ = self._sign_zip(zip_id, exp)
        return hmac.compare_digest(sig, expected)

    def _cleanup_expired_pair_tokens(self) -> None:
        now = time.monotonic()
        with self._secret_lock:
            expired = [tok for tok, exp in self._pair_tokens.items() if exp <= now]
            for tok in expired:
                self._pair_tokens.pop(tok, None)

    def create_pair_payload(self) -> dict[str, Any]:
        """按需生成 5 分钟有效配对二维码（纯离线本地 SVG Data URI）。"""
        self._cleanup_expired_pair_tokens()
        token = secrets.token_urlsafe(18)
        expire_at = time.monotonic() + PAIR_TOKEN_TTL
        with self._secret_lock:
            self._pair_tokens[token] = expire_at

        lan_ip = detect_lan_ip()
        url = f"http://{lan_ip}:{self.port}/auth?token={token}"
        qr = segno.make(url, error="m")
        buf = io.BytesIO()
        qr.save(buf, kind="svg", scale=6, border=2, dark="#191919", light="#ffffff")
        svg_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return {
            "url": url,
            "lan_ip": lan_ip,
            "port": self.port,
            "expires_in": PAIR_TOKEN_TTL,
            "qr_data_uri": f"data:image/svg+xml;base64,{svg_b64}",
        }

    def serialize_message(self, row: dict[str, Any]) -> dict[str, Any]:
        msg_id = int(row["id"])
        item: dict[str, Any] = {
            "id": msg_id,
            "msg_type": row["msg_type"],
            "sender": row["sender"],
            "content": row["content"],
            "file_name": row["file_name"],
            "file_size": int(row["file_size"] or 0),
            "mime_type": row["mime_type"],
            "storage_mode": row["storage_mode"],
            "width": int(row["width"] or 0),
            "height": int(row["height"] or 0),
            "created_at": int(row["created_at"]),
        }
        if row["msg_type"] in ("image", "file"):
            dl_sig, exp = self._sign_download(msg_id)
            item["download_url"] = f"/api/files/{msg_id}/download?dl_sig={dl_sig}&exp={exp}"
            item["download_exp"] = exp
            item["file_exists"] = bool(row["file_path"] and Path(row["file_path"]).is_file())
            if row["thumb_name"]:
                item["thumb_url"] = f"/api/files/{msg_id}/thumb"
                item["raw_url"] = f"/api/files/{msg_id}/raw?dl_sig={dl_sig}&exp={exp}"
        return item

    # ---------------- 生命周期管理 ----------------

    def start(self) -> None:
        self.thread.start()
        self._ready_event.wait(timeout=8.0)
        if self._start_error:
            raise self._start_error

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._start_app())
        except Exception as exc:
            self._start_error = exc
            self._ready_event.set()
            return
        self._ready_event.set()
        self.loop.run_forever()
        try:
            pending = asyncio.all_tasks(self.loop)
            for task in pending:
                task.cancel()
            if pending:
                self.loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
        finally:
            self.loop.close()

    def build_app(self) -> web.Application:
        app = web.Application(
            client_max_size=0,  # 不限制流式上传文件大小
            middlewares=[self._auth_middleware],
        )
        app.router.add_get("/desktop-entry", self._handle_desktop_entry)
        app.router.add_get("/auth", self._handle_auth_get)
        app.router.add_post("/auth", self._handle_auth_post)
        app.router.add_post("/internal/activate", self._handle_internal_activate)

        app.router.add_get("/", self._handle_index)
        app.router.add_get("/style.css", self._handle_static_file)
        app.router.add_get("/app.js", self._handle_static_file)
        app.router.add_get("/favicon.ico", self._handle_favicon)
        app.router.add_static("/vendor", self.web_dir / "vendor", show_index=False)

        app.router.add_get("/api/me", self._handle_me)
        app.router.add_post("/api/pair-code", self._handle_pair_code)
        app.router.add_post("/api/auth/reset", self._handle_auth_reset)
        app.router.add_get("/api/messages", self._handle_list_messages)
        app.router.add_post("/api/messages/text", self._handle_send_text)
        app.router.add_post("/api/upload", self._handle_upload)
        app.router.add_post("/api/upload/init", self._handle_upload_init)
        app.router.add_put("/api/upload/chunk", self._handle_upload_chunk)
        app.router.add_post("/api/upload/complete", self._handle_upload_complete)
        app.router.add_delete("/api/upload/{upload_id}", self._handle_upload_abort)
        app.router.add_delete("/api/messages/{id}", self._handle_delete_message)
        app.router.add_post("/api/messages/batch-delete", self._handle_batch_delete_messages)
        app.router.add_post("/api/messages/clear", self._handle_clear_messages)
        app.router.add_post("/api/files/batch-zip", self._handle_batch_zip)
        app.router.add_get("/api/zips/{zip_id}", self._handle_zip_download)
        app.router.add_get("/api/files/{id}/thumb", self._handle_file_thumb)
        app.router.add_get("/api/files/{id}/download", self._handle_file_download)
        app.router.add_get("/api/files/{id}/raw", self._handle_file_raw)
        app.router.add_post("/api/files/{id}/sign", self._handle_file_sign)
        app.router.add_get("/ws", self._handle_ws)
        return app

    async def _start_app(self) -> None:
        app = self.build_app()
        self.runner = web.AppRunner(app, shutdown_timeout=1.2)
        await self.runner.setup()

        last_err: OSError | None = None
        for candidate_port in range(self.base_port, self.base_port + 50):
            site = web.TCPSite(self.runner, self.bind_host, candidate_port)
            try:
                await site.start()
                self.site = site
                self.port = candidate_port
                logging.info(
                    "DropDesk 服务端已启动: http://%s:%d (LAN: %s)",
                    self.bind_host,
                    self.port,
                    detect_lan_ip(),
                )
                return
            except OSError as exc:
                last_err = exc
                logging.info("端口 %d 已被占用，尝试下一个端口...", candidate_port)

        raise OSError(f"无法找到可用监听端口 ({self.base_port}+50): {last_err}")

    def stop_sync(self, timeout: float = 1.6) -> None:
        """同步停止服务：在总超时预算内先关 WS 与上传任务，再停止 aiohttp Runner。"""
        if self._stopped:
            return
        self._stopped = True
        if not self.loop.is_running():
            return
        deadline = time.monotonic() + timeout
        fut = asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop)
        try:
            fut.result(timeout=max(0.3, deadline - time.monotonic()))
        except Exception as exc:
            logging.warning("停止 HTTP 服务超时或异常: %s", exc)
        try:
            self.loop.call_soon_threadsafe(self.loop.stop)
        except Exception:
            pass
        remaining = max(0.1, deadline - time.monotonic())
        self.thread.join(timeout=remaining)
        logging.info("aiohttp 服务线程已结束 (alive=%s)", self.thread.is_alive())

    async def _shutdown(self) -> None:
        # 1. 取消进行中的上传任务（触发其 finally 清理 .part 文件）
        uploads = list(self.active_uploads)
        if uploads:
            logging.info("取消进行中的上传任务数=%d", len(uploads))
            for task in uploads:
                task.cancel()
            await asyncio.gather(*uploads, return_exceptions=True)
            self.active_uploads.clear()

        # 2. 主动关闭全部 WebSocket 连接
        ws_list = list(self.active_ws.keys())
        if ws_list:
            logging.info("关闭活跃 WebSocket 连接数=%d", len(ws_list))
            await asyncio.gather(
                *(ws.close(code=1001, message=b"server shutdown") for ws in ws_list),
                return_exceptions=True,
            )
            self.active_ws.clear()

        # 3. 停监听站点与清理 Runner
        if self.site is not None:
            try:
                await self.site.stop()
            except Exception as exc:
                logging.warning("site.stop 异常: %s", exc)
        if self.runner is not None:
            try:
                await self.runner.cleanup()
            except Exception as exc:
                logging.warning("runner.cleanup 异常: %s", exc)
        logging.info("aiohttp Runner 清理完成")

    # ---------------- 跨线程桌面桥接 ----------------

    def register_desktop_files_sync(self, paths: list[str]) -> dict[str, Any]:
        """由桌面主进程调用：零拷贝登记本地文件并实时广播给所有在线设备。"""
        added: list[dict[str, Any]] = []
        skipped: list[str] = []

        for raw in paths:
            if not raw:
                continue
            p = Path(raw)
            if not p.exists():
                skipped.append(f"{p.name or raw}（不存在）")
                continue
            if p.is_dir():
                skipped.append(f"{p.name}（暂不支持直接发文件夹）")
                continue
            if not p.is_file():
                skipped.append(f"{p.name}（不是普通文件）")
                continue
            try:
                row = self.storage.add_file_message(
                    sender="desktop",
                    file_path=p,
                    display_name=p.name,
                    storage_mode="ref",
                )
                msg = self.serialize_message(row)
                added.append(msg)
                if self.loop.is_running():
                    asyncio.run_coroutine_threadsafe(
                        self.broadcast({"type": "message", "data": msg}), self.loop
                    )
            except Exception as exc:
                logging.exception("零拷贝登记电脑文件失败: %s", p)
                skipped.append(f"{p.name}（读取失败: {exc}）")

        return {"added": added, "skipped": skipped}

    async def _broadcast_many(self, messages: list[dict[str, Any]]) -> None:
        for msg in messages:
            await self.broadcast({"type": "message", "data": msg})

    def _online_mobile_count(self) -> int:
        return sum(1 for role in self.active_ws.values() if role == "mobile")

    async def broadcast(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False)
        dead: list[web.WebSocketResponse] = []
        for ws in list(self.active_ws.keys()):
            try:
                await ws.send_str(raw)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.active_ws.pop(ws, None)

    async def _broadcast_status(self) -> None:
        await self.broadcast(
            {
                "type": "status",
                "online_mobile_count": self._online_mobile_count(),
                "lan_ip": detect_lan_ip(),
                "port": self.port,
            }
        )

    @staticmethod
    def _is_same_origin(request: web.Request) -> bool:
        """校验 Origin 头（若存在）的主机与端口必须与当前服务完全一致，防跨端口 CSRF / CSWSH。"""
        origin = request.headers.get("Origin")
        if not origin:
            return True
        try:
            parsed = urllib.parse.urlsplit(origin)
        except Exception:
            return False
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False
        return parsed.netloc.lower() == (request.host or "").lower()

    # ---------------- 鉴权中间件 ----------------

    @web.middleware
    async def _auth_middleware(
        self, request: web.Request, handler: Callable[[web.Request], Any]
    ) -> web.StreamResponse:
        path = request.path

        # 特殊免 Cookie 入口（内部有独立强校验）
        if path in ("/auth", "/desktop-entry", "/internal/activate", "/favicon.ico"):
            return await handler(request)

        # 防跨源/跨端口 CSRF 与 CSWSH：对 /ws 和全部写方法校验 Origin + 自定义客户端头
        is_mutating = request.method in ("POST", "PUT", "DELETE", "PATCH")
        if is_mutating or path == "/ws":
            if not self._is_same_origin(request):
                return web.json_response({"error": "跨源请求已被安全拦截"}, status=403)
        if is_mutating and path.startswith("/api/"):
            if request.headers.get(CLIENT_HEADER_NAME) != "1":
                return web.json_response({"error": "缺少客户端安全校验头"}, status=403)

        role = self._verify_session(request.cookies.get(COOKIE_NAME))
        if role:
            request["role"] = role
            return await handler(request)

        # 文件下载/原图查看/批量压缩包允许凭有效短签名通过（兼容安卓系统 DownloadManager 不带 Cookie）
        if (
            path.startswith("/api/files/")
            and (path.endswith("/download") or path.endswith("/raw"))
        ) or path.startswith("/api/zips/"):
            request["role"] = None
            return await handler(request)

        if path.startswith("/api/") or path == "/ws":
            return web.json_response(
                {"error": "未配对或口令已重置，请重新扫码连接"}, status=403
            )

        html = UNAUTHORIZED_HTML.replace("__TITLE__", "未配对或口令已重置").replace(
            "__DESC__", "请点击电脑端 DropDesk 顶栏二维码图标，用手机重新扫码进入。"
        )
        return web.Response(text=html, status=403, content_type="text/html")

    # ---------------- 路由实现 ----------------

    async def _handle_desktop_entry(self, request: web.Request) -> web.StreamResponse:
        if request.remote not in ("127.0.0.1", "::1"):
            return web.Response(text="Forbidden", status=403)
        key = request.query.get("key", "")
        if not key or not hmac.compare_digest(key, self.desktop_boot_key):
            return web.Response(text="Forbidden", status=403)
        resp = web.HTTPFound("/")
        resp.set_cookie(
            COOKIE_NAME,
            self._sign_session("desktop"),
            httponly=True,
            samesite="Lax",
            path="/",
        )
        return resp

    async def _handle_auth_get(self, request: web.Request) -> web.StreamResponse:
        """两步配对第一步（GET）：仅校验有效性并展示确认页，不消耗 token（防扫码器预抓取提前失效）。"""
        self._cleanup_expired_pair_tokens()
        token = request.query.get("token", "")
        valid = False
        if token:
            with self._secret_lock:
                exp = self._pair_tokens.get(token)
                if exp is not None and exp > time.monotonic():
                    valid = True

        if not valid:
            html_body = UNAUTHORIZED_HTML.replace("__TITLE__", "配对二维码已过期或已使用").replace(
                "__DESC__",
                "配对码仅单次有效且 5 分钟后自动过期。请在电脑端重新点击二维码按钮生成新码再扫。",
            )
            return web.Response(
                text=html_body,
                status=403,
                content_type="text/html",
                headers={"Cache-Control": "no-store"},
            )

        confirm_html = PAIR_CONFIRM_HTML.replace("__TOKEN__", html.escape(token, quote=True))
        return web.Response(
            text=confirm_html,
            status=200,
            content_type="text/html",
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_auth_post(self, request: web.Request) -> web.StreamResponse:
        """两步配对第二步（POST）：同源校验并原子消费一次性 token，种 Cookie 后 302 回首页。"""
        if not self._is_same_origin(request):
            return web.Response(text="Forbidden", status=403)

        self._cleanup_expired_pair_tokens()
        try:
            form = await request.post()
        except Exception:
            form = {}
        token = str(form.get("token") or "")

        consumed = False
        if token:
            with self._secret_lock:
                exp = self._pair_tokens.pop(token, None)
                if exp is not None and exp > time.monotonic():
                    consumed = True

        if not consumed:
            html_body = UNAUTHORIZED_HTML.replace("__TITLE__", "配对二维码已过期或已使用").replace(
                "__DESC__",
                "该一次性配对码已被使用或超过 5 分钟有效期。请在电脑端重新点击二维码按钮再扫一次。",
            )
            return web.Response(
                text=html_body,
                status=403,
                content_type="text/html",
                headers={"Cache-Control": "no-store"},
            )

        resp = web.HTTPFound("/")
        resp.headers["Cache-Control"] = "no-store"
        resp.set_cookie(
            COOKIE_NAME,
            self._sign_session("mobile"),
            max_age=COOKIE_MAX_AGE,
            httponly=True,
            samesite="Lax",
            path="/",
        )
        return resp

    async def _handle_internal_activate(self, request: web.Request) -> web.Response:
        if request.remote not in ("127.0.0.1", "::1"):
            return web.Response(text="Forbidden", status=403)
        token = request.headers.get("X-Activate-Token", "")
        if not token or not hmac.compare_digest(token, self.activate_token):
            return web.Response(text="Forbidden", status=403)
        if self.on_activate_window:
            threading.Thread(
                target=self.on_activate_window, name="activate-window", daemon=True
            ).start()
        return web.json_response({"ok": True})

    async def _handle_index(self, request: web.Request) -> web.StreamResponse:
        html = (self.web_dir / "index.html").read_text(encoding="utf-8")
        sprite_path = self.web_dir / "vendor" / "lucide-sprite.svg"
        if sprite_path.is_file():
            sprite_svg = sprite_path.read_text(encoding="utf-8")
            html = html.replace("<!-- LUCIDE_SPRITE -->", sprite_svg, 1)
        return web.Response(
            text=html,
            content_type="text/html",
            headers={"Cache-Control": "no-cache"},
        )

    async def _handle_static_file(self, request: web.Request) -> web.StreamResponse:
        rel = request.path.lstrip("/")
        file_path = (self.web_dir / rel).resolve()
        if self.web_dir not in file_path.parents or not file_path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(file_path, headers={"Cache-Control": "no-cache"})

    async def _handle_favicon(self, request: web.Request) -> web.StreamResponse:
        icon_path = self.web_dir.parent / "assets" / "icon.ico"
        if icon_path.is_file():
            return web.FileResponse(icon_path)
        return web.Response(status=204)

    async def _handle_me(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "role": request["role"],
                "lan_ip": detect_lan_ip(),
                "port": self.port,
                "save_dir": str(self.storage.save_dir),
                "online_mobile_count": self._online_mobile_count(),
                "desktop_theme": self.storage.get_setting("desktop_theme", ""),
            }
        )

    async def _handle_pair_code(self, request: web.Request) -> web.Response:
        if request["role"] != "desktop":
            return web.json_response({"error": "仅电脑端可生成配对二维码"}, status=403)
        return web.json_response(self.create_pair_payload())

    async def _handle_auth_reset(self, request: web.Request) -> web.Response:
        if request["role"] != "desktop":
            return web.json_response({"error": "仅电脑端可重置口令"}, status=403)
        new_secret = self.storage.rotate_auth_secret()
        with self._secret_lock:
            self._mobile_secret = new_secret
            self._pair_tokens.clear()

        # 踢掉所有已连接的手机 WS
        mobile_ws = [ws for ws, r in list(self.active_ws.items()) if r == "mobile"]
        for ws in mobile_ws:
            self.active_ws.pop(ws, None)
            try:
                await ws.close(code=4001, message=b"auth reset")
            except Exception:
                pass

        await self._broadcast_status()
        # 返回一个新的有效二维码方便立即重配
        return web.json_response({"ok": True, "pair": self.create_pair_payload()})

    async def _handle_list_messages(self, request: web.Request) -> web.Response:
        limit_raw = request.query.get("limit", "")
        limit = int(limit_raw) if limit_raw.isdigit() else 50
        before_raw = request.query.get("before_id")
        after_raw = request.query.get("after_id")
        before_id = int(before_raw) if before_raw and before_raw.isdigit() else None
        after_id = int(after_raw) if after_raw and after_raw.isdigit() else None

        def _query_and_serialize() -> tuple[list[dict[str, Any]], bool]:
            rows, has_more = self.storage.list_messages(
                limit=limit, before_id=before_id, after_id=after_id
            )
            return [self.serialize_message(r) for r in rows], has_more

        messages, has_more = await asyncio.to_thread(_query_and_serialize)
        return web.json_response({"messages": messages, "has_more": has_more})

    async def _handle_send_text(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "无效的 JSON 请求"}, status=400)
        content = str(body.get("content", "")).strip()
        if not content:
            return web.json_response({"error": "内容不能为空"}, status=400)
        if len(content) > 100_000:
            return web.json_response({"error": "单条文字长度超出上限"}, status=400)

        row = self.storage.add_text_message(sender=request["role"], content=content)
        msg = self.serialize_message(row)
        await self.broadcast({"type": "message", "data": msg})
        return web.json_response({"message": msg})

    async def _handle_upload(self, request: web.Request) -> web.Response:
        content_len = request.content_length
        if content_len is not None and content_len > MAX_UPLOAD_FILE_SIZE:
            return web.json_response(
                {"error": "文件体积超出单文件 20 GB 上限"}, status=413
            )

        slot_weight = (
            2 if (content_len is not None and content_len > LARGE_UPLOAD_THRESHOLD) else 1
        )
        current_task = asyncio.current_task()
        if current_task is not None:
            self.active_uploads.add(current_task)

        slot_acquired = False
        part_path: Path | None = None
        try:
            slot_acquired = await self._upload_limiter.acquire(
                slot_weight, UPLOAD_SLOT_WAIT_TIMEOUT
            )
            if not slot_acquired:
                return web.json_response(
                    {"error": "当前上传任务较忙，请稍后自动重试"},
                    status=429,
                    headers={"Retry-After": "3"},
                )
            # 磁盘空间预检（含 1GB 安全水位）
            est_bytes = int(content_len) if (content_len is not None and content_len > 0) else 0
            has_space, free_bytes = await asyncio.to_thread(
                self.storage.check_disk_space, est_bytes
            )
            if not has_space:
                logging.error(
                    "multipart 上传空间预检失败: est=%d + margin=%d, free=%d",
                    est_bytes,
                    DISK_SAFETY_MARGIN,
                    free_bytes,
                )
                return web.json_response(
                    {"error": "电脑保存目录所在磁盘剩余空间不足（需预留至少 1 GB 安全空间）"},
                    status=507,
                )

            reader = await request.multipart()
            if reader is None:
                return web.json_response({"error": "缺少上传文件"}, status=400)

            file_field = None
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name == "file" or part.filename:
                    file_field = part
                    break

            if file_field is None:
                return web.json_response({"error": "未找到文件字段"}, status=400)

            raw_filename = file_field.filename or f"upload_{int(time.time())}"
            part_path = self.storage.create_part_path()

            # 流式边收边写盘，严格累计总字节防超 20GB 与 ENOSPC
            written = 0
            with open(part_path, "wb") as fp:
                while True:
                    chunk = await file_field.read_chunk(CHUNK_SIZE)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > MAX_UPLOAD_FILE_SIZE:
                        logging.warning(
                            "multipart 上传超出单文件大小上限 (%s, >%d 字节)",
                            raw_filename,
                            MAX_UPLOAD_FILE_SIZE,
                        )
                        return web.json_response(
                            {"error": "文件体积超出单文件 20 GB 上限"}, status=413
                        )
                    await asyncio.to_thread(fp.write, chunk)

            final_path, final_name = await asyncio.to_thread(
                self.storage.finalize_part_file, part_path, raw_filename
            )
            part_path = None  # 已原子改名成功，不再当临时文件清理

            row = await asyncio.to_thread(
                self.storage.add_file_message,
                request["role"],
                final_path,
                final_name,
                "saved",
            )
            msg = self.serialize_message(row)
            await self.broadcast({"type": "message", "data": msg})
            return web.json_response({"message": msg})

        except asyncio.CancelledError:
            logging.info("上传任务已取消，清理临时 .part 文件")
            raise
        except OSError as exc:
            if is_enospc_error(exc):
                logging.error("multipart 上传写盘遇磁盘已满 (ENOSPC): %s", exc)
                return web.json_response(
                    {"error": "电脑磁盘空间已满，上传已中止并清理临时文件"}, status=507
                )
            logging.warning("上传中断或失败: %s", exc)
            return web.json_response({"error": f"上传中断或失败: {exc}"}, status=500)
        except Exception as exc:
            logging.warning("上传中断或失败: %s", exc)
            return web.json_response({"error": f"上传中断或失败: {exc}"}, status=500)
        finally:
            if current_task is not None:
                self.active_uploads.discard(current_task)
            if part_path is not None and part_path.exists():
                try:
                    part_path.unlink(missing_ok=True)
                except Exception:
                    pass
            if slot_acquired:
                await self._upload_limiter.release(slot_weight)

    # ---------------- 分片断点续传接口 ----------------

    async def _handle_upload_init(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "无效的 JSON 请求"}, status=400)
        file_name = str(body.get("file_name") or "").strip()
        try:
            file_size = int(body.get("file_size", -1))
            last_modified = int(body.get("last_modified", 0))
        except (TypeError, ValueError):
            return web.json_response({"error": "无效的文件大小或修改时间"}, status=400)
        if not file_name or file_size <= 0:
            return web.json_response({"error": "文件名或文件大小无效"}, status=400)
        if file_size > MAX_UPLOAD_FILE_SIZE:
            return web.json_response(
                {"error": "文件体积超出单文件 20 GB 上限"}, status=413
            )

        # 内容头尾采样（base64 -> Python sha256），规避非安全上下文无 crypto.subtle 问题并防同名误续传
        content_sample_hash = ""
        sample_b64 = body.get("sample_b64")
        if sample_b64 is not None and sample_b64 != "":
            if not isinstance(sample_b64, str) or len(sample_b64) > UPLOAD_SAMPLE_MAX_B64_LEN:
                return web.json_response({"error": "无效的文件采样数据"}, status=400)
            try:
                sample_bytes = base64.b64decode(sample_b64, validate=True)
            except (binascii.Error, ValueError):
                return web.json_response({"error": "无效的文件采样编码"}, status=400)
            if len(sample_bytes) > UPLOAD_SAMPLE_MAX_BYTES:
                return web.json_response({"error": "文件采样大小超出上限"}, status=400)
            content_sample_hash = hashlib.sha256(sample_bytes).hexdigest()

        try:
            info = await asyncio.to_thread(
                self.storage.init_chunked_upload,
                request["role"],
                file_name,
                file_size,
                last_modified,
                content_sample_hash,
            )
        except OSError as exc:
            if is_enospc_error(exc):
                logging.error("分片初始化磁盘空间不足 (%s): %s", file_name, exc)
                return web.json_response({"error": str(exc.strerror or exc)}, status=507)
            logging.warning("分片初始化失败 (%s): %s", file_name, exc)
            return web.json_response({"error": f"初始化上传失败: {exc}"}, status=500)

        return web.json_response(
            {
                "upload_id": info["upload_id"],
                "file_name": info["file_name"],
                "file_size": info["file_size"],
                "offset": info["offset"],
                "resumed": info["resumed"],
                "chunk_size": RESUME_CHUNK_SIZE,
            }
        )

    async def _handle_upload_chunk(self, request: web.Request) -> web.Response:
        upload_id = request.query.get("upload_id", "")
        offset_raw = request.query.get("offset", "")
        if not self.storage.is_valid_upload_id(upload_id) or not offset_raw.isdigit():
            return web.json_response({"error": "无效的分片参数"}, status=400)
        req_offset = int(offset_raw)

        # 严格只读预查会话以确定权重，避免持单文件锁等待全局并发槽位
        pre_session = await asyncio.to_thread(self.storage.get_chunked_session, upload_id)
        if not pre_session:
            return web.json_response({"error": "上传会话不存在或已过期"}, status=404)
        if pre_session.get("sender") != request["role"]:
            return web.json_response({"error": "会话权限不匹配"}, status=403)

        slot_weight = (
            2 if int(pre_session["file_size"]) > LARGE_UPLOAD_THRESHOLD else 1
        )
        current_task = asyncio.current_task()
        if current_task is not None:
            self.active_uploads.add(current_task)

        lock = self.storage.get_chunk_lock(upload_id)
        slot_acquired = False
        acquired = False
        part_path: Path | None = None
        committed = False
        cleaned_on_enospc = False
        try:
            slot_acquired = await self._upload_limiter.acquire(
                slot_weight, UPLOAD_SLOT_WAIT_TIMEOUT
            )
            if not slot_acquired:
                return web.json_response(
                    {"error": "当前上传任务较忙，请稍后自动重试"},
                    status=429,
                    headers={"Retry-After": "3"},
                )
            acquired = await asyncio.to_thread(lock.acquire, True, 10.0)
            if not acquired:
                return web.json_response({"error": "同一文件正在写入，请稍后重试"}, status=409)

            session = await asyncio.to_thread(self.storage.get_chunked_session, upload_id)
            if not session:
                return web.json_response({"error": "上传会话不存在或已过期"}, status=404)
            if session.get("sender") != request["role"]:
                return web.json_response({"error": "会话权限不匹配"}, status=403)

            cur_offset = int(session["offset"])
            file_size = int(session["file_size"])
            part_path = session["part_path"]

            if req_offset != cur_offset:
                return web.json_response(
                    {"error": "分片偏移不一致，请按最新断点续传", "offset": cur_offset},
                    status=409,
                )

            expected_len = request.content_length
            written = 0
            with open(part_path, "r+b") as fp:
                fp.seek(cur_offset)
                async for chunk in request.content.iter_chunked(CHUNK_SIZE):
                    if not chunk:
                        continue
                    if cur_offset + written + len(chunk) > file_size:
                        raise ValueError("上传数据超出声明的文件大小")
                    await asyncio.to_thread(fp.write, chunk)
                    written += len(chunk)

            if written == 0:
                raise ValueError("空分片数据")
            if expected_len is not None and written != expected_len:
                raise ConnectionError(f"分片未收完整 ({written}/{expected_len})")

            new_offset = cur_offset + written
            await asyncio.to_thread(self.storage.save_chunked_offset, upload_id, new_offset)
            committed = True
            return web.json_response({"offset": new_offset, "file_size": file_size})

        except asyncio.CancelledError:
            logging.info("分片写入已取消，回滚当前未完成分片并保留此前断点")
            raise
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except OSError as exc:
            if is_enospc_error(exc):
                logging.error("分片写盘遇磁盘已满 (ENOSPC, %s): %s", upload_id, exc)
                if acquired:
                    await asyncio.to_thread(self.storage.remove_chunked_files, upload_id)
                    cleaned_on_enospc = True
                return web.json_response(
                    {"error": "电脑磁盘空间已满，分片上传已中止并清理临时文件"}, status=507
                )
            logging.warning("分片写入中断 (%s): %s", upload_id, exc)
            return web.json_response({"error": f"分片传输中断: {exc}"}, status=500)
        except Exception as exc:
            logging.warning("分片写入中断 (%s): %s", upload_id, exc)
            return web.json_response({"error": f"分片传输中断: {exc}"}, status=500)
        finally:
            if current_task is not None:
                self.active_uploads.discard(current_task)
            # 若本片未完整提交且非满盘删除，显式截断回滚到上一已确认断点
            if (
                acquired
                and not committed
                and not cleaned_on_enospc
                and part_path is not None
                and part_path.is_file()
            ):
                try:
                    await asyncio.to_thread(
                        self.storage.truncate_part_to_offset, upload_id
                    )
                except Exception:
                    pass
            if acquired:
                lock.release()
            if slot_acquired:
                await self._upload_limiter.release(slot_weight)

    async def _handle_upload_complete(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "无效的 JSON 请求"}, status=400)
        upload_id = str(body.get("upload_id") or "")
        if not self.storage.is_valid_upload_id(upload_id):
            return web.json_response({"error": "无效的上传会话 ID"}, status=400)

        try:
            final_path, final_name, sender = await asyncio.to_thread(
                self.storage.complete_chunked_upload, upload_id, request["role"]
            )
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except TimeoutError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        except FileNotFoundError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except OSError as exc:
            if is_enospc_error(exc):
                logging.error("分片合并落盘遇磁盘已满 (%s): %s", upload_id, exc)
                return web.json_response(
                    {"error": "电脑磁盘空间已满，文件落盘失败"}, status=507
                )
            logging.exception("完成分片合并失败 (%s)", upload_id)
            return web.json_response({"error": f"文件落盘失败: {exc}"}, status=500)
        except Exception as exc:
            logging.exception("完成分片合并失败 (%s)", upload_id)
            return web.json_response({"error": f"文件落盘失败: {exc}"}, status=500)

        try:
            row = await asyncio.to_thread(
                self.storage.add_file_message,
                sender,
                final_path,
                final_name,
                "saved",
            )
        except OSError as exc:
            if is_enospc_error(exc):
                logging.error("登记分片文件时磁盘空间已满 (%s): %s", upload_id, exc)
                return web.json_response(
                    {"error": "电脑磁盘空间不足，消息保存失败"}, status=507
                )
            raise
        msg = self.serialize_message(row)
        await self.broadcast({"type": "message", "data": msg})
        return web.json_response({"message": msg})

    async def _handle_upload_abort(self, request: web.Request) -> web.Response:
        upload_id = request.match_info["upload_id"]
        if not self.storage.is_valid_upload_id(upload_id):
            return web.json_response({"error": "无效的上传会话 ID"}, status=400)
        try:
            removed = await asyncio.to_thread(
                self.storage.abort_chunked_upload, upload_id, request["role"]
            )
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except TimeoutError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        return web.json_response({"ok": True, "removed": removed})

    async def _handle_delete_message(self, request: web.Request) -> web.Response:
        msg_id_str = request.match_info["id"]
        if not msg_id_str.isdigit():
            return web.json_response({"error": "无效消息 ID"}, status=400)
        msg_id = int(msg_id_str)
        delete_file = request.query.get("delete_file") in ("1", "true")
        ok = await asyncio.to_thread(
            self.storage.delete_message, msg_id, delete_file
        )
        if not ok:
            return web.json_response({"error": "消息不存在"}, status=404)
        await self.broadcast({"type": "delete", "id": msg_id})
        return web.json_response({"ok": True, "id": msg_id})

    async def _handle_batch_delete_messages(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "无效的 JSON 请求"}, status=400)
        raw_ids = body.get("ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            return web.json_response({"error": "未选择要删除的记录"}, status=400)
        try:
            ids = [int(x) for x in raw_ids]
        except (TypeError, ValueError):
            return web.json_response({"error": "包含无效的消息 ID"}, status=400)
        delete_files = bool(body.get("delete_files", False))
        deleted_ids = await asyncio.to_thread(
            self.storage.delete_messages_batch, ids, delete_files
        )
        if deleted_ids:
            await self.broadcast({"type": "batch_delete", "ids": deleted_ids})
        return web.json_response({"ok": True, "deleted_ids": deleted_ids})

    async def _handle_batch_zip(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "无效的 JSON 请求"}, status=400)
        raw_ids = body.get("ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            return web.json_response({"error": "未选择要打包下载的文件"}, status=400)
        try:
            ids = [int(x) for x in raw_ids]
        except (TypeError, ValueError):
            return web.json_response({"error": "包含无效的消息 ID"}, status=400)

        try:
            zip_path, zip_id, packed_count, missing = await asyncio.to_thread(
                self.storage.create_batch_zip, ids
            )
        except FileNotFoundError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except OSError as exc:
            return web.json_response({"error": str(exc)}, status=507)
        except Exception as exc:
            logging.exception("批量打包 ZIP 失败")
            return web.json_response({"error": f"打包失败: {exc}"}, status=500)

        dl_sig, exp = self._sign_zip(zip_id)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        display_name = f"DropDesk_{stamp}_{packed_count}files.zip"
        return web.json_response(
            {
                "download_url": f"/api/zips/{zip_id}?dl_sig={dl_sig}&exp={exp}&name={urllib.parse.quote(display_name)}",
                "file_name": display_name,
                "file_size": zip_path.stat().st_size,
                "packed_count": packed_count,
                "missing": missing,
            }
        )

    async def _handle_zip_download(self, request: web.Request) -> web.StreamResponse:
        zip_id = request.match_info["zip_id"]
        authed = request.get("role") in ("desktop", "mobile") or self._verify_zip_sig(
            zip_id, request.query.get("dl_sig"), request.query.get("exp")
        )
        if not authed:
            html = UNAUTHORIZED_HTML.replace("__TITLE__", "下载链接已失效").replace(
                "__DESC__", "请返回 DropDesk 重新打包下载，或在电脑端重新扫码配对。"
            )
            return web.Response(text=html, status=403, content_type="text/html")

        zip_path = self.storage.get_tmp_zip_path(zip_id)
        if not zip_path:
            html = UNAUTHORIZED_HTML.replace("__TITLE__", "压缩包已过期").replace(
                "__DESC__", "临时打包文件已自动清理，请返回 DropDesk 重新选择打包下载。"
            )
            return web.Response(text=html, status=404, content_type="text/html")

        display_name = request.query.get("name") or zip_id
        headers = {
            "Content-Disposition": _make_content_disposition(display_name, inline=False),
            "X-Content-Type-Options": "nosniff",
        }
        return web.FileResponse(zip_path, headers=headers)

    async def _handle_clear_messages(self, request: web.Request) -> web.Response:
        delete_files = False
        try:
            body = await request.json()
            delete_files = bool(body.get("delete_files", False))
        except Exception:
            pass
        count = await asyncio.to_thread(
            self.storage.clear_messages, delete_files
        )
        await self.broadcast({"type": "clear"})
        return web.json_response({"ok": True, "cleared": count})

    async def _handle_file_thumb(self, request: web.Request) -> web.StreamResponse:
        msg_id_str = request.match_info["id"]
        if not msg_id_str.isdigit():
            raise web.HTTPNotFound()
        row = self.storage.get_message(int(msg_id_str))
        if not row or not row.get("thumb_name"):
            raise web.HTTPNotFound()
        thumb_path = self.storage.get_thumb_path(str(row["thumb_name"]))
        if not thumb_path:
            raise web.HTTPNotFound()
        return web.FileResponse(
            thumb_path,
            headers={"Cache-Control": "private, max-age=86400"},
        )

    def _authorize_file_request(self, request: web.Request, msg_id: int) -> bool:
        if request.get("role") in ("desktop", "mobile"):
            return True
        return self._verify_download_sig(
            msg_id, request.query.get("dl_sig"), request.query.get("exp")
        )

    async def _serve_file(self, request: web.Request, inline: bool) -> web.StreamResponse:
        msg_id_str = request.match_info["id"]
        if not msg_id_str.isdigit():
            raise web.HTTPNotFound()
        msg_id = int(msg_id_str)
        if not self._authorize_file_request(request, msg_id):
            html = UNAUTHORIZED_HTML.replace("__TITLE__", "下载链接已失效").replace(
                "__DESC__", "请返回 DropDesk 页面刷新后重新下载，或在电脑端重新扫码配对。"
            )
            return web.Response(text=html, status=403, content_type="text/html")

        row = self.storage.get_message(msg_id)
        if not row or not row.get("file_path"):
            raise web.HTTPNotFound(text="文件记录不存在")

        file_path = Path(str(row["file_path"]))
        if not file_path.is_file():
            missing_msg = (
                "电脑上的原文件已被移动或删除，无法下载。"
                if row.get("storage_mode") == "ref"
                else "该文件已不在保存目录中，可能已被手动移动或删除。"
            )
            if "application/json" in request.headers.get("Accept", ""):
                return web.json_response({"error": missing_msg}, status=404)
            html = UNAUTHORIZED_HTML.replace("__TITLE__", "文件不可用").replace(
                "__DESC__", missing_msg
            )
            return web.Response(text=html, status=404, content_type="text/html")

        file_name = str(row.get("file_name") or file_path.name)
        mime_type = str(row.get("mime_type") or guess_mime_type(file_name)).lower()
        # 仅安全光栅图片且 msg_type=='image' 允许 inline 渲染，防 .html/.svg 同源存储型 XSS
        allow_inline = (
            inline
            and row.get("msg_type") == "image"
            and mime_type in SAFE_INLINE_IMAGE_MIMES
        )
        headers = {
            "Content-Disposition": _make_content_disposition(
                file_name, inline=allow_inline
            ),
            "X-Content-Type-Options": "nosniff",
        }
        if allow_inline:
            headers["Content-Security-Policy"] = (
                "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; sandbox"
            )
        return web.FileResponse(file_path, headers=headers)

    async def _handle_file_download(self, request: web.Request) -> web.StreamResponse:
        return await self._serve_file(request, inline=False)

    async def _handle_file_raw(self, request: web.Request) -> web.StreamResponse:
        return await self._serve_file(request, inline=True)

    async def _handle_file_sign(self, request: web.Request) -> web.Response:
        msg_id_str = request.match_info["id"]
        if not msg_id_str.isdigit():
            return web.json_response({"error": "无效 ID"}, status=400)
        msg_id = int(msg_id_str)
        row = self.storage.get_message(msg_id)
        if not row or not row.get("file_path"):
            return web.json_response({"error": "文件记录不存在"}, status=404)
        file_path = Path(str(row["file_path"]))
        if not file_path.is_file():
            missing_msg = (
                "电脑上的原文件已被移动或删除，无法下载"
                if row.get("storage_mode") == "ref"
                else "文件已从保存目录移除"
            )
            return web.json_response({"error": missing_msg, "missing": True}, status=404)

        dl_sig, exp = self._sign_download(msg_id)
        payload: dict[str, Any] = {
            "download_url": f"/api/files/{msg_id}/download?dl_sig={dl_sig}&exp={exp}",
            "exp": exp,
        }
        if row.get("msg_type") == "image" and row.get("thumb_name"):
            payload["raw_url"] = f"/api/files/{msg_id}/raw?dl_sig={dl_sig}&exp={exp}"
        return web.json_response(payload)

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        role = request["role"]
        ws = web.WebSocketResponse(heartbeat=25.0, max_msg_size=1024 * 1024)
        await ws.prepare(request)
        self.active_ws[ws] = role
        logging.info("WS 连接建立 (role=%s, total=%d)", role, len(self.active_ws))

        if role == "mobile":
            await self._broadcast_status()
        else:
            await ws.send_str(
                json.dumps(
                    {
                        "type": "status",
                        "online_mobile_count": self._online_mobile_count(),
                        "lan_ip": detect_lan_ip(),
                        "port": self.port,
                    },
                    ensure_ascii=False,
                )
            )

        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except Exception:
                        continue
                    if isinstance(data, dict) and data.get("type") == "ping":
                        await ws.send_str('{"type":"pong"}')
                elif msg.type == WSMsgType.ERROR:
                    logging.warning("WS 通道异常: %s", ws.exception())
        finally:
            self.active_ws.pop(ws, None)
            logging.info("WS 连接关闭 (role=%s, total=%d)", role, len(self.active_ws))
            if role == "mobile" and not self._stopped:
                await self._broadcast_status()
        return ws
