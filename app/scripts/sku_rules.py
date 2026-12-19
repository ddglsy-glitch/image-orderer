"""Classify seller SKUs once per import, before building the public color index."""
from collections import defaultdict

from image_zip import color_key, color_spelling, sku_variant, standard_sku_product, workbook_sku_product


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
    variants = defaultdict(list)
    for row in records:
        sku = row["seller_sku"]
        row.pop("review_reason", None)
        row.pop("variant_product", None)
        row.pop("shared_child", None)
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
        color, prefixes, size, version = sku_variant(candidate, code)
        row["size"] = size
        if not row["color"] and color:
            row.update(color=color, color_key=color_key(color))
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
                # A style prefix is part of the identity until its color interpretation is verified.
                key = (code, color_spelling(color), size, prefixes)
                variants[key].append((version, row))

    t02_asins = _select_versions(variants)
    _mark_shared_aliases(records, t02_asins)


def _select_versions(variants):
    t02_asins = set()
    for group in variants.values():
        versions = {version for version, row in group}
        if "T02" in versions:
            for version, row in group:
                t02_asins.add(row["asin"])
                _exclude(row, "review", row["spu"], "存在 T02，请确认此尺码使用的 ASIN")
        elif "T01" in versions:
            for version, row in group:
                if not version:
                    _exclude(row, "superseded", row["spu"])

    return t02_asins


def _mark_shared_aliases(records, t02_asins):
    """Skipping an extra FFO or -1 SKU must preserve the normal child ASIN."""
    owners = defaultdict(set)
    for row in records:
        if row["sku_role"] == "child" and row["usable"]:
            owners[row["asin"]].add((row["spu"], color_spelling(row["color"])))
    for row in records:
        if row["sku_role"] != "review" or not row["usable"] or row["asin"] in t02_asins:
            continue
        claims = owners.get(row["asin"])
        if claims and all(code == row.get("variant_product")
                          and (not row.get("size") or not row["color"] or spelling == color_spelling(row["color"]))
                          for code, spelling in claims):
            row["shared_child"] = True


def review_item(row, product, reason):
    return {"product": product, "seller_sku": row["seller_sku"], "asin": row["asin"],
            "color": row["color"], "size": row.get("size", ""), "reason": reason,
            "shared_child": row.get("shared_child", False)}
