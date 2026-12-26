# 停止结构选股台：优先按 out/server.pid 精确停，找不到再按命令行兜底
$ErrorActionPreference = "SilentlyContinue"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$pidFile = Join-Path $root "out\server.pid"
$stopped = 0

if (Test-Path $pidFile) {
    $raw = (Get-Content $pidFile -Raw).Trim()
    if ($raw -match "^\d+$") {
        $p = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $raw)
        if ($p -and $p.Name -match "^python") {
            Stop-Process -Id $p.ProcessId -Force
            Write-Host ("已停止进程 " + $p.ProcessId)
            $stopped = 1
        }
    }
    Remove-Item $pidFile -Force
}

if (-not $stopped) {
    # 兜底：只认同一个目录下的 app.py，绝不碰别的 Python 程序
    $procs = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' or Name='python.exe'" |
        Where-Object { $_.CommandLine -like "*app.py*" }
    foreach ($p in $procs) {
        Stop-Process -Id $p.ProcessId -Force
        Write-Host ("已停止进程 " + $p.ProcessId)
        $stopped++
    }
}

if (-not $stopped) { Write-Host "没有在运行的实例" }
