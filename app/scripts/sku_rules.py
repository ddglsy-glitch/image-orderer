"""Classify seller SKUs once per import, before building the public color index."""
from collections import defaultdict

from image_zip import color_key, color_spelling, sku_variant_details, standard_sku_product, workbook_sku_product


def ignored(sku):
    upper = sku.upper()
    return upper.endswith("-MFN") or upper.startswith("AMAZON.FOUND.")


def _exclude(row, role, product="", reason=""):
    # The ordinary and legacy output paths select variants by non-empty spu.
    row.update(sku_role=role, spu="")
    if product:
        row["variant_product"] = product
    if reason:
        row["review_reason"] = reason


def _product_codes(records):
    """Only an exact match to a child SKU prefix establishes a parent."""
    codes = set()
    for row in records:
        sku = row["seller_sku"]
        if not ignored(sku):
            code = standard_sku_product(sku[4:] if sku.upper().startswith("FFO-") else sku)
            if code:
                codes.add(code)
    aliases = {}
    for code in codes:
        folded = code.casefold()
        aliases[folded] = "" if folded in aliases else code
    return codes, aliases


def classify(records):
    """Apply version precedence across all rows, including retained increments."""
    codes, aliases = _product_codes(records)
    variants = []
    for row in records:
        sku = row["seller_sku"]
        row.pop("review_reason", None)
        row.pop("variant_product", None)
        row.pop("shared_child", None)
        row.pop("manual_mapping_required", None)
        row.pop("source_color", None)
        if ignored(sku):
            _exclude(row, "ignored")
            continue
        if sku in codes:
            _exclude(row, "parent")
            continue
        prefixed = sku.upper().startswith("FFO-")
        candidate = sku[4:] if prefixed else sku
        code = standard_sku_product(candidate)
        if not code:
            parent = workbook_sku_product(candidate, aliases)
            product = parent if parent in codes else aliases.get((parent or candidate).casefold(), "")
            if not product and standard_sku_product(candidate + "-") == candidate:
                product = candidate
            _exclude(row, "review", product, "无法确认归属的 SKU，请指定款号和颜色")
            continue
        row["spu"] = code
        variants.append(row)
    classify_variants(variants)


def classify_variants(rows):
    """Classify variant rows whose product codes have already been resolved.

    Both the catalog and the temporary workbook call this after their own
    product identity checks. Keep relisting precedence local to a complete
    seller color, before deciding if a shortened color label is safe.
    """
    variants = defaultdict(list)
    spellings = defaultdict(set)
    original = {}
    coded = set()
    for row in rows:
        sku, code = row["seller_sku"], row["spu"]
        if ignored(sku):
            _exclude(row, "ignored")
            continue
        prefixed = sku.upper().startswith("FFO-") and not code.upper().startswith("FFO-")
        candidate = sku[4:] if prefixed else sku
        color, prefixes, size, version, full = sku_variant_details(candidate, code)
        row["size"] = size
        if (not row["color"] or version not in {"", "T01", "T02"}) and color:
            row.update(color=color, color_key=color_key(color))
        if full and full != color:
            original[sku] = full
        if color and row["usable"] and not prefixed:
            key = code, color_spelling(color)
            spellings[key].add(color_spelling(full))
            if any(len(prefix) == 1 for prefix in prefixes):
                coded.add(key)
        malformed = not color or not color_key(color) or "--" in candidate or candidate.endswith("-")
        # Generic imports also support compound color names and FBA/FBM
        # without a size. Short product-code pairs need operator input.
        size_optional = candidate.count("-") > 2 or candidate.upper().endswith(("-FBA", "-FBM"))
        if prefixed or malformed or version not in {"", "T01", "T02"}:
            _exclude(row, "review", code, "无法确认归属的 SKU，请核对颜色和尺码")
        elif not size and (version or not size_optional):
            _exclude(row, "review", code, "SKU 缺少可识别的尺码，请核对")
        else:
            row.update(sku_role="child", spu=code)
            if size:
                key = (code, color_spelling(full), size)
                variants[key].append((version, row))

    disputed = _select_versions(variants)
    manual = {key[0] for key in coded if len(spellings[key]) > 1}
    if manual:
        for row in rows:
            code = row["spu"] or row.get("variant_product")
            if code not in manual or row["sku_role"] not in {"child", "review"}:
                continue
            row.update(manual_mapping_required=True, source_color=original.get(row["seller_sku"], row["color"]))
    _mark_shared_aliases(rows, disputed)
    return manual


def _select_versions(variants):
    disputed = set()
    for group in variants.values():
        versions = {version for version, row in group}
        if "T02" in versions:
            candidates = [row for _, row in group]
            reason = "存在 T02，请确认此尺码使用的 ASIN"
        else:
            candidates = []
            for version, row in group:
                if not version and "T01" in versions:
                    _exclude(row, "superseded", row["spu"])
                else:
                    candidates.append(row)
            if len({row["asin"] for row in candidates if row["usable"]}) < 2:
                continue
            reason = "同一颜色、尺码和版本有多个 ASIN，请确认使用哪一个"
        for row in candidates:
            disputed.add(row["asin"])
            _exclude(row, "review", row["spu"], reason)

    return disputed


def _mark_shared_aliases(records, disputed):
    """Skipping an extra FFO or -1 SKU must preserve the normal child ASIN."""
    owners = defaultdict(set)
    for row in records:
        if row["sku_role"] == "child" and row["usable"]:
            owners[row["asin"]].add((row["spu"], color_spelling(row["color"])))
    for row in records:
        if row["sku_role"] != "review" or not row["usable"] or row["asin"] in disputed:
            continue
        claims = owners.get(row["asin"])
        if claims and all(code == row.get("variant_product")
                          and (not row.get("size") or not row["color"] or spelling == color_spelling(row["color"]))
                          for code, spelling in claims):
            row["shared_child"] = True


def review_item(row, product, reason):
    return {"product": product, "seller_sku": row["seller_sku"], "asin": row["asin"],
            "color": row.get("source_color", row["color"]), "size": row.get("size", ""), "reason": reason,
            "shared_child": row.get("shared_child", False)}
