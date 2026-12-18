# 维护图序

桌面和 CLI 共用同一个本机工作区。一次排图对应一个 `session_id`，一次预览对应一个 `preview_id`，执行后用 `task_id` 查批次。修改规则时先确认改动会影响哪一步，以及旧任务继续、重试或撤销时应采用什么规则。

## 改一条规则，从哪里开始

当前桌面入口是 `app/scripts/launch_v34.py`，CLI 入口是 `app/scripts/workflow_v34.py`。文件名中的 `v3`、`v31` 至 `v34` 表示代码分层的历史来源，当前版本仍会继承和调用其中的实现。修改前先沿调用关系确认共享范围。

| 改动 | 先看 `app/scripts/` 下的实现 | 对应回归测试 |
| --- | --- | --- |
| SKU、颜色、ASIN 归属与报告解析 | `image_zip.py` 解析 SKU、识别短前缀歧义和读取映射，`catalog_data.py`、`catalog_v31.py` 处理报告。普通生成与按位置生成共用 `output_mapping.selected_asins` | `test_report_mapping.py`、`test_mapping_ownership.py` |
| 打开文件夹、恢复空位、按文件名重排 | `session_v3.assign_opening_slots` 负责排位，`session_v33.py` 恢复历史颜色，`reorder_review.py` 比较保存前的实际结果。`drops_v34.py` 处理续做与补图 | `test_reorder_review.py`、`test_drop_recovery.py` |
| 颜色范围、清单与只选部分图片 | `scope_v32.py`、`session_v32.py`、`session_v34.py`。区分草稿范围、本次指定范围、按位置生成的独立选择 | `test_color_scope_stability.py`、`test_cli_contract.py` |
| 整理并生成、只按位置生成 | `plan_v32.prepare`、`export_v33.py`、`pipeline_v34.py`。共享校验放在两条路径都调用的模块 | `test_confirmed_previews.py`、`test_slot_publication.py` |
| ZIP 数量和字节上限 | `image_zip.MAX_FILES`、`image_zip.MAX_BYTES`、`split_entries`。`archive_stage.py` 还要计入每张图片的 ZIP 数据描述符 | `test_ordinary_recovery.py`、`test_retained_output_guards.py` |
| 原图更名、补图、合并、恢复 | `preparation_v33.py`、`drops_v34.py`、`pipeline_v3.py`、`task_journal.py` | `test_file_workflow_repairs.py`、`test_merge_provenance.py`、`test_retry_compat.py` |
| CLI 参数、批次查询与桌面接口 | `workflow.py`、`workflow_v33.py`、`workflow_v34.py`、`local_app_v34.py` | `test_cli_contract.py`、`test_batch_discovery.py`、`test_root_delivery.py` |

桌面布局和交互在 `app/assets/`。`image-orderer-v34.html` 列出实际加载顺序，`order-model-v32.js` 处理排图交互。确认窗口应使用服务端预览的槽位、映射和数量，避免在页面再推算一次。修改后跑 `test_*.cjs` 和 Windows 桌面验收。

## 怎样避免改到已有任务

1. 先写能复现问题的小例子，再加一个应该保持不变的对照。例如修改红色主图规则时，同时断言蓝色图片的名字、位置和字节都没变。
2. 新增或修改映射规则时，同时验证 JSON、XLSX、普通生成、按位置生成。测试正确值、冲突值、未收录值和范围外的无关冲突。覆盖先预览再改动文件、失败后重试和检查成品后再打包。
3. 预览期间保存用户实际确认的范围和来源。执行前复查身份、内容、修订号和目标。若修改使旧预览无法安全复用，检查 `output_mapping.OUTPUT_PREVIEW_REVISION` 及旧批次校验。程序版本、预览修订和清单 `format_version` 分别管理。若改动直接影响清洗结果，检查 `catalog_data.CLEANER_SCHEMA`。若还影响增量合并，检查 `INCREMENTAL_SCHEMA`。这两个值参与报告版本计算，保留旧快照，避免覆盖历史记录。
4. 修改文件操作还要测试进程中断、后续恢复、目标被占用和重复执行。同一份原图的并发写入要使用现有锁和批次记录。撤销命名后，已发布的成品仍应能核验。
5. 升级时同步 `session_v34.VERSION`、`provenance.json`、窗口标题、帮助、[使用指南](docs/usage.md)和项目 Skill。保留已支持的旧批次版本，检查跨版本继续任务和「结束本次」。`test_project_contract.py` 会核对应用版本和 Git 忽略规则。

## 在本地验收

从项目根目录运行。使用 [安装图序.cmd](安装图序.cmd) 创建独立 Python 环境。开发检查另需 Git 和含 `node:test` 的 Node.js。以下命令只用合成资料和临时目录。

```powershell
# 高频检查，覆盖入口、映射、重排和全部 JavaScript 测试
& '.\.venv\Scripts\python.exe' -B -X utf8 tests\verify.py --quick

# 全量 Python 和 JavaScript，另在中文空格路径内重新安装两次并实测桌面、CLI 与 ZIP
& '.\.venv\Scripts\python.exe' -B -X utf8 tests\verify.py --smoke

# 已准备历史版本时，要求 Python 用例无跳过，逐项显示结果
& '.\.venv\Scripts\python.exe' -B -X utf8 tests\verify.py --strict --smoke -v
```

`--smoke` 需要能安装固定依赖和启动独立的 Windows WebView2 窗口。只跑全量逻辑测试时省略此参数。脚本对当前源码进行检查，测试过程不会使用桌面已有的报告和任务。

少量兼容测试需要单独准备旧版程序，缺少时会列出跳过原因。将 `IMAGE_ORDERER_310_SCRIPTS`、`IMAGE_ORDERER_LEGACY_SCRIPTS`、`IMAGE_ORDERER_348_SCRIPTS` 分别指向保留的 3.1.0、3.3.1、3.4.8 的 `scripts` 目录。`IMAGE_ORDERER_310_PYTHON` 指向运行 3.1.0 的 Python 3.11 解释器。部分文件身份测试需要本机文件系统和账户支持创建链接。

## 准备分享源码

- 用 `git status --short`、`git diff --cached --stat`、`git diff --cached --check` 和 `git diff --cached` 核对本次变更。检查要发布的历史中是否有个人路径、访问令牌、报告、截图或真实商品图片。
- 保持 `.local/`、`.venv/`、业务文件和导出物在本机。下载的清单与查看备份含有本机路径。默认名称有 Git 忽略规则保护，手工改名后的副本请放在项目外。忽略规则不会移除已有提交。
- 从一份干净的源码副本运行安装与回归。公开仓库前由项目所有者决定许可证，核对引入的代码、依赖和素材是否适合随源码分发。
