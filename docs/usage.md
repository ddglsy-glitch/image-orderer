# 图序 3.6.0 使用指南

在 Windows 上整理商品图片，按款号、颜色和槽位生成 ASIN 图片或 ZIP。桌面排好的草稿也可以交给 Codex 继续处理。

从首页使用「清算图包」，可按款号为父体和全部子体生成白图，也可指定 ASIN。每个 ASIN 生成主图和八张附图。图序只处理本机文件，上传由你完成。

升级前请保存草稿并退出旧版。在同一项目目录更新代码，保留本机 `.local` 并重新运行安装。第一次打开 3.6 会读取 3.5 或 3.4 的上次任务记录。已经点过「结束本次」的任务可从「最近任务」继续。旧版尚未执行的成品建议重新预览，已完成的批次仍可查询。

## 初次安装

1. 将完整源码克隆或解压到本机可写目录。已有项目文件夹时，直接从第 2 步开始。
2. 准备 Windows x64、标准 CPython 3.13 x64（安装时包含 Tcl/Tk）、WebView2 Evergreen Runtime 114.0.1823.32 或更高版本，以及 Windows .NET Framework x64 C# 编译器。缺项时，安装入口会给出具体提示。 [Python Windows 下载](https://www.python.org/downloads/windows/) · [WebView2 下载](https://developer.microsoft.com/microsoft-edge/webview2/) · [.NET Framework 说明](https://learn.microsoft.com/dotnet/framework/install/on-windows-11)
3. 联网运行 [安装图序.cmd](../安装图序.cmd)。安装程序会在项目内创建 `.venv`、安装固定的 Python 依赖，下载并校验固定版本的 WebView2 SDK，再编译桌面窗口。安装可重跑。
4. 双击 [启动图序.cmd](../启动图序.cmd)。日常启动使用本地环境和缓存，图序界面通过本机服务运行。搬动项目之前，先保存草稿并在图序窗口内点击「退出」。项目换目录或环境失效时，在新位置重新运行安装。若复制后的项目提示后台登记属于另一工作区，请按提示核对原后台，并移开新项目中的登记文件。

已安装多套 Python 时，可在 PowerShell 用 `-PythonPath` 指定 CPython 3.13 x64。

```powershell
& '.\安装图序.cmd' -PythonPath 'C:\Python313\python.exe'
```

## 从排图到 ZIP

1. 在图序点「更新商品报告」，导入本机的 TXT、TSV、CSV 或 XLSX，先确认 SKU 和子 ASIN 列。
2. 将商品文件夹拖进首页，按颜色排 MAIN 和 PT01–PT08。只拖入几张图时，任务范围就是这些文件。再次打开同一目录，选「继续上次排图」可以保留空位、手工顺序和颜色范围。重新按文件名排会连续填格并新建任务，可能把附图变成主图。请先核对差异。任务中再拖入本目录可补图，拖入外部目录时先确认复制预览。
3. 用「按位置生成」只输出成品。它每次默认选 MAIN 和全部有图颜色，主界面只勾了部分颜色时，可在弹窗切换到主界面的范围。需要按槽位改名、归档额外图片时用「整理并生成」。确认前核对输出目录、颜色、图片和 ASIN。
4. 点「结束本次」保存草稿。换电脑时重新导入自己的报告并开始新任务，原任务的文件校验依赖旧电脑的路径和文件身份。

## 清算图包

1. 在首页点「清算图包」。按款号会从当前商品报告查找与款号同名的父 SKU 对应的 ASIN，以及该款全部子 ASIN。也可直接指定父或子 ASIN。支持从 Excel 粘贴，多项可以用换行、空格、制表符或中英文逗号分隔。
2. 图序自带 1244 × 1610 纯白 JPEG，安装后即可使用。如项目内已有 `.local/templates/amazon_white_1244x1610_v02.jpg`，则优先使用该本机模板。可选择或拖入 JPG、JPEG、PNG、BMP 来替换本次图片，下次打开会恢复默认模板。
3. 预览后核对款号、父子 ASIN、图片和输出目录。确认生成后，每个 ASIN 固定输出 MAIN、PT01–PT08，多个款默认合并打包并按项目 ZIP 上限自动拆包。

```powershell
& '.\图序CLI.cmd' liquidation-preview --product 'A1001' --product 'A1002' --output-root '<输出目录>'
& '.\图序CLI.cmd' liquidation-preview --asin 'B0ABC12345, B0DEF67890' --template '<自定义图片>'
& '.\图序CLI.cmd' liquidation-run --preview-id '<核对通过的 preview_id>'
```

## 交给 Codex

在 Codex 里打开本项目目录，使用 [amazon-image-zip](../.agents/skills/amazon-image-zip/SKILL.md) Skill。把「最近任务」中的款号或任务 ID 以及想生成的颜色、槽位告诉 Codex。先保存桌面草稿，等 CLI 执行结束后再编辑同一任务。

下面的例子只为红色主图生成 ZIP。先创建输出目录，再查看任务和预览。

```powershell
& '.\图序CLI.cmd' status
& '.\图序CLI.cmd' slot-preview --session '<任务ID>' --color Red --slot MAIN --action package --output-root '<输出目录>'
```

检查预览的颜色、槽位和输出目录，确认后再运行生成命令。

```powershell
& '.\图序CLI.cmd' slot-run --preview-id '<预览返回的 preview_id>'
```

用 `status --task '<批次ID>'` 可以直接查询某一批的结果和文件位置，选填 `--session '<任务ID>'` 核对归属。草稿的 `session_id` 与每次执行产生的 `task_id` 用途不同。

要继续整目录草稿，用 `open --root '<原图目录>' --resume`。直接 `open --root '<原图目录>'` 会尝试按文件名新建排图。如果返回 `needs-confirmation`（退出码 2），原草稿仍保留。核对 `reorder_review` 中的主图、附图和颜色范围。`changed_files` 标明同名图片的内容或身份是否已变，`missing_files` 列出原先已入槽、本次未读到的图片。确定要重排才在原命令追加 `--confirm-reorder '<review_id>'`。选图任务请按原 `session_id` 续做。

临时 JSON 或 XLSX 映射会核对本批 ASIN 与草稿绑定报告的款号和颜色。已知归属冲突时停止。报告尚未收录的 ASIN 会在预览的 `new_asins` 中列出，请逐项确认。临时映射不会更新报告。

预览、生成和撤销的完整命令见 [项目 Skill](../.agents/skills/amazon-image-zip/SKILL.md)。

## 本地目录与验收

桌面与 CLI 共用 `.local/workspace`，桌面服务、SDK 和窗口缓存位于 `.local/runtime`。Git 收录程序、启动脚本、依赖清单、说明、合成白图和合成测试。运行环境、商品报告、原图、本机模板、任务记录和成品保存在本机。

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

开发时可以从[维护与回归指南](../CONTRIBUTING.md)查找规则的实现位置、运行快速检查或完整验收。源码整理自图序 3.4.0 基线 `346f8e0`，详见[版本来源与依赖](../provenance.json)。

## 许可证

图序源码采用 [MIT 许可证](../LICENSE)。安装程序单独下载的 Pillow、openpyxl、et-xmlfile 和 Microsoft WebView2 SDK 各自沿用原许可证。
