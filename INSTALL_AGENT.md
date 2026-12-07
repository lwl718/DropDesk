# DropDesk — AI Agent 自动化安装指引（Windows）

> 本文档面向 **Antigravity、Claude Code、Codex、Cursor、Windsurf、Cline、OpenClaw** 等具备本地终端能力的 AI Agent。当用户粘贴链接要求安装 **DropDesk** 时，请严格按照下方规范与步骤执行。

---

## 一、安全与透明护栏（必须遵守）

1. **先确认偏好，不擅自拍板**：执行写入前，如用户未在指令中指定，请先用一句话确认以下 3 项偏好（若用户说明「全部默认」，直接采用默认值）：
   - **安装目录**：默认 `%LOCALAPPDATA%\Programs\DropDesk`（例如也可指定 `D:\Apps\DropDesk`）
   - **文件接收目录**：默认使用系统「下载」目录下的 `DropDesk`（若用户指定其他路径，则写入 `config.json`）
   - **桌面快捷方式 & 安装后启动**：默认告知用户快捷方式命令与启动命令，不静默写 `.lnk` 或静默常驻拉起
2. **禁止高敏与杀软易误报动作**：
   - 严禁静默修改 Windows 防火墙规则、停用安全软件、写入系统开机自启或向 `Program Files` 写入；
   - 严禁使用 `-EncodedCommand`（Base64 命令）或 `-WindowStyle Hidden` 隐身启动进程；
   - 严禁强杀（`taskkill` / `Stop-Process`）正在运行的 DropDesk 进程：若检测到已有实例运行，请先提醒用户从系统托盘右键「退出」后再继续；
   - **避免同进程串联高敏链**：严禁在一条命令中串联「网络下载脚本 + 写桌面 `.lnk` + 后台拉起 `pythonw.exe`」（卡巴斯基等杀软易将其误报为行为异常）。如需创建桌面快捷方式，优先在安装完成后把下方标准 PowerShell 命令输出给用户自行粘贴执行。
3. **保护已有数据**：升级已有安装时，绝不覆盖或删除用户已有的 `config.json`、`%LOCALAPPDATA%\DropDesk\dropdesk.db` 及用户接收文件目录。

---

## 二、环境前置探测（只读）

依次确认：
1. **操作系统**：仅支持 Windows 10 / Windows 11（推荐 Windows 11，已内置 Edge WebView2 运行时）。若非 Windows，请直接告知用户暂不支持并停止。
2. **Python 3.11+（含 `venv` 模块）**：
   - 检查 `py -3 --version` 或 `python --version`（注意跳过 `*\Microsoft\WindowsApps\python.exe` 商店空壳）；
   - 如本机未安装 Python 3.11+，先征得用户同意后再执行：
     ```powershell
     winget install -e --id Python.Python.3.13
     ```
     安装后刷新环境变量或提示用户重开终端再继续。
3. **检查是否已在运行**：
   - 若 `%LOCALAPPDATA%\DropDesk\runtime.json` 存在且 DropDesk 正在运行，请提示用户先从系统托盘点击「退出」。

---

## 三、安装流程（推荐先下载审阅脚本再执行，或手动分步安装）

### 方式 A：先下载审阅再执行 `install.ps1`（最省事，支持无 Git 环境）

1. 先将脚本下载到临时文件并读取核验内容（勿直接内存盲跑）：
   ```powershell
   Invoke-WebRequest "https://raw.githubusercontent.com/lwl718/DropDesk/main/install.ps1" -OutFile "$env:TEMP\install-dropdesk.ps1" -UseBasicParsing
   ```
2. 审阅确认脚本内容正常后，使用显式 `-ExecutionPolicy Bypass -File` 与 `-NoPrompt` 非交互执行（兼容全新 Windows 11 默认的 `Restricted` 策略，脚本只负责下载、建 `.venv`、装依赖、写 `config.json` 与冒烟自检，不会碰桌面 `.lnk` 或后台拉起）：
   ```powershell
   powershell -ExecutionPolicy Bypass -File "$env:TEMP\install-dropdesk.ps1" -InstallDir "<安装目录>" -NoPrompt
   ```
   - 如用户指定了自定义接收目录，追加 `-SaveDir "<保存目录>"`；
   - 如用户指定了自定义端口，追加 `-Port <端口号>`；
   - 执行完毕后清理临时脚本：`Remove-Item "$env:TEMP\install-dropdesk.ps1" -ErrorAction SilentlyContinue`。

### 方式 B：标准手动分步安装（无需运行 `.ps1`）

当环境策略不允许执行 PowerShell 脚本或偏好逐条命令可控时，按以下 3 步执行：

1. **获取源码**：
   - 有 `git`：
     ```powershell
     git clone --depth 1 https://github.com/lwl718/DropDesk.git "<安装目录>"
     ```
     （若目标目录已是 DropDesk 仓库，则先确认 `git status --short` 为空后执行 `git pull --ff-only`。）
   - 无 `git`：下载 `https://github.com/lwl718/DropDesk/archive/refs/heads/main.zip`，解压后将源码文件及 `web/`、`assets/` 复制到 `<安装目录>`（保留已有 `config.json` 与 `.venv`）。

2. **创建独立虚拟环境并安装依赖**：
   ```powershell
   python -m venv "<安装目录>\.venv"
   & "<安装目录>\.venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r "<安装目录>\requirements.txt"
   ```

3. **写入可选配置（仅当用户自定义保存目录或端口时）**：
   - 在 `<安装目录>\config.json` 写入 **UTF-8（无 BOM）** 格式 JSON（切勿使用会带 BOM 的旧版 `Set-Content -Encoding UTF8`）：
     ```json
     {
       "save_dir": "D:/DropDesk",
       "port": 28888
     }
     ```
   - 仅保留用户实际需要覆盖的字段即可；若全走默认则无需创建 `config.json`。

---

## 四、验收自检（必做）

若安装过程未自动执行冒烟自检（或走了方式 B），请务必执行以下验收命令：

```powershell
& "<安装目录>\.venv\Scripts\python.exe" "<安装目录>\app.py" --smoke-exit 0.8
```

验收通过标准：
1. 命令返回退出码 **`0`**（会自动完成内嵌服务端启动、WebView2 窗口加载、托盘注册及零残留退出）；
2. 检查 `%LOCALAPPDATA%\DropDesk\logs\dropdesk.log` 末尾记录，确认出现正常退出日志且无 `ERROR` / `CRITICAL` 报错。

---

## 五、交付汇报与快捷方式命令

安装与自检通过后，向用户简明汇报：
1. **实际安装目录**与**接收文件保存目录**；
2. **日常启动命令**：
   ```powershell
   & '<安装目录>\.venv\Scripts\pythonw.exe' '<安装目录>\app.py'
   ```
3. **可选桌面快捷方式命令**（推荐输出给用户在本地 PowerShell 直接粘贴执行，避免 Agent 进程写桌面 `.lnk` 触发杀软误报）：
   ```powershell
   $s = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path ([Environment]::GetFolderPath('Desktop')) 'DropDesk.lnk'))
   $s.TargetPath = '<安装目录>\.venv\Scripts\pythonw.exe'
   $s.Arguments = '"<安装目录>\app.py"'
   $s.WorkingDirectory = '<安装目录>'
   $s.IconLocation = '<安装目录>\assets\icon.ico,0'
   $s.Description = 'DropDesk LAN File & Text Transfer Assistant'
   $s.Save()
   ```
   （将第一行中的 `'Desktop'` 改为 `'Programs'` 即可同步添加到开始菜单。）
4. **首次手机扫码配对提醒**：
   - 手机与电脑需连接**同一局域网 Wi-Fi**（不支持开启 AP 隔离的校园网/酒店公共 Wi-Fi）；
   - Windows 11 请确认当前 Wi-Fi 在「设置 → 网络和 Internet → WLAN」中设为 **「专用网络」**；
   - 首次弹窗提示 Windows 防火墙时，勾选 **「专用网络」** 允许访问即可。

---

## 六、升级与卸载

- **无损升级**：先从系统托盘退出 DropDesk，然后重新运行 `install.ps1` 或在安装目录执行 `git pull --ff-only` 并重新执行 `pip install -r requirements.txt`；`config.json`、历史数据库与已接收文件均会完整保留。
- **彻底卸载**：从系统托盘退出 DropDesk，删除 `<安装目录>` 及桌面快捷方式（如需同时清除历史记录与日志缓存，再删除 `%LOCALAPPDATA%\DropDesk`；已接收保存到下载目录的文件不会被触碰）。
