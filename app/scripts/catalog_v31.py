"""Explicit report-field selection and staged, atomic catalog activation."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from itertools import chain
from pathlib import Path

import catalog_data as base
import task_journal
from image_zip import REPORT_EXT, InputError, load_json, require, sha256
from rename_files import durable_json


def _require_workbook_sheet(source, sheet):
    require(sheet is None or source.suffix.lower() == '.xlsx',
            '文本报告不支持指定工作表。请取消工作表选择，再重新预览。')


def _verify_legacy_preview(saved, source):
    public = saved['public']
    try:
        base.require_child_asin_header(public['headers'], public['asin_column'])
    except InputError as exc:
        raise InputError('旧报告预览的子 ASIN 列无法核验，请重新预览并选择对应列') from exc
    try:
        with base.open_report_rows(source, public.get('sheet')) as (rows, _):
            headers = base.report_header(rows)
            records, issues = base.clean_selected_rows(headers, rows, public['sku_column'], public['asin_column'])
    except InputError as exc:
        raise InputError('旧报告预览无法用当前解析规则核验，请重新预览') from exc

    fields = ('seller_sku', 'asin', 'spu', 'color', 'color_key', 'source_row', 'usable')
    data = saved['data']
    previous = [{key: row.get(key) for key in fields} for row in data['records']]
    previous_index = {**data, 'all_colors': base.comparable_color_index(data['all_colors'])}
    require(records == previous and issues == data['issues']
            and all(previous_index[key] == value for key, value in base.build_index(records).items()),
            '旧报告预览的 SKU、尺码或颜色解析已变化，请重新预览并确认实际映射')


class Reports:
    def __init__(self, sessions):
        self.sessions = sessions
        self.workspace = sessions.workspace
        self.staging = self.workspace / "report-previews-v31"

    def preview(self, source, *, sheet=None, sku_column=None, asin_column=None):
        source = Path(str(source).strip().strip('"')).resolve()
        require(source.is_file() and source.suffix.lower() in REPORT_EXT, "请选择 TXT、TSV、CSV 或 XLSX 商品报告")
        _require_workbook_sheet(source, sheet)
        source_hash = sha256(source)
        with base.open_report_rows(source, sheet) as (rows, sheets):
            headers = base.report_header(rows)
            if sheets:
                first_row = next((item for item in rows if any(cell.strip() for cell in item[1])), None)
                if first_row is None:
                    chosen = sheet or sheets[0]
                    return {"source": str(source), "source_name": source.name, "headers": headers, "sheets": sheets,
                            "sheet": chosen, "sku_column": None, "asin_column": None, "needs_columns": True,
                            "empty_sheet": True, "message": f"工作表「{chosen}」没有数据行，请选择含商品数据的工作表后重新预览。"}
                rows = chain((first_row,), rows)
            require(headers, "报告为空")
            automatic_columns = sku_column is None and asin_column is None
            sku_column, asin_column = base.report_columns(headers, sku_column, asin_column)
            info = {"source": str(source), "source_name": source.name, "headers": headers, "sheets": sheets,
                    "sheet": sheet or (sheets[0] if sheets else None), "sku_column": sku_column, "asin_column": asin_column}
            if sku_column is None or asin_column is None:
                return {**info, "needs_columns": True}
            try:
                records, issues = base.clean_selected_rows(headers, rows, sku_column, asin_column)
                index = base.build_index(records)
                require(index["products"], "未识别到款号与颜色，请核对 SKU 列和内容")
            except base.ReportReadError:
                raise
            except InputError as exc:
                if not sheets and not automatic_columns:
                    raise
                message = (f"工作表「{info['sheet']}」：{exc}。请调整列或更换工作表后重新预览。"
                           if sheets else f"{exc}。请选择对应的 SKU 和子 ASIN 列后重新预览。")
                return {**info, "needs_columns": True, "message": message}
        self.staging.mkdir(parents=True, exist_ok=True)
        preview_id = uuid.uuid4().hex
        require(sha256(source) == source_hash, "报告读取期间发生变化，请重新预览")
        for row in records:
            row.update(source_sha256=source_hash, source_path=str(source), source_cleaner_schema=base.CLEANER_SCHEMA)
        old = self.sessions.catalog()
        selection = {"sheet": info["sheet"], "sku_column": sku_column, "asin_column": asin_column}
        identity = f"{source_hash}|cleaner:{base.CLEANER_SCHEMA}|" + json.dumps(selection, sort_keys=True)
        version = hashlib.sha256(identity.encode()).hexdigest()[:16]
        data = {"format": "glassbox-product-catalog", "format_version": 1, "cleaner_schema": base.CLEANER_SCHEMA, "version": version,
                "source": {"path": str(source), "name": source.name, "sha256": source_hash, "imported_at": base.now(),
                           "mode": "full", "selection": selection}, "records": records, "issues": issues, **index}
        conflicts = base.report_conflicts(records, index['products'])
        changes = base.diff_catalog(old, data, new_conflicts=conflicts)
        public = {**info, "needs_columns": False, "preview_id": preview_id, "version": version,
                  "records": len(records), "usable": sum(row["usable"] for row in records),
                  "usable_mappings": base.usable_mapping_count(records, index["products"]),
                  "products": len(index["products"]), "issues": len(issues),
                  "conflicts": len(conflicts),
                  "changes": {k: len(v) for k, v in changes.items()},
                  "change_details": {k: v[:50] for k, v in changes.items()},
                  "conflict_details": conflicts,
                  "issue_details": issues[:50]}
        durable_json(self.staging / (preview_id + ".json"), {"public": public, "data": data, "changes": changes,
                     "previous_version": old["version"]})
        return public

    def apply(self, preview_id):
        require(isinstance(preview_id, str) and re.fullmatch(r"[0-9a-f]{32}", preview_id), "报告预览标识无效")
        with self.sessions.lock, task_journal.transaction(self.workspace / 'catalog-current.json'):
            require(not self.sessions.busy, "请等待当前文件操作完成后更新报告")
            saved = load_json(self.staging / (preview_id + ".json"))
            data = saved["data"]
            conflicts = base.report_conflicts(data['records'], data['products'])
            usable_mappings = base.usable_mapping_count(data["records"], data["products"])
            require(usable_mappings, base.NO_USABLE_MAPPINGS)
            source = Path(data['source']['path'])
            source_hash = data['source']['sha256']
            require(sha256(source) == source_hash, "报告在预览后发生变化，请重新预览")
            current = self.sessions.catalog()
            require(current["version"] in {saved["previous_version"], data["version"]}, "已有其他报告更新，请重新查看差异")
            if current['version'] != data['version']:
                require(conflicts == saved['public'].get('conflict_details', {}),
                        '报告的 ASIN 冲突需重新确认，请重新预览')
                _require_workbook_sheet(source, saved['public'].get('sheet'))
                if data.get('cleaner_schema', 0) < base.CLEANER_SCHEMA:
                    _verify_legacy_preview(saved, source)
                    require(sha256(source) == source_hash, '报告在复核期间发生变化，请重新预览')
            directory = self.workspace / "catalogs" / data["version"]
            directory.mkdir(parents=True, exist_ok=True)
            snapshot = directory / "catalog.json"
            if not snapshot.exists():
                durable_json(snapshot, data)
            with base.verified_snapshot(snapshot, data):
                documents = {"changes.json": saved["changes"], "issues.json": data["issues"],
                             "mapping-conflicts.json": conflicts}
                for name, document in documents.items():
                    if not (directory / name).exists():
                        durable_json(directory / name, document)
                durable_json(self.workspace / "catalog-current.json", {"version": data["version"], "catalog": str(snapshot), "activated_at": base.now()})
            return {**saved["public"], "usable_mappings": usable_mappings,
                    "conflicts": len(conflicts), "conflict_details": conflicts}
