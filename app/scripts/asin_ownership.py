"""ASIN roles in one report and the manual choices saved against it."""

from collections import defaultdict
import hashlib
import json
import re

from image_zip import InputError, color_spelling, load_json, require
from path_identity import local_input_path


def report_owners(catalog):
    """Keep non-output variants as evidence when checking a parent ASIN."""
    claims = defaultdict(set)
    for row in catalog.get('records', ()):
        role = row.get('sku_role')
        if role == 'ignored':
            continue
        sku = row['seller_sku']
        code = row.get('spu') or row.get('variant_product')
        if role == 'parent' or (not row.get('spu') and (not code or sku == code)):
            # A bare SKU with no children can still be confirmed as its own parent.
            claims[row['asin']].add((sku, 'parent'))
        elif role == 'review' and not row.get('size') and not re.search(r'-T\d+(?:-|$)', sku, re.I):
            claims[row['asin']].add((code, 'unresolved'))
        else:
            claims[row['asin']].add((code, 'child'))
    for row in catalog.get('sku_conflict_asin_claims', ()):
        claims[row['asin']].add((row['spu'], 'child'))
    return claims


def require_parent_ownership(owners, product, parent):
    if parent:
        claims = owners.get(parent, set())
        allowed = {(product, 'parent')}
        if (product, 'parent') in claims:
            # An unresolved alias of a reported parent still has to be
            # explicitly dismissed in the review before that style can ship.
            allowed.add((product, 'unresolved'))
        require(not claims - allowed,
                f'父体 ASIN {parent} 在报告中已关联其他 SKU，请核对父体和子体')


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def read_saved(path, version, product=None):
    value = load_json(path)
    require(isinstance(value, dict) and value.get('version') == version and isinstance(value.get('product'), str)
            and (product is None or value['product'] == product)
            and path.stem == _digest([version, value['product']])
            and isinstance(value.get('mapping'), dict)
            and isinstance(value.get('pending'), list)
            and all(isinstance(asins, list) and all(isinstance(asin, str) for asin in asins)
                    for asins in value['mapping'].values())
            and (value.get('parent_asin') is None or isinstance(value['parent_asin'], str))
            and value.get('checksum') == _digest({k: v for k, v in value.items() if k != 'checksum'}),
            '已保存的 ASIN 对应表有变化，请重新核对')
    return value


def saved_owners(workspace, version):
    """Index the existing per-product files once, without maintaining a second ledger."""
    owners = defaultdict(set)
    directory = local_input_path(workspace / 'sku-mappings')
    if not directory.is_dir():
        return owners
    for path in directory.iterdir():
        if not re.fullmatch(r'[0-9a-f]{64}\.json', path.name):
            continue
        try:
            value = read_saved(local_input_path(path), version)
            product = value['product']
            for label, asins in value['mapping'].items():
                for asin in asins:
                    owners[asin].add((product, label))
            if value.get('parent_asin'):
                owners[value['parent_asin']].add((product, None))
        except ValueError:
            # Corrupt files cannot be used for output. Their own product is
            # rejected by read_saved without blocking unrelated products.
            continue
    return owners


def require_saved_ownership(workspace, version, product, mapping, parent=None, *, owners=None):
    """Allow explicitly shared children only when all recorded colors agree."""
    if owners is None:
        owners = saved_owners(workspace, version)
    if parent:
        for code, color in owners.get(parent, ()):
            require(code == product and color is None,
                    f'父体 ASIN {parent} 已由款号 {code} 使用，请核对已保存的 ASIN')
    for label, asins in mapping.items():
        for asin in asins:
            require(asin != parent, f'父体 ASIN {asin} 不能同时作为子体')
            for code, color in owners.get(asin, ()):
                if color is None:
                    raise InputError(f'ASIN {asin} 已是款号 {code} 的父体，不能作为子体')
                if code != product and color_spelling(label) != color_spelling(color):
                    raise InputError(f'ASIN {asin} 已保存为 {code} · {color}，与 {product} · {label} 的颜色归属冲突')
