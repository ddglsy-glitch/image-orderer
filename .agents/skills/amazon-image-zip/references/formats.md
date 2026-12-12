## 3.2.1 侧栏追加与列表顺序

清单继续沿用全量第3版、局部第4版，不增加接口或必填字段。`files` 数组顺序和保存接口的 `layout` 列表顺序用于恢复额外区显示；逐图身份、颜色和明确槽位字段含义不变。3.2.1保存时保留列表顺序，局部模式同时拒绝重排未选颜色。旧草稿按原数组顺序恢复。

拖到左侧颜色：追加位置为该色最大已占数字+1，不填内部空位；最大数字为9或不能预览时进入该色额外区末尾，同色放回不改变位置。仅修改布局，整理/改名/ASIN输出继续现有预览与事务流程。3.2.0批次继续使用3.2的重试和轻量命名撤销语义，不转交旧版全量撤销。

# 标记清单、目录与改名记录

## 3.2 范围与第4版局部清单

会话、预览、批次和清单共用 `scope: {"mode":"all","colors":[]}` 或 `{"mode":"colors","colors":["Red","Blue"]}`。颜色按当前文件分组解析，歧义或未知名称报错。新任务和旧清单缺省为all；局部草稿允许空选择，执行必须非空。改变范围增修订号并使旧预览失效。

局部草稿/确认单使用 `format_version: 4`，全部模式保持3；`tool_version` 记录实际程序版本。第3、4、6版清单的每张图都需要 `color` 和 `position` 字段。未定颜色或未入槽用显式 `null` 表达，不能靠省略字段清空。保留完整files，groups和extra_files仅含范围内图片，`untouched_files`列出未选ID。新版读1–4版，旧入口拒绝4版；禁止将局部范围塞入第3版清单。`/api/save`接受scope，`/api/preview`可传本批scope，确认导出使用预览范围。普通 CLI 重复 `--color` 或使用 `--all-colors` 可覆盖本批范围，批次保存实际范围，草稿仍保留原先选择。

局部文件计划desired、summary、entries只含本次涉及的文件；`processed_ids`、`untouched_ids`、`handled_colors`、`untouched_colors`明确记录边界。未选颜色不改名、不移动额外图、不改布局、不输出。内部打包仍用第2版完整目录清单：所选入槽图进入groups，原目录中其余图片进入untouched，避免残缺清单失去完整性检查。

固定批次scope参与输出签名，重试不使用页面后来选择的范围。后续成品打包的allowed_asins仍限原批所选颜色。命名撤销仅操作本批改名条目，中断恢复合并保留范围外当前布局。3.0/3.1历史批次由原版本规则处理；不批量迁移。

## 3.0 当前格式与本机状态

`format: glassbox-image-order`，`format_version: 3`，`tool_version: 3.0.0`。`kind` 为 `draft` / `confirmed`，仅确认清单可执行。确认导出额外包含预览的 `action`（package/organize）、`operation`（organize/rename-only），高级替换含 `rename_targets`（id/name）。

- `task_id`：32位小写十六进制会话ID；`source_root`：选择目录得到的完整路径；`revision`：导出时状态版本。根目录和任务已记录，Codex无需另问路径。
- `catalog_version`：固定16位数据版本；`product`：完整款号。
- `files`：全体图片，逐项 `id`、当前完整 `source_path`、`origin_relative`、`file_id`（设备/文件身份）、`size`、`sha256`、`color`、`position`、`supported`、`preview_error`。`position` 为1–9或null；MAIN=1，PT08=9，null是额外图，不参与改名/ZIP。SHA-256为小写64位。
- `groups`：颜色label、入槽文件ID `files`，及ID→MAIN/PT01–PT08的 `slots`。槽位来自明确position，不按数组顺序重新编号。
- `extra_files`：额外图ID；归属颜色保留在files。`archive_roots` 登记本任务已产生的备用批次目录；`extra_policy` 固定archive-to-parent。`ui` 保存模式、显示、当前颜色、新增颜色，导入不会重填空位。

会话在workspace `sessions-v3/<ID>/session.json`，包含root、完整files、archive_roots、history和last_job。文件作用范围由原目录和已登记备用目录决定，浏览器请求不能传入任意读写路径。通过专用窗口选择、粘贴目录或拖入图片可注册新任务；所有修改请求校验Host、Origin和会话令牌，响应不允许跨域，本地服务只监听127.0.0.1。不提供命令执行、任意路径下载、账号或后台接口。

预览在 `previews-v3/<ID>.json`；执行在 `tasks/v3-<24位批次ID>/`。额外图实际目录为 `<root.parent>/<root.name>-未选用图片/<批次ID>/`，保留相对父目录及当前原名；同任务已有备用图若仍未选，留原备用批次。选回入槽后恢复到原图目录。每次整理创建独立批次，不覆盖旧输出。

`organize-record.json` 格式glassbox-organize-record、format_version3，entries含id/old/new/temporary/file_id/size/sha256，先写意图再执行同卷两阶段改名与移动。`file-changes.csv` 为可读对照。整理成功保存order-after-organize-v3，失败回滚；needs-recovery允许按记录定位old/temporary/new恢复，不遍历搜索历史图片。中断进程状态可从最近任务查看；整理已完成则允许只重试ZIP。撤销前检查原件变化和占用，按最近批次顺序执行，ZIP历史保留。

打包通过内部format_version2适配单调用既有引擎（仅入槽图片、明确slots），不影响外部format3或旧引擎兼容性。ZIP采用STORE、最多1000张、严格小于900,000,000字节，写前预估写后核验；内容逐图SHA-256与原件一致。格式JPG/JPEG/PNG/BMP，其他已识别图片显式进入额外区；文件头异常也会标为无法预览，不自动转换格式。

旧清单导入核对目录名/文件清单/大小/哈希，以旧明确slots为准；没有slots的旧order按顺序映射。九格流程直接执行含 PT09 及以上的旧确认单时停止。恢复为草稿时保留九格内的空位，把超出九格的图片按清单顺序放到额外区并提示核对。

## 2.0 兼容格式

网页版本 2.0.0，`format: glassbox-image-order`、`format_version: 2`，路径相对原图根目录，统一 `/`。`files` 是目录内全部图片的大小、SHA-256、源路径；`groups` 只包含实际标记过的颜色，每组 `order` 列出源路径、`slots` 明确逐图位置，`untouched` 列出未标记图，`unmarked_policy` 必须为 `keep`。图片在这些范围中必须恰好出现一次。

```json
{
  "format":"glassbox-image-order","format_version":2,"tool_version":"2.0.0",
  "kind":"confirmed","operation":"order-and-rename","folder_name":"原图目录名",
  "product":"DEMO100","catalog_version":"<16位数据版本>",
  "files":[{"path":"Apricot (2).jpg","size":12345,"sha256":"<64位小写SHA256>","source_number":null}],
  "groups":[{"id":"g0","label":"Apricot","order":["Apricot (2).jpg"],"excluded":[],"slots":{"Apricot (2).jpg":"PT03"},"confirmed":true,"confirmed_at":"<ISO时间>"}],
  "unmarked_policy":"keep","untouched":[],
  "renames":[{"source":"Apricot (2).jpg","target":"Apricot-4.jpg","color":"Apricot","slot":"PT03"}]
}
```

同一颜色 MAIN/PT 位置不重复，不同颜色允许相同位置。`MAIN=1`、`PT03=4`，本地改名固定为数字，与页面显示模式无关。普通点击顺序递增，固定位置不填补未指定槽位。后端 ZIP 直接使用组内 `slots`，不能按数组序号压缩掉 PT 空位。

`operation: rename-only` 用于高级替换，只执行 `renames` 指定的同目录文件名修改，不猜图片位置；`kind: draft` 永远不能执行。`catalog_snapshot` 保存当前商品颜色快照，`ui` 用于草稿恢复；打包以本地固定版本的目录数据为准，不把任意 HTML 数据当作后台事实。

商品目录位于 workspace 的 `catalogs/<版本>/catalog.json`：`records` 为清洗明细，`products` 为款号→颜色→ASIN，`sku_lookup` 支持完整 SKU，`issues` 保留未解析/冲突，`source` 记录来源路径、SHA-256、导入时间和全量/增量模式。附有 `sku-asin.csv`、`changes.json`、`issues.json`；原始商品标题等无关数据不复制。默认全量，只有明确增量才用 `--incremental`。

每次改名任务保存 `input-order.json`、`rename-record.json`、`rename-map.csv`、`order-after-rename.json`、`task.json`。记录逐图 old/new/temporary、字节数、SHA-256、文件身份，用于近期按批撤销；`undo` 输出 `order-restored.json`。记录不是图片备份，外部删改不尝试猜测恢复。

`workflow.py package` 会把 ZIP 实际路径和各包数量写入 `task.json`，ZIP 所在目录还有 `order.json`、`mapping.json`、`plan.json`、`report.json`，这些不放入 ZIP。高级替换保留扩展名，包括原大小写；ZIP 扩展名按格式转小写。

## 3.1 增量字段与成品阶段

清单继续为 `format_version: 3`、`tool_version: 3.1.0`。新增 `content_revision` 和 `ui.drag_behavior: insert|swap`；旧单缺失使用 insert，导入不自动补空格。`action: images|package|organize` 和 `output_root` 记录确认的输出方式与目录。原 `revision` 负责页面并发，内容签名只包含文件身份/路径/槽位、款号和数据版本；纯界面保存不阻止输出重试。

`preferences-v31.json` 的 output_root 是下次生成的默认目录；已确认计划的 output_root/delivery_root 不随设置改变。每批目录 `<款号>_<v3-批次ID>/` 下可有 `ASIN图片/`（只含图片）和 ZIP。元数据在内部 `tasks/v3-*/`：`asin-output-plan.json`、`images-generated.json`、`pack-<确认ID>.json`、`task.json`。

任务沿用 organized/packaged/package-failed，新增 images-ready、review-pack-failed。`images_dir`、`allowed_asins`、`generated_inventory` 登记可检查成品；`zip_files` 登记最近一次 ZIP，旧 ZIP 仍在原目录。后续打包比对当前文件夹的 ASIN、槽位、大小和哈希，再逐图写入复核。`export_signature` 固定整理成功后的输入身份，失败重试不重复整理；成品副本独立于页面布局。

3.1 命名撤销记录 `name-undo-v31.json`，只恢复当前目录内原文件名；备用目录和现布局不回滚。`naming_undo_status: undone` 与成品状态分开，下载仍可用。旧3.0批次按旧撤销语义处理。

报告选择先存 `report-previews-v31/`；确认后原子更新 catalog-current。快照记录 `cleaner_schema: 4`、source.selection（工作表与0起始列索引）。版本由原报告 SHA-256、清洗版本、工作表及列选择决定。问题和完整差异单独保存。父 ASIN 表头不能选为子 ASIN；全无可用映射不激活。

## 1.0 兼容格式（旧版）

离线网页版本 1.0.0，排序单格式版本 1。所有源路径均相对原图片根目录，使用 `/`；不得使用绝对路径、上级目录或反斜杠。网页不获取绝对目录，交接时用户另给原图目录路径。

## 排序单

```json
{
  "format": "glassbox-image-order",
  "format_version": 1,
  "tool_version": "1.0.0",
  "kind": "confirmed",
  "folder_name": "示例图包",
  "exported_at": "2026-11-05T00:00:00Z",
  "files": [
    {"path":"Red-1.jpg","size":12345,"sha256":"<64位小写SHA256>","source_number":1},
    {"path":"Red-2.png","size":12345,"sha256":"<64位小写SHA256>","source_number":2}
  ],
  "groups": [
    {"id":"g1","label":"Red","parent":"","order":["Red-2.png","Red-1.jpg"],"excluded":[],"confirmed":true,"confirmed_at":"2026-11-05T00:00:00Z"}
  ],
  "unassigned": []
}
```

`files` 包括本次目录中的全部图片候选；每张图必须在某组的 `order` 或 `excluded` 恰好出现一次。不能遗漏源图，也不能同时选中和排除。其他格式图片同样列入清单，必须先处理或明确排除；可打包格式为 JPG/JPEG/PNG/BMP。普通非图片文件忽略。

`kind: draft` 不可打包；额外 `membership` 对象记录相对路径到分组 ID（未分组为 null），保存尚未编号图片的归属。恢复时文件清单、大小和哈希必须全部一致。嵌套目录会按父目录分别分组；同名颜色跨目录不能直接导出确认单，应一次处理一个款号或手动调整分组。

网页数字为目标位置，源编号始终不变。整套预览依次标 MAIN、PT01……PT99；不是原文件编号。网页不判断哪张图片更适合主图。

## ASIN 映射

```json
{"Red":["B012345678","B087654321"],"Lightgrey":["B012345679"]}
```

也接受一个颜色对应单个 ASIN 字符串。ASIN 去首尾空白、转大写，验证十位字母数字。同色重复 ASIN 去重；不同颜色使用同一 ASIN 则停止。Excel 支持 ASIN 和 SKU 或 MSKU，表头不区分大小写；公式按缓存值读，缺失缓存视为空值，不运行 Excel。

Excel SKU 使用常用形式：`款号-颜色-尺码`，兼容颜色前的短变体代码。`--spu` 必须与前缀完整匹配且后跟 `-`、`_`、空格或 `#`；例如 DEMO100 不会匹配 DEMO1000。特殊 SKU 格式解析结果不符合用户意图时，改用明确的颜色到 ASIN JSON，不猜测。仅请求的颜色会进入图包；其他颜色不展开。

## 指定槽位与仅附图

```json
{"Red":{"Red-2.png":"PT03","Red-1.jpg":"PT05"}}
```

`--slots` 必须覆盖所有选中颜色及选中图片，不能含未选图。仅附图任务使用 `--mode aux --slots <文件>`，禁止 MAIN；整套允许 `--slots` 指定 MAIN/PT01–PT99。重复目标槽位跨扩展名也会拒绝。

默认 `--numbering sequential` 将网页顺序连续映射到 MAIN/PT。可选 `--numbering source-minus-one` 使用记录中的原编号：1→MAIN，n→PT(n−1)，用于用户明确要求的旧版对应模式；不依据用户排序重排编号。`--slots` 存在时优先。

## 输出与验收范围

`check` 只读并输出预计文件与包数；`build` 在 `--output` 下创建唯一任务目录，保存排序单、映射、计划、报告及 `images-001.zip` 等。默认最多 1000 张且小于 900 MB（十进制）；命令可指定更低的 `--max-files`、`--max-bytes` 用于任务限制或测试。ZIP 使用 STORE，保持图片字节，体积在写入前预估、写入后复核。

哈希验证说明文件与排序单一致，不代表图片符合平台尺寸、画质或内容规则。不自动转格式、不压缩图片、不执行上传。

## 3.3 文件夹准备与第5版确认清单

详见 [v33.md](v33.md)。普通整理仍使用第3／4版；第5版固定 `operation: export-only`，只生成指定颜色和槽位。旧版本必须拒绝，不允许降级。

## 3.4 只选部分原图

从首页拖入同一文件夹中的部分图片，会建立独立的选图任务。该任务的普通草稿及整理确认单使用第6版，记录明确的图片成员。Codex 使用 `图序CLI.cmd` 和本机原任务继续；清单中的目录仅用于定位，不能用整目录扫描替代选图范围。目录里其他图片即使名称相似也不会参与，目标名被它们占用时须先处理冲突。按位置只输出成品继续使用第5版。
