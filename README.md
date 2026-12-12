# 图序 3.4.9 独立版

在 Windows 上整理商品图片，按款号、颜色和槽位生成 ASIN 图片或 ZIP。桌面排好的草稿也可以交给 Codex 继续处理。

3.4.9 会拦截过期草稿和并行目录写入，出包前复核补图及临时映射是否属于当前款号。已生成的 ZIP 保留独立成果链接。升级前先退出旧版，重开后从最近任务继续原草稿。

## 初次安装

1. 在 GitHub 私有仓库发布后，用有访问权限的账号克隆 `image-orderer`，或下载源码 ZIP 并完整解压到可写目录。已有完整项目文件夹时，直接从第 2 步开始。
2. 准备 Windows x64、标准 CPython 3.13 x64（安装时包含 Tcl/Tk）、WebView2 Evergreen Runtime 114.0.1823.32 或更高版本，以及 Windows .NET Framework x64 C# 编译器。缺项时，安装入口会给出具体提示。 [Python Windows 下载](https://www.python.org/downloads/windows/) · [WebView2 下载](https://developer.microsoft.com/microsoft-edge/webview2/) · [.NET Framework 说明](https://learn.microsoft.com/dotnet/framework/install/on-windows-11)
3. 联网运行 [安装图序.cmd](安装图序.cmd)。安装程序会在项目内创建 `.venv`、安装固定的 Python 依赖，下载并校验固定版本的 WebView2 SDK，再编译桌面窗口。安装可重跑。
4. 双击 [启动图序.cmd](启动图序.cmd)。日常启动使用本地环境和缓存，图序界面通过本机服务运行。搬动项目之前，先保存草稿并在图序窗口内点击「退出」。项目换目录或环境失效时，在新位置重新运行安装。若复制后的项目提示后台登记属于另一工作区，请按提示核对原后台，并移开新项目中的登记文件。

已安装多套 Python 时，可在 PowerShell 用 `-PythonPath` 指定 CPython 3.13 x64。

```powershell
& '.\安装图序.cmd' -PythonPath 'C:\Python313\python.exe'
```

## 从排图到 ZIP

1. 在图序点「更新商品报告」，导入本机的 TXT、TSV、CSV 或 XLSX，先确认 SKU 和子 ASIN 列。
2. 将商品文件夹拖进首页，按颜色排 MAIN 和 PT01–PT08。只拖入几张图时，任务范围就是这些文件。已有任务中再次拖入本目录时可补充新增图片，拖入外部目录时先确认复制预览。
3. 只想生成成品时用「按位置生成」。需要按槽位改名、归档额外图片时用「整理并生成」。确认后可以在底栏打开输出目录。
4. 点「结束本次」保存草稿。换电脑时重新导入自己的报告并开始新任务，原任务的文件校验依赖旧电脑的路径和文件身份。

## 交给 Codex

在 Codex 里打开本项目目录，使用 [amazon-image-zip](.agents/skills/amazon-image-zip/SKILL.md) Skill。把「最近任务」中的款号或任务 ID 以及想生成的颜色、槽位告诉 Codex。先保存桌面草稿，等 CLI 执行结束后再编辑同一任务。

下面的例子只为红色主图生成 ZIP。先创建输出目录，再查看任务和预览。

```powershell
& '.\图序CLI.cmd' status
& '.\图序CLI.cmd' slot-preview --session '<任务ID>' --color Red --slot MAIN --action package --output-root '<输出目录>'
```

检查预览的颜色、槽位和输出目录，确认后再运行生成命令。

```powershell
& '.\图序CLI.cmd' slot-run --preview-id '<预览返回的 preview_id>'
```

预览、生成和撤销的完整命令见 [项目 Skill](.agents/skills/amazon-image-zip/SKILL.md)。

## 本地目录与验收

桌面与 CLI 共用 `.local/workspace`，桌面服务、SDK 和窗口缓存位于 `.local/runtime`。Git 收录程序、启动脚本、依赖清单、说明和合成测试。运行环境、商品报告、原图、任务记录和成品保存在本机。

不同 Windows 账户若在同一台电脑处理同一份原图，改名、整理和向原图目录补图前会核对 `ProgramData` 中的图序登记。登记只保存目录与操作的散列标识。批次中断后，请回到发起操作的账户和工作区恢复。若有升级前留下的中断，也请先在当时的账户恢复，再让其他账户继续修改这份原图。

用旧版 `page --output` 自定义排图网页位置时，可以保存到项目外。在项目内请保存到 `.local`，或使用以 `.image-orderer.html` 结尾的名称。生成页包含本机商品映射，这两种位置或名称都由项目的 Git 忽略规则覆盖。

草稿导出和 `serve --runtime` 登记也可以保存到项目外。在项目内，请保存到 `.local`，或分别使用 `.image-orderer-draft.json` 和 `.image-orderer-runtime.json` 后缀。服务登记包含本机访问令牌。

从本项目根目录运行合成验收。脚本使用带中文和空格的临时目录，测试初始化、Windows 拖放、草稿交接和 ZIP 的字节校验。

```powershell
& '.\.venv\Scripts\python.exe' -X utf8 tests\smoke.py
```

如果想先手动试一遍，用同一脚本加 `--demo` 生成合成商品报告和图片，按输出路径导入和拖入。

```powershell
& '.\.venv\Scripts\python.exe' -X utf8 tests\smoke.py --demo
```

独立项目整理自图序 3.4.0 基线 `346f8e0`。[版本来源与依赖](provenance.json)
