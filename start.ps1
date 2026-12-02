$ErrorActionPreference = 'Stop'
try {
    $imagePython = Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe'
    $imageLauncher = Join-Path $PSScriptRoot 'app\scripts\launch_v34.py'
    if (-not (Test-Path -LiteralPath $imagePython -PathType Leaf)) {
        throw '请先运行项目内的“安装图序.cmd”。'
    }
    Start-Process -FilePath $imagePython -ArgumentList ('-E -s -B -X utf8 "' + $imageLauncher + '"') -WindowStyle Hidden
} catch {
    Add-Type -AssemblyName PresentationFramework
    [void][System.Windows.MessageBox]::Show($_.Exception.Message, '图序启动失败')
    exit 2
}
