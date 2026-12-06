# Run from the repository root's update-and-build-windows.cmd.
param([switch]$BuildOnly, [string]$TargetDir)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root

function Run([string]$program, [string[]]$arguments) {
    & $program @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$program 失败（退出码 $LASTEXITCODE）"
    }
}

if (-not $BuildOnly) {
    $gitDir = Run git @('rev-parse', '--absolute-git-dir')
    try {
        $buildLock = [IO.File]::Open((Join-Path $gitDir 'ai-reader-build.lock'), 'OpenOrCreate', 'Write', 'None')
    } catch [IO.IOException] {
        throw '无法锁定构建目录，请检查是否已有打包窗口在运行。'
    }
    try {
        Write-Host '[1/4] 更新个人 fork 的校对分支'
        $branch = 'codex/person-group-proofreading'
        $fork = 'https://github.com/xiaobaozi233/AI-Reader-V2.git'
        Run git @('fetch', '--no-tags', $fork, "refs/heads/$branch")
        $remoteCommit = Run git @('rev-parse', 'FETCH_HEAD')
        $changes = Run git @('status', '--porcelain')
        $currentBranch = Run git @('branch', '--show-current')
        & git merge-base --is-ancestor HEAD $remoteCommit
        $canFastForward = $LASTEXITCODE -eq 0
        if (-not $changes -and $currentBranch -eq $branch -and $canFastForward) {
            Run git @('merge', '--ff-only', $remoteCommit)
            Run git @('log', '-1', '--oneline')
            & $PSCommandPath -BuildOnly
        } else {
            Write-Host "保留本地工作目录，从 fork 提交 $remoteCommit 创建临时构建副本。"
            $scratch = Join-Path ([IO.Path]::GetTempPath()) ("air-" + [guid]::NewGuid().ToString('N').Substring(0, 12))
            $target = Join-Path $root 'frontend\src-tauri\target'
            Run git @('worktree', 'add', '--detach', $scratch, $remoteCommit)
            try {
                & (Join-Path $scratch 'scripts\update-and-build-windows.ps1') -BuildOnly -TargetDir $target
            } finally {
                # The installer and Cargo cache live outside this disposable checkout.
                Set-Location -LiteralPath $root
                & git worktree remove --force $scratch
                if ($LASTEXITCODE -ne 0) {
                    Write-Warning "临时构建目录未能清理：$scratch"
                }
            }
        }
    } finally {
        $buildLock.Dispose()
    }
    return
}

$triple = 'x86_64-pc-windows-msvc'
$frontend = Join-Path $root 'frontend'
$backend = Join-Path $root 'backend'
$cargoBin = if ($env:CARGO_HOME) { Join-Path $env:CARGO_HOME 'bin' } else { Join-Path $env:USERPROFILE '.cargo\bin' }
$env:Path = "$cargoBin;$env:Path"
foreach ($tool in 'git', 'uv', 'node', 'npm.cmd', 'rustup') {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw "未找到 $tool，请安装该工具后重新打开脚本。"
    }
}
$env:RUSTUP_TOOLCHAIN = "stable-$triple"
$installed = Run rustup @('toolchain', 'list')
if (-not ($installed -match "^$([regex]::Escape($env:RUSTUP_TOOLCHAIN))( |$)")) {
    Run rustup @('toolchain', 'install', $env:RUSTUP_TOOLCHAIN, '--profile', 'minimal', '--no-self-update')
}

Write-Host '[2/4] 用 Python 3.11 构建后端'
Set-Location -LiteralPath $backend
$env:UV_PYTHON = '3.11'
$env:UV_PYTHON_PREFERENCE = 'only-managed'
$env:UV_PROJECT_ENVIRONMENT = Join-Path $backend '.venv'
Run uv @('python', 'install', '3.11')
Run uv @('sync', '--locked', '--extra', 'embed')
Run uv @('pip', 'install', '--python', '.venv\Scripts\python.exe', 'pyinstaller')
$env:UV_NO_SYNC = '1'
& (Join-Path $PSScriptRoot 'build-sidecar.ps1')

Write-Host '[3/4] 安装前端依赖'
Set-Location -LiteralPath $frontend
$novels = Join-Path $frontend 'src-tauri\resources\novels'
[void][IO.Directory]::CreateDirectory($novels)
$placeholder = Join-Path $novels '.gitkeep'
if (-not (Test-Path -LiteralPath $placeholder)) {
    New-Item -ItemType File -Path $placeholder | Out-Null
}
Run npm.cmd @('ci')

Write-Host '[4/4] 构建 Windows x64 安装包'
$env:CARGO_TARGET_DIR = if ($TargetDir) { $TargetDir } else { Join-Path $frontend 'src-tauri\target' }
$started = [DateTime]::UtcNow
Run (Join-Path $frontend 'node_modules\.bin\tauri.cmd') @('build', '--target', $triple, '--bundles', 'nsis')
$bundle = Join-Path $env:CARGO_TARGET_DIR "$triple\release\bundle\nsis"
$installer = Get-ChildItem -LiteralPath $bundle -Filter '*-setup.exe' -File |
    Where-Object { $_.Length -gt 0 -and $_.LastWriteTimeUtc -ge $started } |
    Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 1
if (-not $installer) {
    throw "未在 $bundle 找到本次生成的安装包。"
}
Write-Host "安装包：$($installer.FullName)" -ForegroundColor Green
Start-Process explorer.exe -ArgumentList ('/select,"' + $installer.FullName + '"')
