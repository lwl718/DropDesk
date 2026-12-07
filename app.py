"""DropDesk 桌面主入口。

核心职责：
- 启动首行初始化滚动文件日志并挂载 sys.excepthook / threading.excepthook（防 pythonw 静默闪退）；
- Windows 命名 Mutex 单实例防多开，重复启动自动通过本机专用唤醒口唤起已在托盘中的旧窗口；
- Edge WebView2 独立桌面小窗（缓存显式隔离至 %LOCALAPPDATA%\\DropDesk\\webview2）；
- 拖拽文件（pywebviewFullPath）与原生选择文件走零拷贝路径引用；
- pystray 系统托盘常驻：点 × 隐藏至托盘，右键菜单含打开窗口/连接二维码/打开保存目录/退出；
- 干净退出零残留：3 秒 Watchdog 兜底 + 卸载托盘 + 关全部 WS/取消上传/停 aiohttp + 关 SQLite + 销毁窗口。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
import winreg
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw
import pystray
import webview
from webview.dom import DOMEventHandler, _dnd_state

from server import DropDeskServer
from storage import Storage, get_app_data_dir, get_default_save_dir, load_optional_config

PROJECT_DIR = Path(__file__).resolve().parent
MUTEX_NAME = "Local\\DropDesk_SingleInstance_Mutex_v1"
APP_USER_MODEL_ID = "DropDesk.Desktop.App.v1"
ERROR_ALREADY_EXISTS = 183


def setup_logging() -> Path:
    """启动第一件事：初始化滚动文件日志并挂载全局未捕获异常钩子。"""
    log_dir = get_app_data_dir() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "dropdesk.log"

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] [%(threadName)s] %(message)s"
    )
    file_handler = RotatingFileHandler(
        log_file, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()
    root.addHandler(file_handler)

    # 仅在存在真实控制台流时输出到 stdout（pythonw 下 sys.stdout 为 None）
    if sys.stdout is not None:
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(formatter)
        root.addHandler(stream_handler)

    def _sys_excepthook(exc_type, exc_value, exc_tb):
        logging.critical("未捕获的主线程异常", exc_info=(exc_type, exc_value, exc_tb))

    def _thread_excepthook(args):
        logging.critical(
            "未捕获的子线程异常 (%s)",
            args.thread.name if args.thread else "unknown",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _sys_excepthook
    threading.excepthook = _thread_excepthook
    return log_file


def get_runtime_file() -> Path:
    return get_app_data_dir() / "runtime.json"


def acquire_single_instance_mutex() -> tuple[int | None, bool]:
    """申请 Windows 命名互斥体，返回 (handle, already_running)。"""
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    last_err = ctypes.GetLastError()
    if last_err == ERROR_ALREADY_EXISTS:
        if handle:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
        return None, True
    return handle, False


def release_mutex(handle: int | None) -> None:
    if handle:
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_bool
            kernel32.CloseHandle(ctypes.c_void_p(handle))
        except Exception:
            pass


def wake_existing_instance() -> bool:
    """向已运行的 DropDesk 实例发送本机唤醒请求，把托盘中的旧窗口拉回前台。"""
    rt_path = get_runtime_file()
    if not rt_path.is_file():
        return False
    try:
        info = json.loads(rt_path.read_text(encoding="utf-8"))
        port = int(info["port"])
        token = str(info["activate_token"])
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/internal/activate",
            data=b"",
            method="POST",
            headers={"X-Activate-Token": token},
        )
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            return resp.status == 200
    except Exception as exc:
        logging.warning("唤醒已有实例失败: %s", exc)
        return False


def load_tray_image() -> Image.Image:
    ico_path = PROJECT_DIR / "assets" / "icon.ico"
    if ico_path.is_file():
        try:
            with Image.open(ico_path) as im:
                return im.convert("RGBA")
        except Exception:
            pass
    # 兜底绘制微信绿小图标
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((4, 4, 60, 60), radius=14, fill=(7, 193, 96, 255))
    draw.polygon([(20, 34), (32, 20), (44, 34)], fill=(255, 255, 255, 255))
    draw.rectangle((28, 32, 36, 46), fill=(255, 255, 255, 255))
    return img


def detect_system_theme() -> str:
    """读取 Windows 当前应用深浅色模式偏好，返回 'dark' 或 'light'。"""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return "light" if int(val) == 1 else "dark"
    except Exception:
        return "light"


def set_windows_app_user_model_id() -> None:
    """为当前进程声明独立 AppUserModelID，避免任务栏把窗口归到 pythonw.exe 显示默认 Python 图标。"""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception as exc:
        logging.debug("设置 AppUserModelID 失败（已忽略）: %s", exc)


def apply_win32_window_icon(hwnd: int, ico_path: Path) -> list[int]:
    """通过 WM_SETICON 为窗口同时设置任务栏大图标与标题栏小图标。"""
    if not hwnd or not ico_path.is_file():
        return []
    handles: list[int] = []
    try:
        user32 = ctypes.windll.user32
        user32.LoadImageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.LoadImageW.restype = ctypes.c_void_p
        user32.SendMessageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_void_p,
        ]
        user32.SendMessageW.restype = ctypes.c_ssize_t

        WM_SETICON = 0x0080
        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x00000010

        h_big = user32.LoadImageW(None, str(ico_path), IMAGE_ICON, 48, 48, LR_LOADFROMFILE)
        h_small = user32.LoadImageW(None, str(ico_path), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
        if h_big:
            user32.SendMessageW(ctypes.c_void_p(hwnd), WM_SETICON, 1, ctypes.c_void_p(h_big))
            handles.append(int(h_big))
        if h_small:
            user32.SendMessageW(ctypes.c_void_p(hwnd), WM_SETICON, 0, ctypes.c_void_p(h_small))
            handles.append(int(h_small))
    except Exception as exc:
        logging.debug("设置原生窗口任务栏图标失败（已忽略）: %s", exc)
    return handles


def open_and_select_file_win32(target: Path) -> None:
    """使用 Windows 原生 Shell API 精准打开文件所在目录并高亮选中目标文件（不受中文/空格/逗号影响）。"""
    resolved = str(target.resolve())
    try:
        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32
        ole32.CoInitialize.argtypes = [ctypes.c_void_p]
        ole32.CoInitialize.restype = ctypes.c_long
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None
        shell32.ILCreateFromPathW.argtypes = [ctypes.c_wchar_p]
        shell32.ILCreateFromPathW.restype = ctypes.c_void_p
        shell32.SHOpenFolderAndSelectItems.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_ulong,
        ]
        shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long
        shell32.ILFree.argtypes = [ctypes.c_void_p]

        hr_init = ole32.CoInitialize(None)
        should_uninit = hr_init in (0, 1)  # S_OK(0) / S_FALSE(1) 必须配对 CoUninitialize
        try:
            pidl = shell32.ILCreateFromPathW(resolved)
            if pidl:
                try:
                    hr = shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
                    if hr == 0:
                        return
                finally:
                    shell32.ILFree(pidl)
        finally:
            if should_uninit:
                ole32.CoUninitialize()
    except Exception as exc:
        logging.warning("SHOpenFolderAndSelectItems 失败，降级使用 explorer /select: %s", exc)

    # 降级方案：紧贴逗号零空格 + 双引号包裹绝对路径，避免 explorer 解析错目录
    subprocess.Popen(f'explorer.exe /select,"{resolved}"')


def apply_win32_titlebar_theme(hwnd: int, dark: bool) -> None:
    """调用 Windows DWM 接口同步切换原生窗口标题栏深浅色与底色。"""
    if not hwnd:
        return
    try:
        dwmapi = ctypes.windll.dwmapi
        use_dark = ctypes.c_int(1 if dark else 0)
        # Win11 (20) & Win10 1903+ (19) 沉浸式暗色标题栏
        for attr in (20, 19):
            dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd),
                ctypes.c_uint(attr),
                ctypes.byref(use_dark),
                ctypes.sizeof(use_dark),
            )
        # Win11 自定义标题栏底色 (DWMWA_CAPTION_COLOR = 35, COLORREF 0x00BBGGRR)
        # 深色 #14171C -> 0x001C1714；浅色 #FFFFFF -> 0x00FFFFFF，与顶栏零色差融合
        caption_color = ctypes.c_uint(0x001C1714 if dark else 0x00FFFFFF)
        dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(35),
            ctypes.byref(caption_color),
            ctypes.sizeof(caption_color),
        )
        # 触发非客户区立即重绘，无需拖动窗口才变色
        ctypes.windll.user32.SetWindowPos(
            ctypes.c_void_p(hwnd),
            None,
            0,
            0,
            0,
            0,
            0x0001 | 0x0002 | 0x0004 | 0x0020,  # NOSIZE|NOMOVE|NOZORDER|FRAMECHANGED
        )
    except Exception as exc:
        logging.debug("设置原生标题栏主题失败（已忽略）: %s", exc)


class JsApi:
    """专供前端调用的极简隔离桥接类（严禁挂任何公开对象引用，防 pywebview 递归反射）。"""

    def __init__(self, app: DropDeskApp):
        self._app = app

    def pick_files(self, images_only: bool = False) -> dict[str, Any]:
        return self._app.pick_and_send_files(images_only=bool(images_only))

    def open_save_dir(self) -> dict[str, Any]:
        self._app.open_save_dir()
        return {"ok": True}

    def reveal_file(self, msg_id: int) -> dict[str, Any]:
        return self._app.reveal_file(int(msg_id))

    def set_theme(self, theme: str) -> dict[str, Any]:
        return self._app.set_theme(str(theme))

    def open_external_url(self, url: str) -> dict[str, Any]:
        url_str = str(url or "").strip()
        if url_str.startswith(("http://", "https://")):
            webbrowser.open(url_str)
            return {"ok": True}
        return {"ok": False, "error": "仅支持打开 http/https 链接"}


class DropDeskApp:
    """DropDesk 桌面应用主控。"""

    def __init__(self, smoke_exit_after: float | None = None):
        self.smoke_exit_after = smoke_exit_after
        cfg = load_optional_config(PROJECT_DIR)

        raw_save_dir = cfg.get("save_dir")
        save_dir = Path(raw_save_dir).expanduser() if raw_save_dir else get_default_save_dir()
        base_port = int(cfg.get("port", 28888))

        self.storage = Storage(save_dir=save_dir)
        saved_theme = self.storage.get_setting("desktop_theme", "")
        self._theme = saved_theme if saved_theme in ("dark", "light") else detect_system_theme()
        self.server = DropDeskServer(
            storage=self.storage,
            web_dir=PROJECT_DIR / "web",
            base_port=base_port,
            on_activate_window=self.show_window,
        )
        self.window: webview.Window | None = None
        self.tray: pystray.Icon | None = None
        self._mutex_handle: int | None = None

        self._exiting = False
        self._exit_lock = threading.Lock()
        self._exit_started_at: float | None = None
        self._window_ready = threading.Event()
        self._hicons: list[int] = []
        self._icon_applied = False

    def _write_runtime_info(self) -> None:
        info = {
            "pid": os.getpid(),
            "port": self.server.port,
            "activate_token": self.server.activate_token,
        }
        try:
            get_runtime_file().write_text(json.dumps(info), encoding="utf-8")
        except Exception as exc:
            logging.warning("写入 runtime.json 失败: %s", exc)

    def _remove_runtime_info(self) -> None:
        try:
            get_runtime_file().unlink(missing_ok=True)
        except Exception:
            pass

    def _notify_ui(self, text: str, kind: str = "ok") -> None:
        if not self.window or self._exiting:
            return
        try:
            t = json.dumps(text, ensure_ascii=False)
            k = json.dumps(kind, ensure_ascii=False)
            self.window.evaluate_js(f"window.__dropdeskNotify && window.__dropdeskNotify({t}, {k})")
        except Exception:
            pass

    def pick_and_send_files(self, images_only: bool = False) -> dict[str, Any]:
        if not self.window or self._exiting:
            return {"added": [], "skipped": []}
        file_types = (
            ("图片文件 (*.jpg;*.jpeg;*.png;*.gif;*.webp;*.bmp)",)
            if images_only
            else ("所有文件 (*.*)",)
        )
        selected = self.window.create_file_dialog(
            webview.FileDialog.OPEN,
            allow_multiple=True,
            file_types=file_types,
        )
        if not selected:
            return {"added": [], "skipped": []}
        paths = [str(p) for p in selected]
        return self.server.register_desktop_files_sync(paths)

    def _get_window_hwnd(self) -> int:
        if not self.window or not getattr(self.window, "native", None):
            return 0
        try:
            return int(self.window.native.Handle.ToInt64())
        except Exception:
            try:
                return int(self.window.native.Handle.ToInt32())
            except Exception:
                return 0

    def _apply_native_theme(self, theme: str) -> None:
        hwnd = self._get_window_hwnd()
        if hwnd:
            apply_win32_titlebar_theme(hwnd, dark=(theme == "dark"))

    def _apply_native_icon(self) -> None:
        if self._icon_applied:
            return
        hwnd = self._get_window_hwnd()
        if not hwnd:
            return
        ico_path = PROJECT_DIR / "assets" / "icon.ico"
        handles = apply_win32_window_icon(hwnd, ico_path)
        if handles:
            self._hicons.extend(handles)
            self._icon_applied = True

    def _on_shown(self) -> None:
        self._apply_native_icon()
        self._apply_native_theme(self._theme)

    def set_theme(self, theme: str) -> dict[str, Any]:
        normalized = "dark" if theme == "dark" else "light"
        self._theme = normalized
        self.storage.set_setting("desktop_theme", normalized)
        self._apply_native_theme(normalized)
        return {"ok": True, "theme": normalized}

    def open_save_dir(self, icon=None, item=None) -> None:
        self.storage.save_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(self.storage.save_dir))
        except Exception as exc:
            logging.warning("打开保存目录失败: %s", exc)
            self._notify_ui(f"打开目录失败: {exc}", "error")

    def reveal_file(self, msg_id: int) -> dict[str, Any]:
        row = self.storage.get_message(msg_id)
        if not row or not row.get("file_path"):
            return {"ok": False, "error": "文件记录不存在"}
        target = Path(str(row["file_path"]))
        if not target.is_file():
            return {"ok": False, "error": "原文件已被移动或删除"}
        try:
            logging.info("定位打开文件目录: %s", target)
            open_and_select_file_win32(target)
            return {"ok": True}
        except Exception as exc:
            logging.warning("定位文件失败: %s", exc)
            return {"ok": False, "error": f"无法打开资源管理器: {exc}"}

    def show_window(self, icon=None, item=None) -> None:
        if not self.window or self._exiting:
            return
        try:
            self.window.show()
            try:
                self.window.restore()
            except Exception:
                pass
            # 短暂置顶切回确保窗口可靠浮到前台
            try:
                self.window.on_top = True
                self.window.on_top = False
            except Exception:
                pass
        except Exception as exc:
            logging.warning("唤出窗口失败: %s", exc)

    def open_qr_from_tray(self, icon=None, item=None) -> None:
        self.show_window()
        if self.window and not self._exiting:
            try:
                self.window.evaluate_js("window.__dropdeskOpenQr && window.__dropdeskOpenQr()")
            except Exception as exc:
                logging.warning("托盘唤起二维码失败: %s", exc)

    def _on_closing(self) -> bool:
        if self._exiting:
            return True
        if self.window:
            self.window.hide()
        logging.info("主窗口已隐藏到系统托盘")
        return False

    def _on_drop(self, e: dict[str, Any]) -> None:
        files = (e.get("dataTransfer") or {}).get("files") or []
        paths = [str(f.get("pywebviewFullPath")) for f in files if f.get("pywebviewFullPath")]
        if not paths:
            logging.info("拖拽事件未获取到 pywebviewFullPath")
            return
        logging.info("桌面拖拽收到 %d 个本地文件，走零拷贝登记", len(paths))
        res = self.server.register_desktop_files_sync(paths)
        skipped = res.get("skipped") or []
        if skipped:
            self._notify_ui(f"已跳过：{skipped[0]}", "error")

    def _on_loaded(self) -> None:
        if not self.window or self._exiting:
            return
        self._apply_native_icon()
        self._apply_native_theme(self._theme)
        try:
            current_url = str(self.window.get_current_url() or "")
        except Exception:
            current_url = ""
        # 页面级 JS 守卫：同一文档绝不重复绑定，F5 刷新新文档自动恢复零拷贝拖拽
        if "/desktop-entry" in current_url:
            return
        try:
            if self.window.evaluate_js("Boolean(window.__dropdeskDropBound)"):
                self._window_ready.set()
                return
            _dnd_state["paths"].clear()
            self.window.dom.document.events.dragover += DOMEventHandler(
                lambda e: None, True, True
            )
            self.window.dom.document.events.drop += DOMEventHandler(
                self._on_drop, True, True
            )
            _dnd_state["num_listeners"] = 1
            self.window.evaluate_js("window.__dropdeskDropBound = true")
            logging.info("首页加载完成，已绑定 pywebview 零拷贝拖拽监听")
            self._window_ready.set()
        except Exception as exc:
            logging.warning("绑定拖拽事件失败: %s", exc)

    def trigger_exit(self, icon=None, item=None) -> None:
        with self._exit_lock:
            if self._exiting:
                return
            self._exiting = True
            self._exit_started_at = time.perf_counter()

        logging.info("收到退出指令，开始零残留清理流程")

        # 3 秒 Watchdog 兜底（防止极端卡死遗留后台进程）
        def _watchdog() -> None:
            time.sleep(3.0)
            logging.error("退出超过 3 秒，触发 Watchdog 强制退出")
            os._exit(0)

        threading.Thread(target=_watchdog, name="exit-watchdog", daemon=True).start()

        def _cleanup() -> None:
            # 1. 立即隐藏窗口、移除 runtime.json 并卸载托盘图标，防幽灵残影与新实例误唤醒
            self._remove_runtime_info()
            if self.window:
                try:
                    self.window.hide()
                except Exception:
                    pass
            if self.tray:
                try:
                    self.tray.visible = False
                    self.tray.stop()
                except Exception as exc:
                    logging.warning("卸载托盘异常: %s", exc)

            # 2. 主动断开全部 WS、cancel 活跃上传、在 1.6s 总预算内停止 aiohttp 释放端口
            self.server.stop_sync(timeout=1.6)

            # 3. 关闭 SQLite 并自动清理临时 ZIP
            self.storage.close()

            # 4. 销毁 WebView2 窗口（驱动主线程 webview.start 返回）
            if self.window:
                try:
                    self.window.destroy()
                except Exception as exc:
                    logging.warning("销毁主窗口异常: %s", exc)

        threading.Thread(target=_cleanup, name="exit-cleanup", daemon=True).start()

    def _start_tray(self) -> None:
        menu = pystray.Menu(
            pystray.MenuItem("打开窗口", self.show_window, default=True),
            pystray.MenuItem("连接二维码", self.open_qr_from_tray),
            pystray.MenuItem("打开保存目录", self.open_save_dir),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", self.trigger_exit),
        )
        self.tray = pystray.Icon(
            "DropDesk",
            load_tray_image(),
            "DropDesk 局域网文件传输助手",
            menu,
        )
        self.tray.run_detached()

    def _run_smoke_exit(self) -> None:
        assert self.smoke_exit_after is not None
        self._window_ready.wait(timeout=8.0)
        time.sleep(self.smoke_exit_after)
        logging.info("冒烟验证：模拟隐藏到托盘 -> 唤出 -> 退出")
        self._on_closing()
        time.sleep(0.4)
        self.show_window()
        time.sleep(0.4)
        self.trigger_exit()

    def run(self, mutex_handle: int | None) -> int:
        self._mutex_handle = mutex_handle
        try:
            self.server.start()
            self._write_runtime_info()
            self._start_tray()

            entry_url = (
                f"http://127.0.0.1:{self.server.port}/desktop-entry"
                f"?key={self.server.desktop_boot_key}"
            )
            storage_dir = str(get_app_data_dir() / "webview2")
            icon_path = PROJECT_DIR / "assets" / "icon.ico"

            self.window = webview.create_window(
                "DropDesk 文件传输助手",
                url=entry_url,
                width=860,
                height=720,
                min_size=(420, 520),
                js_api=JsApi(self),
                background_color="#0D0F12" if self._theme == "dark" else "#F4F5F7",
            )
            self.window.events.closing += self._on_closing
            self.window.events.shown += self._on_shown
            self.window.events.loaded += self._on_loaded

            if self.smoke_exit_after is not None:
                threading.Thread(
                    target=self._run_smoke_exit, name="smoke-exit", daemon=True
                ).start()

            webview.start(
                gui="edgechromium",
                private_mode=False,
                storage_path=storage_dir,
                icon=str(icon_path) if icon_path.is_file() else None,
            )

            elapsed = (
                time.perf_counter() - self._exit_started_at
                if self._exit_started_at
                else 0.0
            )
            logging.info("DropDesk 主循环已正常退出，退出耗时=%.3fs", elapsed)
            return 0
        finally:
            if not self._exiting:
                self.server.stop_sync(timeout=1.5)
                self._remove_runtime_info()
                self.storage.close()
                if self.tray:
                    try:
                        self.tray.stop()
                    except Exception:
                        pass
            for h in self._hicons:
                try:
                    ctypes.windll.user32.DestroyIcon(ctypes.c_void_p(h))
                except Exception:
                    pass
            self._hicons.clear()
            release_mutex(self._mutex_handle)


def main() -> None:
    setup_logging()
    set_windows_app_user_model_id()
    parser = argparse.ArgumentParser(description="DropDesk 局域网文件传输助手")
    parser.add_argument(
        "--smoke-exit",
        type=float,
        default=None,
        help="内部冒烟测试参数：加载后延迟指定秒数自动测试隐藏/唤出并退出",
    )
    args = parser.parse_args()
    mutex_handle, already_running = acquire_single_instance_mutex()
    if already_running:
        woke = wake_existing_instance()
        logging.info("检测到已有 DropDesk 实例在运行，唤醒旧窗口=%s，当前进程退出", woke)
        sys.exit(0)
    code = DropDeskApp(smoke_exit_after=args.smoke_exit).run(mutex_handle=mutex_handle)
    sys.exit(code)


if __name__ == "__main__":
    main()
