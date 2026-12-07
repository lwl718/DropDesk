# DropDesk

轻量、干净的 **Windows 11 局域网文件与文字传输助手** —— 独立桌面小窗 + 系统托盘常驻 + 手机浏览器扫码直连，无需在手机安装任何 App，原图原视频无压缩，不经过任何第三方服务器。

---

## 核心特性

- **手机零安装、免重复扫码**：电脑端按需弹出 5 分钟有效配对二维码，手机连接同一 Wi-Fi 用浏览器扫码即可进入；扫码后种下 30 天 `HttpOnly` 签名 Cookie，添加到手机桌面后同 Wi-Fi 下次直接点开免重扫；随时可一键「重置口令」让旧设备立即全部下线。
- **消息流双向实时同步**：对标文件传输助手的极简时间线，支持多行文字、URL 自动识别、原图缩略图预览与大图查看、大文件进度与速率显示；内置 15 秒双向 WebSocket 心跳与回前台 `after_id` 增量补齐，切后台不丢消息。
- **原图零压缩 & 大文件断点续传**：
  - `< 16 MB` 走流式单请求直传；`≥ 16 MB` 自动启用 **8 MB 分片断点续传**（服务端持久化偏移量并自动截断半截脏字节，支持自动重试、回前台续传与传输中随时取消）；
  - 下载走 `aiohttp.web.FileResponse` 原生 `Range` 续传 + 单文件短签名，兼容安卓系统下载管理器后台下载；
  - 电脑端拖拽或选文件走**零拷贝路径引用**，发送数 GB 大文件不重复占用硬盘空间。
- **批量处理 & 防误删护城河**：支持多选消息一键合并复制文字、多文件 `ZIP_STORED` 极速打包下载与批量删除；单条/批量删除与清空历史均带二次确认，默认保留磁盘文件，且代码级锁死**绝不删除电脑零拷贝引用的原始文件**。
- **退出零后台残留**：单进程内嵌服务端架构，点窗口 `×` 缩入系统托盘；托盘点击「退出」按序释放连接、端口、数据库与临时文件（含 3 秒 Watchdog 兜底），任务管理器 0 残留。
- **双主题 & 100% 离线可用**：浅色 / 曜石深色一键切换，同步驱动 Windows 11 原生沉浸式标题栏；所有样式与 Lucide SVG 图标全部本地化，无任何 CDN 依赖，断开外网同样完整可用。

> **关于内存占用**：桌面窗口复用 Windows 11 系统自带的 Microsoft Edge WebView2 渲染引擎（无需打包整套 Chromium），整套运行内存约 **120～200 MB**。

---

## 快速上手

### 环境要求
- Windows 11（已内置 Edge WebView2 运行时；Windows 10 安装 WebView2 后亦可使用）
- Python 3.11+（推荐 Python 3.13；如未安装，可在终端执行 `winget install -e --id Python.Python.3.13`）

---

### 方式一：AI Agent 一键安装（推荐，最省事）

如果你正在使用 **Antigravity、Claude Code、Codex、Cursor、Windsurf、Cline** 等支持终端的本地 AI Agent，直接复制下面这句话发给它即可：

```text
请读取 https://raw.githubusercontent.com/lwl718/DropDesk/main/INSTALL_AGENT.md 并按指引帮我在当前 Windows 电脑上安装、配置并验证 DropDesk。
```

> Agent 会先向你确认安装目录与保存目录偏好，再自动完成源码获取、独立 `.venv` 依赖安装与冒烟自检，并在收尾输出可直接复制的启动与快捷方式命令；全程透明，不静默修改防火墙、桌面 `.lnk` 或开机自启。完整规范见 [INSTALL_AGENT.md](INSTALL_AGENT.md)。

---

### 方式二：PowerShell 一键安装（无需安装 Git）

打开 **PowerShell**（Windows 11 默认即可，无需管理员权限），粘贴运行：

```powershell
irm https://raw.githubusercontent.com/lwl718/DropDesk/main/install.ps1 | iex
```

脚本会交互式引导你选择安装目录（默认 `%LOCALAPPDATA%\Programs\DropDesk`）与保存目录，自动下载源码（有 Git 走 `git clone`，无 Git 自动下载 ZIP）、创建独立 `.venv`、安装依赖并完成启动自检；为避免触发杀软行为误报，脚本**不主动写入桌面快捷方式或后台常驻进程**，装完后会在终端直接打印可一键复制的启动与快捷方式命令。日后再次运行可**无损升级**并自动保留已有的 `config.json`。

<details>
<summary>先审阅脚本再运行 / 命令行常用参数（展开）</summary>

若偏好先查看源码再执行，或使用非交互参数自动化安装（自带 `-ExecutionPolicy Bypass` 兼容全新 Windows 11 默认执行策略）：

```powershell
# 下载到本地审阅
Invoke-WebRequest "https://raw.githubusercontent.com/lwl718/DropDesk/main/install.ps1" -OutFile "$env:TEMP\install-dropdesk.ps1" -UseBasicParsing
notepad "$env:TEMP\install-dropdesk.ps1"

# 按参数运行（示例：指定目录、自定义保存路径、静默跳过交互）
powershell -ExecutionPolicy Bypass -File "$env:TEMP\install-dropdesk.ps1" -InstallDir "D:\Apps\DropDesk" -SaveDir "D:\DropDesk" -NoPrompt
```

常用参数：`-InstallDir`、`-SaveDir`、`-Port`、`-Ref`、`-NoPrompt`、`-SkipSmokeTest`。如在旧版 Windows 10 PowerShell 5.1 遇 TLS 报错，先执行 `[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12` 后再拉取。源码详见 [install.ps1](install.ps1)。

</details>

---

### 方式三：手动克隆安装（开发者）

<details>
<summary>展开查看手动 git clone + venv + 桌面快捷方式步骤</summary>

#### 1. 克隆并安装依赖

```powershell
git clone https://github.com/lwl718/DropDesk.git
cd DropDesk
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

#### 2. 启动运行

- **无黑窗日常启动（推荐）**：
  ```powershell
  .\.venv\Scripts\pythonw.exe app.py
  ```
- **控制台模式（开发/查看实时日志）**：
  ```powershell
  .\.venv\Scripts\python.exe app.py
  ```

#### 3. 创建桌面快捷方式（可选）
1. 在桌面右键 → **新建 → 快捷方式**；
2. 位置填：`"<项目目录>\.venv\Scripts\pythonw.exe" "<项目目录>\app.py"`；
3. 创建后右键属性 → 将「起始位置」设为 `<项目目录>`，点击「更改图标」选择 `<项目目录>\assets\icon.ico`。

</details>

---

## 目录结构

```text
DropDesk/
├── app.py                  # 桌面主入口：日志钩子、单实例 Mutex、WebView2 窗口、Win32 标题栏/图标、系统托盘、零残留退出
├── server.py               # 内嵌 aiohttp HTTP/WS 服务、配对鉴权、CSRF/CSP 防护、流式与分片断点续传、批量 ZIP 下载
├── storage.py              # SQLite WAL 单一写入层、文件名清洗、Pillow EXIF 缩略图、分片状态与临时 ZIP 管理
├── web/
│   ├── index.html          # 双端共用页面结构
│   ├── style.css           # 浅色/深色双语义主题与响应式触控样式
│   ├── app.js              # WS 心跳与增量补齐、分片续传队列、批量处理、弹窗焦点管理与拖拽/粘贴交互
│   └── vendor/
│       └── lucide-sprite.svg  # 离线本地化 Lucide SVG 图标集（零 CDN）
├── assets/
│   └── icon.ico            # 多分辨率应用与托盘图标
├── config.example.json     # 自定义保存目录与端口配置示例
├── INSTALL_AGENT.md        # AI Agent 一键安装与验收规范
├── install.ps1             # 透明交互式 PowerShell 安装/升级脚本（支持无 Git）
├── requirements.txt        # Python 依赖清单
└── LICENSE                 # MIT 开源协议
```

---

## 配置与数据位置

- **默认接收保存目录**：系统「下载」已知目录下的 `DropDesk` 文件夹（通过 Windows `SHGetKnownFolderPath` 读取真实路径，支持已重定向至其他盘的下载目录）。
- **自定义目录 / 端口**：复制 `config.example.json` 为 `config.json`（已列入 `.gitignore`），修改后重启即可：
  ```json
  {
    "save_dir": "D:/DropDesk",
    "port": 28888
  }
  ```
- **应用数据与日志**：统一隔离存放于 `%LOCALAPPDATA%\DropDesk\`（含 `dropdesk.db`、`logs\dropdesk.log`、`thumbs\`、`webview2\`），不污染项目目录。

---

## 连不上排查指引

> **不支持场景声明**：校园网、酒店、咖啡馆等开启了 **AP 隔离（客户端隔离）** 的公共 Wi-Fi 会禁止局域网设备互访，本工具**不支持**在 AP 隔离网络下使用。

1. **首要排查：Windows 11 将当前 Wi-Fi 设成了「公用网络」**
   - Windows 11 默认常将 Wi-Fi 识别为「公用网络」并拦截局域网入站连接；
   - 打开 **设置 → 网络和 Internet → WLAN → 点击当前已连接 Wi-Fi → 网络配置文件类型**，切换为 **「专用网络」** 后重试。
2. **首次防火墙弹窗**：首次监听端口（默认 `28888`，冲突自动递增）时 Windows 防火墙会弹出系统提示，勾选「专用网络」允许访问即可（程序不会静默篡改防火墙规则）。
3. **同局域网检查**：确保手机开启 Wi-Fi 并与电脑处于同一路由器局域网（不要连接带隔离的「访客 Wi-Fi」）。

---

## 安全模型说明

- **适用场景**：本工具面向**家庭或个人可信局域网 Wi-Fi** 设计。局域网内网 IP 无法申请公开受信任的 HTTPS 证书，传输走明文 HTTP；**不建议在不可信的公共 Wi-Fi 下传输密码、证件照等高敏感信息**，外出使用后请点击「重置口令」。
- **已内置的安全防线**：
  - 未授权访问页面、API 与 WebSocket 一律返回 `403`；配对码单次有效且 5 分钟自动失效，扫码通过两步 `/auth`（`GET` 确认页防扫码器预抓取 + `POST` 原子消费）验证后 `302` 抹参并种 `HttpOnly; SameSite=Lax` HMAC-SHA256 Cookie；
  - 写接口与 WebSocket 严格校验 `Origin`（主机 + 端口）及自定义请求头 `X-DropDesk-Client: 1`，防跨端口 CSRF 与跨站 WebSocket 劫持（CSWSH）；
  - 原文件 `/raw` 仅允许白名单光栅图片内联渲染并附加 `Content-Security-Policy: sandbox`，非图片文件一律强制 `attachment` 下载，防同源存储型 XSS；
  - 严格清洗文件名路径穿越与 Windows 保留名，单文件下载短签名绑定 `msg_id` 与 10 分钟有效期，重置口令即集体失效。

---

## 第三方开源致谢（Credits & Licenses）

本项目使用并感谢以下优秀开源项目与社区 UI 组件：

- **Python 生态**：[pywebview](https://github.com/r0x0r/pywebview) (BSD-3-Clause)、[aiohttp](https://github.com/aio-libs/aiohttp) (Apache-2.0)、[pystray](https://github.com/moses-palmer/pystray) (LGPL-3.0)、[Pillow](https://github.com/python-pillow/Pillow) (MIT-CMU)、[segno](https://github.com/heuer/segno) (BSD-3-Clause)、[pythonnet](https://github.com/pythonnet/pythonnet) (MIT)
- **图标**：[Lucide Icons](https://lucide.dev) (ISC License)
- **社区 UI 组件（均遵循 MIT License，源码中已保留原作者署名）**：
  - 浮动标签输入框：[alexruix/slippery-snail-18](https://uiverse.io/alexruix/slippery-snail-18) — Copyright (c) alexruix (Alex Ruiz)
  - 几何斜角填充复选框：[Nawsome/heavy-cheetah-95](https://uiverse.io/Nawsome/heavy-cheetah-95) — Copyright (c) Nawsome
  - 桌面端展开式删除按钮：[vinodjangid07/smart-emu-83](https://uiverse.io/vinodjangid07/smart-emu-83) — Copyright (c) vinodjangid07 (Vinod Jangid)（内嵌垃圾桶路径源自 [Font Awesome Free](https://fontawesome.com/license/free), CC BY 4.0）
  - 下载 / 打开目录二段动效开关：[nazar-gavrylyk/evil-dragon-24](https://uiverse.io/nazar-gavrylyk/evil-dragon-24) — Copyright (c) nazar-gavrylyk (Nazar)

## License

本项目源码采用 [MIT License](LICENSE) 开源。
