param(
    [string]$PythonPath,
    [switch]$NonInteractive
)

$ErrorActionPreference = 'Stop'
$exitCode = 0
$installLock = $null
if ([Console]::IsOutputRedirected) {
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
}

$pythonInstallUrl = 'https://www.python.org/downloads/windows/'
$webViewInstallUrl = 'https://developer.microsoft.com/en-us/microsoft-edge/webview2/'
$pythonProbe = "import sys, sysconfig; assert sys.implementation.name == 'cpython' and sys.version_info[:2] == (3, 13) and sysconfig.get_platform() == 'win-amd64' and not sysconfig.get_config_var('Py_GIL_DISABLED')"

function Test-Python([string]$Executable, [string]$Probe) {
    if (-not $Executable -or -not (Test-Path -LiteralPath $Executable -PathType Leaf)) { return $false }
    $ErrorActionPreference = 'Stop'
    try {
        & $Executable -I -B -X utf8 -c $Probe 2>$null | Out-Null
        return $LASTEXITCODE -eq 0
    } catch {
        return $false
    }
}

function Find-BasePython {
    if ($PythonPath) {
        $item = Get-Item -LiteralPath $PythonPath -ErrorAction SilentlyContinue
        if (-not $item -or -not (Test-Python $item.FullName $pythonProbe)) {
            throw "指定的 Python 无法运行，或不是标准 CPython 3.13 x64。请检查 -PythonPath，安装入口 $pythonInstallUrl"
        }
        if (-not (Test-Python $item.FullName 'import tkinter; tkinter.Tcl()')) {
            throw "指定的 Python 缺少 Tcl/Tk。请补装 Tcl/Tk 或选择包含 Tk 的 CPython 3.13 x64。$pythonInstallUrl"
        }
        return $item.FullName
    }

    $candidates = @()
    $launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($launcher) {
        try {
            $registered = & $launcher.Source -0p 2>$null
            if ($LASTEXITCODE -ne 0) { $registered = @() }
        } catch {
            # Windows PowerShell can raise on stderr from an unconfigured launcher.
            $registered = @()
        }
        foreach ($line in $registered) {
            if ($line -match '^\s*-(?:V:)?(?:[^/\s]+/)?3\.13(?:-64)?\s+(?:\*\s+)?(?<exe>.+\.exe)\s*$') {
                $candidates += $Matches.exe.Trim('"')
            }
        }
    }

    foreach ($name in @('python3.13.exe', 'python.exe')) {
        foreach ($command in (Get-Command $name -All -CommandType Application -ErrorAction SilentlyContinue)) {
            if ($command.Source -notlike '*\Microsoft\WindowsApps\*.exe') {
                $candidates += $command.Source
            }
        }
    }
    foreach ($candidate in ($candidates | Select-Object -Unique)) {
        if (Test-Python $candidate ($pythonProbe + '; import tkinter; tkinter.Tcl()')) { return $candidate }
    }
    throw "未找到标准 CPython 3.13 x64。请安装含 Tcl/Tk 的 64 位版本，或用 -PythonPath 指定已安装的 python.exe。$pythonInstallUrl"
}

function Confirm-WebViewRuntime {
    # Also enforced against the runtime actually selected by host/ImageOrderer.cs.
    # https://learn.microsoft.com/en-us/microsoft-edge/webview2/release-notes/sdk/1-0-1823-32
    $minimumVersion = [version]'114.0.1823.32'
    $missingVersion = [version]'0.0.0.0'
    $installedVersion = $missingVersion
    $clientKey = 'Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
    $runtimeKeys = @("HKLM:\SOFTWARE\WOW6432Node\$clientKey", "HKLM:\SOFTWARE\$clientKey", "HKCU:\SOFTWARE\$clientKey")
    foreach ($key in $runtimeKeys) {
        $state = Get-ItemProperty -LiteralPath $key -Name pv -ErrorAction SilentlyContinue
        $version = $null
        if ($state.pv -and [version]::TryParse($state.pv, [ref]$version)) {
            if ($version -ge $minimumVersion) { return }
            if ($version -gt $installedVersion) { $installedVersion = $version }
        }
    }
    if ($installedVersion -gt $missingVersion) {
        throw "Microsoft Edge WebView2 Evergreen Runtime 版本过低（当前 $installedVersion）。请更新至 $minimumVersion 或更高版本后重跑本程序。$webViewInstallUrl"
    }
    throw "未检测到 Microsoft Edge WebView2 Evergreen Runtime。请安装 $minimumVersion 或更高版本后重跑本程序。$webViewInstallUrl"
}

function Invoke-Checked([string]$Executable, [string[]]$Arguments, [string]$FailureMessage) {
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) { throw $FailureMessage }
}

function Confirm-LocalStorage([string]$Path) {
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($item -and (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint))) {
        throw "安装目录需要是独立的普通文件夹。请检查 $Path"
    }
}

try {
    $basePython = Find-BasePython
    Confirm-WebViewRuntime
    $compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
    if (-not (Test-Path -LiteralPath $compiler -PathType Leaf)) {
        throw '缺少 Windows x64 的 .NET Framework C# 编译器。请修复 Windows 的 .NET Framework 后重跑安装。https://dotnet.microsoft.com/download/dotnet-framework'
    }

    $venv = Join-Path $PSScriptRoot '.venv'
    $local = Join-Path $PSScriptRoot '.local'
    $runtime = Join-Path $local 'runtime'
    Confirm-LocalStorage $venv
    Confirm-LocalStorage $local
    Confirm-LocalStorage $runtime
    Confirm-LocalStorage (Join-Path $venv 'Scripts')
    Confirm-LocalStorage (Join-Path $venv 'Lib')
    Confirm-LocalStorage (Join-Path $venv 'Lib\site-packages')
    [void][IO.Directory]::CreateDirectory($local)
    try {
        $installLock = [IO.File]::Open((Join-Path $local 'install.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
    } catch [IO.IOException] {
        throw '无法锁定图序的安装目录。请等待当前安装完成，或检查本目录的写入权限。'
    }

    $venvProbe = $pythonProbe + [Environment]::NewLine + @'
from pathlib import Path
import site, tkinter
tkinter.Tcl()
root = Path(sys.prefix).resolve()
assert sys.prefix != sys.base_prefix and root == Path(sys.executable).resolve().parent.parent
assert all(Path(prefix).resolve() == root for prefix in site.PREFIXES)
'@
    $venvPython = Join-Path $venv 'Scripts\python.exe'
    $venvPythonw = Join-Path $venv 'Scripts\pythonw.exe'
    if (-not (Test-Python $venvPython $venvProbe) -or -not (Test-Python $venvPythonw $venvProbe)) {
        Write-Host '正在创建图序的 Python 环境…'
        Invoke-Checked $basePython @('-I', '-B', '-X', 'utf8', '-m', 'venv', $venv) '创建 Python 环境失败。请检查所在目录的写入权限和 Python 的 venv 组件。'
    }
    if (-not (Test-Python $venvPython $venvProbe) -or -not (Test-Python $venvPythonw $venvProbe)) {
        throw '图序的 .venv 未能通过解释器、Tcl/Tk 或项目环境隔离校验。请检查 CPython 3.13 x64 及项目目录，再重新安装图序。'
    }

    $dependencies = @'
from importlib.metadata import distribution
from pathlib import Path
import sys, et_xmlfile, openpyxl
from PIL import Image
root = Path(sys.prefix).resolve()
for name, version, module in (('Pillow', '13.0.0', Image), ('openpyxl', '3.1.5', openpyxl), ('et-xmlfile', '2.0.0', et_xmlfile)):
    package = distribution(name)
    assert package.version == version
    assert Path(package.locate_file('')).resolve().is_relative_to(root)
    assert Path(module.__file__).resolve().is_relative_to(root)
'@
    if (-not (Test-Python $venvPython $dependencies)) {
        Write-Host '正在安装并验证图序的 Python 依赖…'
        $requirements = Join-Path $PSScriptRoot 'requirements.txt'
        $pipArguments = @('-I', '-B', '-X', 'utf8', '-m', 'pip', '--isolated', '--disable-pip-version-check', '--no-input', '--no-cache-dir', '--require-virtualenv',
                          'install', '--no-index', '--no-deps', '--force-reinstall', '--require-hashes', '-r', $requirements)
        Invoke-Checked $venvPython $pipArguments '安装 Python 依赖失败。请检查能否访问官方 PyPI 文件站点，然后重跑本程序。'
        if (-not (Test-Python $venvPython $dependencies)) {
            throw 'Python 依赖校验未通过。请检查安装日志后重跑本程序。'
        }
    }

    Write-Host '正在准备 WebView2 桌面窗口…'
    $builder = Join-Path $PSScriptRoot 'host\build.py'
    Invoke-Checked $venvPython @('-I', '-B', '-X', 'utf8', $builder, '--fetch') 'WebView2 窗口准备失败。请检查上面的构建错误后重跑本程序。'
    Write-Host '图序安装完成。请双击「启动图序.cmd」。'
} catch {
    Write-Host ("图序安装失败。" + $_.Exception.Message) -ForegroundColor Red
    $exitCode = 1
} finally {
    if ($installLock) { $installLock.Dispose() }
}

if (-not $NonInteractive -and -not [Console]::IsInputRedirected) {
    [void](Read-Host '按 Enter 关闭')
}
exit $exitCode
