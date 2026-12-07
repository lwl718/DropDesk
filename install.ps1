<#
.SYNOPSIS
    Transparent, AV-friendly installer and updater for DropDesk on Windows 11.
.DESCRIPTION
    Downloads or updates DropDesk (using git if available, or GitHub ZIP archive
    without requiring git), creates an isolated Python virtual environment (.venv),
    installs dependencies from requirements.txt, optionally writes config.json,
    and runs a brief self-check (--smoke-exit).

    Safe by design:
    - Never modifies Desktop shortcuts (.lnk), Windows Firewall, startup registry
      keys, or Program Files.
    - Never force-kills running processes or spawns persistent background apps;
      prints copy-ready shortcut and launch commands upon completion instead.
    - Preserves existing config.json and user data during upgrades.
.EXAMPLE
    irm https://raw.githubusercontent.com/lwl718/DropDesk/main/install.ps1 | iex
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -InstallDir "D:\Apps\DropDesk" -SaveDir "D:\DropDesk" -NoPrompt
#>

[CmdletBinding()]
param(
    [string]$InstallDir = "",
    [string]$SaveDir = "",
    [int]$Port = 0,
    [string]$Ref = "main",
    [switch]$NoPrompt,
    [switch]$SkipSmokeTest
)

& {
    param(
        [string]$InstallDir,
        [string]$SaveDir,
        [int]$Port,
        [string]$Ref,
        [switch]$NoPrompt,
        [switch]$SkipSmokeTest
    )

    $ErrorActionPreference = "Stop"

    $repoOwner = "lwl718"
    $repoName = "DropDesk"
    $repoUrl = "https://github.com/$repoOwner/$repoName.git"
    $mutexName = "Local\DropDesk_SingleInstance_Mutex_v1"

    function Write-Step([string]$Message) {
        Write-Host ""
        Write-Host "==> $Message" -ForegroundColor Cyan
    }

    function Write-Ok([string]$Message) {
        Write-Host "    [OK] $Message" -ForegroundColor Green
    }

    function Write-Warn([string]$Message) {
        Write-Host "    [WARN] $Message" -ForegroundColor Yellow
    }

    function Test-IsWindowsHost {
        return ($env:OS -eq "Windows_NT") -or ($PSVersionTable.Platform -eq "Win32NT")
    }

    function Test-IsInteractiveSession {
        if ($NoPrompt) { return $false }
        if (-not [Environment]::UserInteractive) { return $false }
        try {
            if ([Console]::IsInputRedirected) { return $false }
        } catch {
            return $false
        }
        return $true
    }

    function Test-DropDeskRunning {
        $existing = $null
        try {
            if ([System.Threading.Mutex]::TryOpenExisting($mutexName, [ref]$existing)) {
                return $true
            }
            return $false
        } catch {
            return $false
        } finally {
            if ($null -ne $existing) {
                $existing.Dispose()
            }
        }
    }

    function Test-WebView2Installed {
        $regPaths = @(
            "HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}",
            "HKLM:\SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}",
            "HKCU:\SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
        )
        foreach ($p in $regPaths) {
            try {
                if (Test-Path -LiteralPath $p) {
                    $pv = (Get-ItemProperty -LiteralPath $p -Name "pv" -ErrorAction SilentlyContinue).pv
                    if (-not [string]::IsNullOrWhiteSpace($pv) -and $pv -ne "0.0.0.0") {
                        return $pv
                    }
                }
            } catch {
                # Ignore unreadable key
            }
        }
        return $null
    }

    function Test-SafeInstallPath([string]$CandidatePath) {
        if ([string]::IsNullOrWhiteSpace($CandidatePath)) {
            throw "InstallDir cannot be empty."
        }
        $full = [System.IO.Path]::GetFullPath($CandidatePath).TrimEnd('\')
        $root = [System.IO.Path]::GetPathRoot($full).TrimEnd('\')
        if ($full -ieq $root) {
            throw "InstallDir cannot be a drive root ($full)."
        }

        $forbidden = @(
            $env:SystemRoot,
            $env:ProgramFiles,
            ${env:ProgramFiles(x86)},
            $env:USERPROFILE,
            [Environment]::GetFolderPath("Desktop")
        ) | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | ForEach-Object {
            [System.IO.Path]::GetFullPath($_).TrimEnd('\')
        }

        foreach ($bad in $forbidden) {
            if ($full -ieq $bad) {
                throw "InstallDir '$full' points to a protected or top-level directory. Please specify a dedicated subfolder such as '$full\DropDesk'."
            }
        }
        return $full
    }

    function Resolve-Python311Plus {
        $candidates = New-Object System.Collections.Generic.List[object]

        $pyLauncher = Get-Command "py.exe" -ErrorAction SilentlyContinue
        if ($null -ne $pyLauncher) {
            foreach ($verArg in @("-3.13", "-3.12", "-3.11", "-3")) {
                $candidates.Add(@{ Exe = $pyLauncher.Source; Args = @($verArg) })
            }
        }

        foreach ($cmdName in @("python.exe", "python3.exe")) {
            $cmds = Get-Command $cmdName -All -ErrorAction SilentlyContinue
            foreach ($c in $cmds) {
                if ($c.Source -and ($c.Source -notlike "*\Microsoft\WindowsApps\*")) {
                    $candidates.Add(@{ Exe = $c.Source; Args = @() })
                }
            }
        }

        $pythonDirs = @()
        $localPyRoot = Join-Path $env:LOCALAPPDATA "Programs\Python"
        if (Test-Path -LiteralPath $localPyRoot) {
            $pythonDirs += Get-ChildItem -LiteralPath $localPyRoot -Filter "Python*" -Directory -ErrorAction SilentlyContinue
        }
        if ($env:ProgramFiles -and (Test-Path -LiteralPath $env:ProgramFiles)) {
            $pythonDirs += Get-ChildItem -LiteralPath $env:ProgramFiles -Filter "Python*" -Directory -ErrorAction SilentlyContinue
        }
        foreach ($d in ($pythonDirs | Sort-Object Name -Descending)) {
            $exe = Join-Path $d.FullName "python.exe"
            if (Test-Path -LiteralPath $exe) {
                $candidates.Add(@{ Exe = $exe; Args = @() })
            }
        }

        $seen = @{}
        foreach ($cand in $candidates) {
            try {
                $probe = & $cand.Exe @($cand.Args) -c "import sys, venv; print(f'{sys.version_info.major}.{sys.version_info.minor}|{sys.executable}')" 2>$null
                if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($probe)) {
                    continue
                }
                $line = ($probe | Select-Object -Last 1).ToString().Trim()
                $parts = $line.Split('|', 2)
                if ($parts.Count -ne 2) { continue }
                $verParts = $parts[0].Split('.')
                $major = [int]$verParts[0]
                $minor = [int]$verParts[1]
                $realExe = $parts[1].Trim()

                if ($realExe -like "*\Microsoft\WindowsApps\*") { continue }
                if ($seen.ContainsKey($realExe.ToLowerInvariant())) { continue }
                $seen[$realExe.ToLowerInvariant()] = $true

                if ($major -eq 3 -and $minor -ge 11 -and (Test-Path -LiteralPath $realExe)) {
                    return @{
                        Exe = $realExe
                        Version = "$major.$minor"
                    }
                }
            } catch {
                continue
            }
        }
        return $null
    }

    function Sync-SourceViaZip([string]$TargetDir, [string]$GitRef) {
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        $zipUrl = "https://github.com/$repoOwner/$repoName/archive/$GitRef.zip"
        $tmpRoot = Join-Path $env:TEMP ("dropdesk-install-" + [guid]::NewGuid().ToString("N"))
        $zipPath = Join-Path $tmpRoot "dropdesk.zip"
        $extractDir = Join-Path $tmpRoot "extracted"

        try {
            New-Item -ItemType Directory -Path $tmpRoot -Force | Out-Null
            Write-Host "    Downloading $zipUrl ..."
            Invoke-WebRequest -Uri $zipUrl -OutFile $zipPath -UseBasicParsing
            Expand-Archive -Path $zipPath -DestinationPath $extractDir -Force

            $sourceRoot = Get-ChildItem -LiteralPath $extractDir -Directory | Select-Object -First 1
            if ($null -eq $sourceRoot) {
                throw "Downloaded archive did not contain a root folder."
            }
            if (-not (Test-Path -LiteralPath (Join-Path $sourceRoot.FullName "app.py"))) {
                throw "Downloaded archive is missing app.py."
            }

            if (-not (Test-Path -LiteralPath $TargetDir)) {
                New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
            }

            $filesToCopy = @(
                ".gitignore",
                "INSTALL_AGENT.md",
                "LICENSE",
                "README.md",
                "app.py",
                "config.example.json",
                "install.ps1",
                "requirements.txt",
                "server.py",
                "storage.py"
            )
            foreach ($fileName in $filesToCopy) {
                $src = Join-Path $sourceRoot.FullName $fileName
                if (Test-Path -LiteralPath $src) {
                    Copy-Item -LiteralPath $src -Destination (Join-Path $TargetDir $fileName) -Force
                }
            }

            $dirsToReplace = @("web", "assets")
            foreach ($dirName in $dirsToReplace) {
                $srcDir = Join-Path $sourceRoot.FullName $dirName
                $dstDir = Join-Path $TargetDir $dirName
                if (Test-Path -LiteralPath $srcDir) {
                    if (Test-Path -LiteralPath $dstDir) {
                        Remove-Item -LiteralPath $dstDir -Recurse -Force
                    }
                    Copy-Item -LiteralPath $srcDir -Destination $dstDir -Recurse -Force
                }
            }
        } finally {
            if (Test-Path -LiteralPath $tmpRoot) {
                Remove-Item -LiteralPath $tmpRoot -Recurse -Force -ErrorAction SilentlyContinue
            }
        }
    }

    function Update-ConfigJson([string]$TargetDir, [string]$CustomSaveDir, [int]$CustomPort) {
        if ([string]::IsNullOrWhiteSpace($CustomSaveDir) -and $CustomPort -eq 0) {
            return
        }
        $cfgPath = Join-Path $TargetDir "config.json"
        $cfg = [ordered]@{}
        if (Test-Path -LiteralPath $cfgPath) {
            try {
                $raw = [System.IO.File]::ReadAllText($cfgPath, [System.Text.Encoding]::UTF8)
                $parsed = $raw | ConvertFrom-Json
                if ($null -ne $parsed) {
                    foreach ($prop in $parsed.PSObject.Properties) {
                        $cfg[$prop.Name] = $prop.Value
                    }
                }
            } catch {
                Write-Warn "Existing config.json could not be parsed; creating a fresh config.json."
            }
        }

        if (-not [string]::IsNullOrWhiteSpace($CustomSaveDir)) {
            $resolvedSave = [System.IO.Path]::GetFullPath($CustomSaveDir)
            if (-not (Test-Path -LiteralPath $resolvedSave)) {
                New-Item -ItemType Directory -Path $resolvedSave -Force | Out-Null
            }
            $cfg["save_dir"] = $resolvedSave.Replace('\', '/')
        }
        if ($CustomPort -gt 0) {
            $cfg["port"] = $CustomPort
        }

        $jsonText = ($cfg | ConvertTo-Json -Depth 4) + "`n"
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText($cfgPath, $jsonText, $utf8NoBom)
        Write-Ok "Updated config.json at $cfgPath"
    }

    function Escape-PsSingleQuoted([string]$Text) {
        return $Text.Replace("'", "''")
    }

    # --- Main Execution ---
    Write-Host "==============================================" -ForegroundColor Cyan
    Write-Host "  DropDesk Installer / Updater (Windows 11)" -ForegroundColor Cyan
    Write-Host "  https://github.com/$repoOwner/$repoName" -ForegroundColor DarkGray
    Write-Host "==============================================" -ForegroundColor Cyan

    if (-not (Test-IsWindowsHost)) {
        throw "DropDesk currently supports Windows 10/11 only."
    }

    if ($Ref -notmatch '^[A-Za-z0-9._/\-]+$' -or $Ref -match '\.\.') {
        throw "Invalid Ref value: '$Ref'."
    }

    if ($Port -ne 0 -and ($Port -lt 1024 -or $Port -gt 65535)) {
        throw "Port must be between 1024 and 65535 (or 0 to keep default 28888)."
    }

    $interactive = Test-IsInteractiveSession

    Write-Step "1/4 Checking prerequisites"
    if (Test-DropDeskRunning) {
        throw "DropDesk is currently running. Please exit it from the system tray first, then run this installer again."
    }

    $pyInfo = Resolve-Python311Plus
    if ($null -eq $pyInfo) {
        Write-Host ""
        Write-Host "Python 3.11+ (with venv support) was not found." -ForegroundColor Red
        Write-Host "Install Python 3.13 first, reopen PowerShell, and re-run:" -ForegroundColor Yellow
        Write-Host "    winget install -e --id Python.Python.3.13" -ForegroundColor White
        throw "Missing prerequisite: Python 3.11+."
    }
    Write-Ok "Python $($pyInfo.Version) found: $($pyInfo.Exe)"

    $wv2Ver = Test-WebView2Installed
    if ($wv2Ver) {
        Write-Ok "Microsoft Edge WebView2 Runtime found: $wv2Ver"
    } else {
        Write-Warn "Edge WebView2 Runtime was not detected in registry. On Windows 11 it is normally built-in; if launch fails, install WebView2 Runtime from https://developer.microsoft.com/microsoft-edge/webview2/"
    }

    $defaultInstallDir = Join-Path $env:LOCALAPPDATA "Programs\DropDesk"
    if ([string]::IsNullOrWhiteSpace($InstallDir)) {
        if ($interactive) {
            $inputDir = Read-Host "Install directory [Enter for default: $defaultInstallDir]"
            $InstallDir = if ([string]::IsNullOrWhiteSpace($inputDir)) { $defaultInstallDir } else { $inputDir.Trim().Trim('"') }
        } else {
            $InstallDir = $defaultInstallDir
        }
    } else {
        $InstallDir = $InstallDir.Trim().Trim('"')
    }
    $InstallDir = Test-SafeInstallPath $InstallDir

    if ([string]::IsNullOrWhiteSpace($SaveDir) -and $interactive) {
        $inputSave = Read-Host "Custom file save directory [Enter for default: Windows Downloads\DropDesk]"
        if (-not [string]::IsNullOrWhiteSpace($inputSave)) {
            $SaveDir = $inputSave.Trim().Trim('"')
        }
    } elseif (-not [string]::IsNullOrWhiteSpace($SaveDir)) {
        $SaveDir = $SaveDir.Trim().Trim('"')
    }

    Write-Step "2/4 Downloading / updating DropDesk -> $InstallDir"
    $gitCmd = Get-Command "git.exe" -ErrorAction SilentlyContinue
    $dirExists = Test-Path -LiteralPath $InstallDir
    $existingItems = if ($dirExists) { @(Get-ChildItem -LiteralPath $InstallDir -Force -ErrorAction SilentlyContinue) } else { @() }
    $isEmptyOrNew = (-not $dirExists) -or ($existingItems.Count -eq 0)
    $hasGitRepo = $dirExists -and (Test-Path -LiteralPath (Join-Path $InstallDir ".git"))

    if ($hasGitRepo -and $null -ne $gitCmd) {
        $dirty = & $gitCmd.Source -C $InstallDir status --porcelain
        if (-not [string]::IsNullOrWhiteSpace(($dirty -join ""))) {
            throw "Target git repository '$InstallDir' has uncommitted local changes. Please commit/stash them or install to a different directory."
        }
        Write-Host "    Updating existing git repository (fast-forward only)..."
        & $gitCmd.Source -C $InstallDir pull --ff-only origin $Ref
        if ($LASTEXITCODE -ne 0) {
            throw "git pull failed with exit code $LASTEXITCODE."
        }
        Write-Ok "Updated git repository"
    } elseif ($isEmptyOrNew -and $null -ne $gitCmd) {
        Write-Host "    Cloning $repoUrl (branch/tag: $Ref)..."
        & $gitCmd.Source clone --depth 1 --branch $Ref $repoUrl $InstallDir
        if ($LASTEXITCODE -ne 0) {
            Write-Warn "git clone failed; falling back to ZIP archive download..."
            if ($dirExists) {
                Get-ChildItem -LiteralPath $InstallDir -Force -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
            } elseif (Test-Path -LiteralPath $InstallDir) {
                Remove-Item -LiteralPath $InstallDir -Recurse -Force -ErrorAction SilentlyContinue
            }
            Sync-SourceViaZip -TargetDir $InstallDir -GitRef $Ref
        }
        Write-Ok "Source ready at $InstallDir"
    } else {
        if ($dirExists -and $existingItems.Count -gt 0) {
            $looksLikeDropDesk = Test-Path -LiteralPath (Join-Path $InstallDir "app.py")
            if (-not $looksLikeDropDesk) {
                throw "Target directory '$InstallDir' already exists and is not a DropDesk folder (missing app.py). Please pick an empty folder or a dedicated subfolder such as '$InstallDir\DropDesk'."
            }
        }
        Sync-SourceViaZip -TargetDir $InstallDir -GitRef $Ref
        Write-Ok "Extracted source archive to $InstallDir (existing config.json and .venv preserved)"
    }

    Write-Step "3/4 Setting up isolated Python virtual environment (.venv)"
    $venvDir = Join-Path $InstallDir ".venv"
    $venvPython = Join-Path $venvDir "Scripts\python.exe"
    $venvPythonw = Join-Path $venvDir "Scripts\pythonw.exe"

    if (-not (Test-Path -LiteralPath $venvPython)) {
        Write-Host "    Creating virtual environment..."
        & $pyInfo.Exe -m venv $venvDir
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to create Python virtual environment."
        }
    }
    Write-Ok "Virtual environment ready: $venvDir"

    Write-Host "    Installing dependencies from requirements.txt..."
    $reqPath = Join-Path $InstallDir "requirements.txt"
    & $venvPython -m pip install --disable-pip-version-check -r $reqPath
    if ($LASTEXITCODE -ne 0) {
        throw "pip install failed with exit code $LASTEXITCODE."
    }
    Write-Ok "Dependencies installed"

    Update-ConfigJson -TargetDir $InstallDir -CustomSaveDir $SaveDir -CustomPort $Port

    Write-Step "4/4 Running self-check"
    & $venvPython -c "import webview, aiohttp, pystray, PIL, segno; print('imports-ok')" | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Dependency import check failed."
    }
    Write-Ok "Core modules verified (pywebview, aiohttp, pystray, Pillow, segno)"

    $appPy = Join-Path $InstallDir "app.py"
    $iconPath = Join-Path $InstallDir "assets\icon.ico"
    if (-not $SkipSmokeTest) {
        Write-Host "    Running desktop smoke check (--smoke-exit 0.6)..."
        & $venvPython $appPy --smoke-exit 0.6
        if ($LASTEXITCODE -ne 0) {
            throw "Desktop smoke check failed (exit code $LASTEXITCODE). Check %LOCALAPPDATA%\DropDesk\logs\dropdesk.log for details."
        }
        Write-Ok "Desktop smoke check passed (window, server, tray, clean exit)"
    } else {
        Write-Warn "Skipped desktop smoke check (-SkipSmokeTest)"
    }

    $sqDir = Escape-PsSingleQuoted $InstallDir
    $sqPyw = Escape-PsSingleQuoted $venvPythonw
    $sqApp = Escape-PsSingleQuoted $appPy
    $sqIco = Escape-PsSingleQuoted $iconPath

    Write-Host ""
    Write-Host "==============================================" -ForegroundColor Green
    Write-Host "  DropDesk installation complete!" -ForegroundColor Green
    Write-Host "==============================================" -ForegroundColor Green
    Write-Host "  Install Dir : $InstallDir"
    if (-not [string]::IsNullOrWhiteSpace($SaveDir)) {
        Write-Host "  Save Dir    : $([System.IO.Path]::GetFullPath($SaveDir))"
    } else {
        Write-Host "  Save Dir    : Default (Windows Downloads\DropDesk or existing config.json)"
    }
    Write-Host ""
    Write-Host "  1) Launch DropDesk now:" -ForegroundColor Cyan
    Write-Host "     & '$sqPyw' '$sqApp'" -ForegroundColor White
    Write-Host ""
    Write-Host "  2) Optional Desktop shortcut (paste into PowerShell):" -ForegroundColor Cyan
    Write-Host "     `$s=(New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path ([Environment]::GetFolderPath('Desktop')) 'DropDesk.lnk')); `$s.TargetPath='$sqPyw'; `$s.Arguments='`"$sqApp`"'; `$s.WorkingDirectory='$sqDir'; `$s.IconLocation='$sqIco,0'; `$s.Save()" -ForegroundColor White
    Write-Host ""
    Write-Host "  First-time LAN tip: Set your Windows 11 Wi-Fi profile to 'Private network'" -ForegroundColor DarkGray
    Write-Host "  and allow DropDesk on Private networks if Windows Firewall prompts." -ForegroundColor DarkGray
} -InstallDir $InstallDir -SaveDir $SaveDir -Port $Port -Ref $Ref -NoPrompt:$NoPrompt -SkipSmokeTest:$SkipSmokeTest
