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
from image_zip import REPORT_EXT, InputError, confirmed_preview, load_json, require
from path_identity import local_input_path
from rename_files import durable_json


def _require_workbook_sheet(source, sheet):
    require(sheet is None or source.suffix.lower() == '.xlsx',
            '文本报告不支持指定工作表。请取消工作表选择，再重新预览。')


def _preview_version(source_hash, schema, selection):
    identity = f"{source_hash}|cleaner:{schema}|" + json.dumps(selection, sort_keys=True)
    return hashlib.sha256(identity.encode()).hexdigest()[:16]


def _confirmed_report_source(public, data):
    error = '报告预览的来源、工作表、列或版本与确认记录不一致，请重新预览'
    require(isinstance(data, dict) and data.get('format') == 'glassbox-product-catalog'
            and data.get('format_version') == 1 and isinstance(data.get('source'), dict), error)
    origin = data['source']
    require(isinstance(public.get('source'), str) and public['source'] == origin.get('path'), error)
    source = Path(public['source'])
    schema, digest = data.get('cleaner_schema'), origin.get('sha256')
    selection = {key: public.get(key) for key in ('sheet', 'sku_column', 'asin_column')}
    require(source.is_absolute() and public.get('source_name') == source.name == origin.get('name')
            and origin.get('mode') == 'full' and origin.get('selection') == selection
            and isinstance(origin.get('imported_at'), str) and origin['imported_at']
            and not data.get('sku_conflict_asin_claims')
            and type(schema) is int and 0 < schema <= base.CLEANER_SCHEMA
            and isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest)
            and public.get('version') == data.get('version') == _preview_version(digest, schema, selection), error)
    _require_workbook_sheet(source, selection['sheet'])
    return source


def _verify_preview_rows(public, data, source):
    error = '报告预览的工作表、字段或明细与原报告不一致，请重新预览'
    try:
        with base.open_report_rows(source, public['sheet']) as (rows, sheets):
            headers = base.report_header(rows)
            listed = public.get('sheets')
            require(isinstance(listed, list) and public.get('headers') == headers, error)
            # Early Excel previews also listed chart sheets, which contain no mapping rows.
            if data['cleaner_schema'] < base.CLEANER_SCHEMA:
                listed = [name for name in listed if name in sheets]
            require(listed == sheets and (public['sheet'] in sheets if sheets else public['sheet'] is None), error)
            records, issues = base.clean_selected_rows(headers, rows, public['sku_column'], public['asin_column'])
    except InputError as exc:
        raise InputError(f'报告预览无法用当前解析规则核验（{exc}），请重新预览') from exc

    origin = data['source']
    provenance = {'source_path': origin['path'], 'source_sha256': origin['sha256'],
                  'source_cleaner_schema': data['cleaner_schema']}
    require(len(data['records']) == len(records) and issues == data.get('issues'), error)
    for saved, actual in zip(data['records'], records):
        # Older native previews omitted the cleaner schema on each row.
        if data['cleaner_schema'] < base.SKU_RULES_SCHEMA and actual.get('sku_role') == 'child':
            actual = {name: value for name, value in actual.items() if name not in {'sku_role', 'size'}}
        require(all(saved.get(key, value) == value for key, value in provenance.items())
                and {key: value for key, value in saved.items() if key not in provenance} == actual, error)
    require(public.get('needs_columns') is False and public.get('records') == len(records)
            and public.get('usable') == sum(row['usable'] for row in records)
            and public.get('products') == len(data['products']) and public.get('issues') == len(issues)
            and public.get('issue_details') == issues[:50], error)


class Reports:
    def __init__(self, sessions):
        self.sessions = sessions
        self.workspace = sessions.workspace
        self.staging = self.workspace / "report-previews-v31"

    def preview(self, source, *, sheet=None, sku_column=None, asin_column=None):
        source = local_input_path(str(source).strip().strip('"'))
        require(source.is_file() and source.suffix.lower() in REPORT_EXT, "请选择 TXT、TSV、CSV 或 XLSX 商品报告")
        _require_workbook_sheet(source, sheet)
        source_hash = base.report_digest(source)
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
                if not index["products"]:
                    info.update(records=len(records), issues=len(issues), issue_details=issues[:50])
                    if all(not row["seller_sku"] and not row["asin"] for row in records):
                        raise InputError(f"所选 SKU 与子 ASIN 列均为空，首个有数据的行为第 {records[0]['source_row']} 行")
                    raise InputError("未识别到款号与颜色，请核对 SKU 列和内容")
            except base.ReportReadError:
                raise
            except InputError as exc:
                if not sheets and not automatic_columns:
                    raise
                message = (f"工作表「{info['sheet']}」：{exc}。请调整列或更换工作表后重新预览。"
                           if sheets else f"{exc}。请选择对应的 SKU 和子 ASIN 列后重新预览。")
                return {**info, "needs_columns": True, "message": message}
        staging = base.catalog_record_path(self.staging)
        staging.mkdir(parents=True, exist_ok=True)
        preview_id = uuid.uuid4().hex
        require(base.report_digest(source) == source_hash, "报告读取期间发生变化，请重新预览")
        for row in records:
            row.update(source_sha256=source_hash, source_path=str(source), source_cleaner_schema=base.CLEANER_SCHEMA)
        old = self.sessions.catalog()
        selection = {"sheet": info["sheet"], "sku_column": sku_column, "asin_column": asin_column}
        version = _preview_version(source_hash, base.CLEANER_SCHEMA, selection)
        data = {"format": "glassbox-product-catalog", "format_version": 1, "cleaner_schema": base.CLEANER_SCHEMA, "version": version,
                "source": {"path": str(source), "name": source.name, "sha256": source_hash, "imported_at": base.now(),
                           "mode": "full", "selection": selection}, "records": records, "issues": issues, **index}
        conflicts = base.report_conflicts(records, index['products'])
        changes = base.diff_catalog(old, data, new_conflicts=conflicts)
        public = {**info, "needs_columns": False, "preview_id": preview_id, "version": version,
                  "records": len(records), "usable": sum(row["usable"] for row in records),
                  "usable_mappings": base.usable_mapping_count(records, index["products"], issues=issues),
                  "products": len(index["products"]), "issues": len(issues),
                  "conflicts": len(conflicts),
                  "changes": {k: len(v) for k, v in changes.items()},
                  "change_details": {k: v[:50] for k, v in changes.items()},
                  "conflict_details": conflicts,
                  "issue_details": issues[:50]}
        durable_json(base.catalog_record_path(staging / (preview_id + ".json")), {"public": public, "data": data, "changes": changes,
                     "previous_version": old["version"]})
        return public

    def apply(self, preview_id):
        require(isinstance(preview_id, str) and re.fullmatch(r"[0-9a-f]{32}", preview_id), "报告预览标识无效")
        pointer = base.catalog_record_path(self.workspace / 'catalog-current.json')
        with self.sessions.lock, task_journal.transaction(pointer):
            require(not self.sessions.busy, "请等待当前文件操作完成后更新报告")
            saved = load_json(local_input_path(self.staging / (preview_id + ".json")))
            confirmed_preview(saved.get('public') if isinstance(saved, dict) else None, preview_id)
            public, data = saved["public"], saved["data"]
            source = _confirmed_report_source(public, data)
            base.require_catalog_indexes(data)
            conflicts = base.report_conflicts(data['records'], data['products'])
            usable_mappings = base.usable_mapping_count(data["records"], data["products"], issues=data["issues"])
            require(usable_mappings, base.NO_USABLE_MAPPINGS)
            source_hash = data['source']['sha256']
            require(base.report_digest(source) == source_hash, "报告在预览后发生变化，请重新预览")
            current = self.sessions.catalog()
            require(current["version"] in {saved["previous_version"], data["version"]}, "已有其他报告更新，请重新查看差异")
            _verify_preview_rows(public, data, source)
            require(base.report_digest(source) == source_hash, '报告在复核期间发生变化，请重新预览')
            changes = saved.get('changes')
            require(isinstance(changes, dict) and all(isinstance(values, list) for values in changes.values())
                    and public.get('changes') == {key: len(value) for key, value in changes.items()}
                    and public.get('change_details') == {key: value[:50] for key, value in changes.items()},
                    '报告预览的差异明细不一致，请重新预览')
            if current['version'] != data['version']:
                require(conflicts == public.get('conflict_details', {})
                        and public.get('conflicts') == len(conflicts)
                        and public.get('usable_mappings', usable_mappings) == usable_mappings,
                        '报告的 ASIN 冲突需重新确认，请重新预览')
                expected = base.diff_catalog(current, data, new_conflicts=conflicts)
                if data['cleaner_schema'] <= 12 and set(changes) == {'added', 'removed', 'changed'}:
                    # Early native previews presented conflicts separately from SKU changes.
                    expected = {key: expected[key] for key in changes}
                require(changes == expected, '报告预览的差异与当前报告不一致，请重新预览')
            directory = base.catalog_record_path(self.workspace / "catalogs" / data["version"])
            directory.mkdir(parents=True, exist_ok=True)
            snapshot = base.catalog_record_path(directory / "catalog.json")
            if not snapshot.exists():
                durable_json(snapshot, data)
            with base.verified_snapshot(snapshot, data) as verified:
                documents = {"changes.json": saved["changes"], "issues.json": data["issues"],
                             "mapping-conflicts.json": conflicts}
                for name, document in documents.items():
                    output = base.catalog_record_path(directory / name)
                    if not output.exists():
                        durable_json(output, document)
                base.ensure_catalog_csv(directory, verified['records'])
                durable_json(pointer, {"version": data["version"], "catalog": str(snapshot), "activated_at": base.now()})
            return {**saved["public"], "usable_mappings": usable_mappings,
                    "conflicts": len(conflicts), "conflict_details": conflicts}
