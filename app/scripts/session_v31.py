"""3.1 sessions: output settings and content revisions independent of UI state."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import catalog_data
from scope_v32 import require_assignments
from image_zip import InputError, color_key, load_json, require
from rename_files import durable_json
from session_v3 import Sessions as LegacySessions, existing_directory, require_safe_retained_product_change, set_layout_row, slot

VERSION = "3.1.0"


def content_signature(state):
    value = {"product": state.get("product"), "catalog_version": state.get("catalog_version"),
             "files": [{k: row.get(k) for k in ("id", "source_path", "file_id", "size", "sha256", "color", "position")}
                       for row in sorted(state["files"], key=lambda row: row["id"])]}
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class Sessions(LegacySessions):
    def load(self, session_id):
        value = super().load(session_id)
        value.setdefault("content_revision", value["revision"])
        value.setdefault("drag_behavior", "insert")
        return value

    def persist(self, state):
        path = self.file(state["session_id"])
        previous = load_json(path) if path.exists() else None
        old_revision = previous.get("content_revision", previous["revision"]) if previous else -1
        changed = previous is None or content_signature(previous) != content_signature(state)
        state["content_revision"] = old_revision + int(changed)
        state["tool_version"] = VERSION
        state.setdefault("drag_behavior", "insert")
        super().persist(state)

    def update(self, session_id, payload, *, save=True):
        with self.lock, self.lock_session(session_id):
            require(session_id not in self.busy, "该任务正在执行，请稍候")
            state = self.load(session_id)
            self.require_legacy_editable_scope(state)
            require(payload.get("revision") == state["revision"], "页面数据已过期，请重新载入任务")
            rows = payload.get("layout")
            require_assignments(rows)
            require(isinstance(rows, list) and len(rows) == len(state["files"]), "图片布局不完整")
            original = {row["id"]: row for row in state["files"]}
            used, occupied = set(), set()
            for row in rows:
                uid, color, n = row.get("id"), row.get("color"), row.get("position")
                require(uid in original and uid not in used, "图片重复或不属于当前任务")
                used.add(uid)
                require(color is None or isinstance(color, str) and color_key(color), "颜色名称无效")
                if n is not None:
                    slot(n)
                    require(color and original[uid]["supported"], "图片缺少颜色或格式无法用于槽位")
                    key = color, n
                    require(key not in occupied, "同色同位置有多张图片")
                    occupied.add(key)
                set_layout_row(original[uid], color, n)
            version = self.version_for_update(state, payload)
            if version:
                self.catalog(version)
            product = self.update_product(state, payload, version)
            extra = payload.get("extra_colors", state["extra_colors"])
            require(isinstance(extra, list) and all(isinstance(c, str) and color_key(c) for c in extra), "新增颜色无效")
            behavior = payload.get("drag_behavior", state["drag_behavior"])
            require(behavior in {"insert", "swap"}, "未知拖动方式")
            state.update(files=[original[row['id']] for row in rows], product=product,
                         catalog_version=version, extra_colors=list(dict.fromkeys(extra)),
                         drag_behavior=behavior,
                         mode="click" if payload.get("mode") == "click" else "drag",
                         display="slots" if payload.get("display") == "slots" else "numbers",
                         active_color=payload.get("active_color", state.get("active_color")))
            if save:
                state["revision"] += 1
                self.persist(state)
            return state

    def export(self, state, *, confirmed=False):
        value = super().export(state, confirmed=confirmed)
        value.update(tool_version=VERSION, content_revision=state.get("content_revision", state["revision"]))
        value["ui"]["drag_behavior"] = state.get("drag_behavior", "insert")
        return value

    def settings(self):
        path = self.workspace / "preferences-v31.json"
        return load_json(path) if path.exists() else {"output_root": None}

    def set_output(self, directory):
        with self.lock:
            require(not self.busy, "请等待当前文件操作完成后修改输出目录")
            path = existing_directory(directory, "输出目录不存在，请选择已有目录")
            data = {"output_root": str(path), "version": VERSION}
            durable_json(self.workspace / "preferences-v31.json", data)
            return data

    @staticmethod
    def product_evidence(draft, product):
        if product and product == draft['product'] and draft.get('exact_product_catalog_version'):
            return product, draft['exact_product_catalog_version']
        proof = draft.get('product_proof') or {}
        if product and proof.get('product') == product:
            return proof.get('confirmed_product', product), proof.get('confirmed_catalog_version', draft['catalog_version'])
        return product, draft['catalog_version']

    def _exact_product_catalog_version(self, state, catalog):
        product = state['product']
        if not product:
            return None
        if witness := state.get('exact_product_catalog_version'):
            return witness
        if catalog_data.distinct_product_spellings(catalog, product):
            return catalog.get('version')
        source_product, source_version = self.product_evidence(state, product)
        if source_product == product and source_version != catalog.get('version') and self._distinct_source_spelling(product, source_version):
            return source_version
        return None

    def product_for_report_switch(self, state, current, old):
        if self._exact_product_catalog_version(state, old):
            product = state['product']
            require(product in current['products'],
                    f'新报告缺少已确认的精确款号 {product}，旧报告中的大小写同名款不同，请核对商品报告')
        return catalog_data.product_for_catalog_switch(old, current, state["product"])

    def _distinct_source_spelling(self, product, source_version):
        if not product or not source_version:
            return False
        try:
            return catalog_data.distinct_product_spellings(self.catalog(source_version), product)
        except InputError:
            return False

    def resolve_source_product(self, catalog, product, source_version):
        previous = self.catalog(source_version) if source_version else {}
        return catalog_data.product_for_catalog_switch(previous, catalog, product)

    def _product_proof(self, state):
        return state.get("product_proof")

    def update_product(self, state, payload, version):
        previous = state["product"]
        product = payload.get("product", previous)
        if product != previous:
            require(isinstance(product, str), '请输入款号或 seller SKU')
            if product:
                product = catalog_data.resolve_product(self.catalog(version), product)
            if not self.records_product_proof:
                require_safe_retained_product_change(state, product)
            if product != previous:
                state.pop("exact_product_catalog_version", None)
        elif product and version != state["catalog_version"]:
            old = self.catalog(state["catalog_version"]) if state["catalog_version"] else {}
            current = self.catalog(version)
            product = self.product_for_report_switch(state, current, old)
            witness = self._exact_product_catalog_version(state, old)
            if witness or catalog_data.distinct_product_spellings(current, product):
                state["exact_product_catalog_version"] = witness or version
            proof = self._product_proof(state)
            if proof and proof["product"] == previous:
                if proof["kind"] == "manual":
                    confirmed, source_version = self.product_evidence(state, previous)
                    require(self.resolve_source_product(current, confirmed, source_version) == product,
                            "新报告与原来确认的款号不同，请重新确认")
                    state["product_proof"] = {**proof, "product": product, "confirmed_product": confirmed,
                                              "confirmed_catalog_version": source_version}
                elif product != previous:
                    state["product_proof"] = {**proof, "product": product}
        return product

    def switch_preview(self, session_id, version=None):
        state = self.load(session_id)
        current = self.catalog(version)
        require(current["version"], "尚未导入商品报告")
        old = self.catalog(state["catalog_version"]) if state["catalog_version"] else {}
        if state["product"]:
            self.product_for_report_switch(state, current, old)
        changes = catalog_data.diff_catalog(old, current)
        return {"session_id": session_id, "revision": state["revision"], "version": current["version"],
                "source": current["source"], "changes": {k: len(v) for k, v in changes.items()},
                "change_details": {k: v[:50] for k, v in changes.items()}}

    def switch_catalog(self, session_id, version, revision):
        require(isinstance(version, str) and version, "确认切换时必须指定预览返回的数据版本")
        with self.lock, self.lock_session(session_id):
            self.switch_preview(session_id, version)
            state = self.load(session_id)
            return self.update(session_id, {"revision": revision, "catalog_version": version,
                "layout": copy.deepcopy(state["files"]), **{k: state.get(k) for k in ("product", "extra_colors", "mode", "display", "active_color", "drag_behavior")}})
