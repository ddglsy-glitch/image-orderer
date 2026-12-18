"""Build a complete set of ASIN images from one local replacement image."""

from contextlib import ExitStack, contextmanager
from datetime import datetime
import hashlib
from io import BytesIO
import json
from os import fstat
from pathlib import Path
import re
import uuid

from PIL import Image, ImageOps

import archive_stage
import catalog_data
from image_validation import require_image
from image_zip import (InputError, confirmed_preview, load_json, read_verified_input, require,
                       standard_sku_product, workbook_sku_product)
from output_mapping import hold_output_directory, output_directory_id, preview_output_id
from path_identity import local_input_path
from picture_move import open_stable_reader
from project_paths import LOCAL_DIRECTORY, PROJECT_ROOT
from rename_files import create_owned_json, durable_json
from session_v3 import existing_directory, slot
from task_journal import file_claim


DEFAULT_TEMPLATE = LOCAL_DIRECTORY / 'templates' / 'amazon_white_1244x1610_v02.jpg'
BUNDLED_TEMPLATE = PROJECT_ROOT / 'app' / 'assets' / 'liquidation-white-1244x1610.jpg'
SLOTS = tuple(slot(position) for position in range(1, 10))
ASIN_PATTERN = re.compile(r'[A-Z0-9]{10}', re.ASCII)
TITLE = '清算图包'


def _template_snapshot(path):
    if path is None:
        source = local_input_path(DEFAULT_TEMPLATE)
        if not source.exists():
            source = local_input_path(BUNDLED_TEMPLATE)
    else:
        require(isinstance(path, (str, Path)), '请选择清算图片')
        value = str(path).strip().strip('"').strip()
        require(value, '请选择清算图片')
        source = local_input_path(value)
    require(source.is_file(), '默认纯白图不存在，请选择自定义图片' if path is None else f'找不到清算图片：{source}')
    metadata = {}

    def inspect(candidate):
        metadata.update(require_image(candidate))

    receipt = archive_stage.verified_file_receipt(source, inspect)
    return ({
        'name': source.name, 'path': str(source), 'width': metadata['image_width'],
        'height': metadata['image_height'], 'format': metadata['image_format'],
        'is_default': path is None,
    }, receipt)


def _report(workspace):
    current, path = catalog_data.current_catalog(workspace)
    catalog, digest = read_verified_input(path, catalog_data.read_catalog_version, current['version'])
    return catalog, {'version': catalog['version'], 'sha256': digest}


def _match_product(products, product_aliases, value):
    if value in products:
        return value
    matches = product_aliases.get(value.casefold(), ())
    require(matches, f'报告中找不到款号：{value}')
    require(len(matches) == 1, f'款号大小写有歧义，请输入报告中的完整款号：{value}')
    return matches[0]


def _report_skus(catalog, aliases):
    parents, unresolved, owners = {}, {}, {}
    for row in catalog['records']:
        sku = row['seller_sku']
        if row['spu']:
            owners.setdefault(row['asin'], set()).add((row['spu'], 'child'))
        elif sku in catalog['products']:
            # A parent has the exact product SKU and no variant suffix.
            parents.setdefault(sku, []).append(row)
            owners.setdefault(row['asin'], set()).add((sku, 'parent'))
        elif sku:
            product = standard_sku_product(sku) or workbook_sku_product(sku, aliases) or sku
            if product.casefold() in aliases:
                unresolved.setdefault(product.casefold(), {}).setdefault(sku, None)
    for row in catalog.get('sku_conflict_asin_claims', ()):
        owners.setdefault(row['asin'], set()).add((row['spu'], 'child'))
    if catalog['source'].get('mode') == 'incremental':
        # Incremental imports may keep a parent change only in the report issues.
        for issue in catalog['issues']:
            sku = issue['seller_sku']
            if sku in parents:
                parents[sku].append({'asin': issue['asin'], 'usable': issue['reasons'] == ['unparsed_product_color']})
    return parents, unresolved, owners


def _parent_asin(product, rows, owners):
    require(rows, f'报告中找不到与款号同名的父体 SKU：{product}')
    asins = {row['asin'] for row in rows}
    require(len(asins) == 1 and all(row['usable'] for row in rows),
            f'父体 SKU 的 ASIN 无效或不唯一，请核对报告：{product}')
    asin, = asins
    require(ASIN_PATTERN.fullmatch(asin), f'父体 SKU 的 ASIN 无效，请核对报告：{product}')
    require(owners[asin] == {(product, 'parent')}, f'父体 ASIN {asin} 在报告中有其他归属，请核对父体和子体')
    return asin


def _selection(workspace, mode, values):
    require(mode in ('product', 'asin'), '请选择按款号或指定 ASIN')
    require(isinstance(values, str), '请输入款号或 ASIN，每行一个')
    requested = [value for value in re.split(r'[\s,，]+', values) if value]
    require(requested, '请至少输入一个款号或 ASIN')
    seen, seen_products, groups, problems = set(), set(), {}, []
    duplicates = 0
    catalog, report = _report(workspace) if mode == 'product' else (None, None)
    aliases = {}
    if catalog is not None:
        products = catalog['products']
        for product in products:
            aliases.setdefault(product.casefold(), []).append(product)
        parents, unresolved, owners = _report_skus(catalog, aliases)

    for value in requested:
        key = value if mode == 'product' else value.upper()
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        try:
            if catalog is None:
                require(value.isascii() and ASIN_PATTERN.fullmatch(key), 'ASIN 应为 10 位英文字母或数字')
                groups.setdefault(None, {'product': None, 'asins': []})['asins'].append(key)
                continue

            product = _match_product(products, aliases, value)
            if product in seen_products:
                duplicates += 1
                continue
            seen_products.add(product)
            if omitted := unresolved.get(product.casefold()):
                raise InputError('报告中有无法确认归属的 SKU，请核对后重新导入，涉及 ' + '、'.join(omitted))
            parent_asin = _parent_asin(product, parents.get(product), owners)
            mapping = catalog_data.mapping_for(catalog, product)
            asins = list(dict.fromkeys(asin for variants in mapping.values() for asin in variants))
            require(asins, '该款号没有可用的子 ASIN')
            require(all(ASIN_PATTERN.fullmatch(asin) for asin in asins), '报告包含无效的子 ASIN')
            groups[product] = {'product': product, 'parent_asin': parent_asin, 'asins': [parent_asin, *asins]}
        except InputError as exc:
            problems.append({'input': value, 'message': str(exc)})

    return list(groups.values()), problems, len(requested), duplicates, report


def _entries(plan):
    source = Path(plan['template']['path'])
    evidence = {key: plan['template_receipt'][key] for key in ('file_id', 'size', 'sha256')}
    asins = dict.fromkeys(asin for group in plan['groups'] for asin in group['asins'])
    return [
        {**evidence, 'source': source.name, 'target': f'{asin}.{position}{source.suffix.lower()}'}
        for asin in asins
        for position in SLOTS
    ]


def _output_root(workspace, requested):
    if requested is None:
        preferences = local_input_path(workspace / 'preferences-v31.json')
        if preferences.is_file():
            requested = load_json(preferences).get('output_root')
    return existing_directory(requested, '请先选择已有输出目录')


def _record_folder(workspace, preview_id):
    require(isinstance(preview_id, str) and re.fullmatch(r'[0-9a-f]{32}', preview_id), '无效的清算预览编号')
    return archive_stage.output_entry(local_input_path(workspace) / 'liquidation-previews' / preview_id)


@contextmanager
def _hold_report(workspace, report):
    if report is None:
        yield
        return
    message = '商品报告已变化，请重新预览并核对 ASIN'
    version = report['version']
    pointer = workspace / 'catalog-current.json'
    snapshot = workspace / 'catalogs' / version / 'catalog.json'
    with ExitStack() as handles:
        try:
            selected = handles.enter_context(open_stable_reader(local_input_path(pointer)))
            data = handles.enter_context(open_stable_reader(local_input_path(snapshot)))
            current = json.loads(selected.read().decode('utf-8-sig'))
            require(isinstance(current, dict) and current.get('version') == version
                    and hashlib.file_digest(data, 'sha256').hexdigest() == report['sha256'], message)
        except (OSError, ValueError) as exc:
            raise InputError(message) from exc
        yield


def preview(workspace, *, mode, values, template=None, output_root=None):
    workspace = local_input_path(workspace)
    public_template, template_receipt = _template_snapshot(template)
    groups, problems, input_count, duplicate_count, report = _selection(workspace, mode, values)
    output = _output_root(workspace, output_root)
    plan = {
        'format_version': 1, 'mode': mode, 'template': public_template,
        'template_receipt': template_receipt, 'report': report, 'groups': groups,
        'output_root': str(output), 'output_root_id': preview_output_id(output),
        'problems': problems, 'input_count': input_count, 'duplicate_count': duplicate_count,
        'slots': list(SLOTS),
    }
    entries = _entries(plan)
    batches = archive_stage.split_entries(entries)
    plan.update(
        preview_id=None, asin_count=len(entries) // len(SLOTS), image_count=len(entries), zip_count=len(batches),
    )
    if entries and not problems:
        preview_id = uuid.uuid4().hex
        plan['preview_id'] = preview_id
        plan['delivery_name'] = f'{TITLE}-{datetime.now():%Y%m%d-%H%M%S}-{preview_id[:12]}'
        records = _record_folder(workspace, preview_id)
        with _hold_report(workspace, report):
            records.mkdir(parents=True)
            create_owned_json(records / 'preview.json', plan)
    return {key: value for key, value in plan.items()
            if key not in {'format_version', 'template_receipt', 'report', 'output_root_id', 'delivery_name'}}


def _load_plan(records, preview_id):
    path = archive_stage.output_entry(records / 'preview.json')
    require(path.is_file(), '找不到清算预览，请重新预览')
    plan = confirmed_preview(load_json(path), preview_id)
    require(plan.get('format_version') == 1 and not plan['problems'] and plan['groups']
            and all(ASIN_PATTERN.fullmatch(asin) for group in plan['groups'] for asin in group['asins']),
            '清算预览无效，请重新预览')
    require(re.fullmatch(r'清算图包-\d{8}-\d{6}-' + preview_id[:12], plan['delivery_name']), '清算输出目录名无效')
    return plan


@contextmanager
def _hold_template(plan):
    source = Path(plan['template']['path'])
    receipt = plan['template_receipt']
    message = '清算图片在预览后发生变化，请重新预览'
    require(local_input_path(source) == source and source.is_file(), message)
    with open_stable_reader(source) as stream:
        def verify():
            info = fstat(stream.fileno())
            require(archive_stage.partial_file_identity(info) == archive_stage.partial_file_identity(source.stat())
                    and [info.st_dev, info.st_ino] == receipt['file_id']
                    and getattr(info, 'st_birthtime_ns', None) == receipt['birthtime_ns']
                    and info.st_size == receipt['size'], message)
            stream.seek(0)
            require(hashlib.file_digest(stream, 'sha256').hexdigest() == receipt['sha256'], message)

        verify()
        yield stream, verify


def thumbnail(workspace, *, template=None, preview_id=None):
    """Return an image preview made from the same bytes as its validated template receipt."""
    if preview_id is None:
        info, receipt = _template_snapshot(template)
        plan = {'template': info, 'template_receipt': receipt}
    else:
        plan = _load_plan(_record_folder(workspace, preview_id), preview_id)
    png = BytesIO()
    with _hold_template(plan) as (source, verify):
        source.seek(0)
        with Image.open(source, formats=('JPEG', 'PNG', 'BMP')) as image:
            image.thumbnail((240, 240))
            ImageOps.exif_transpose(image).convert('RGBA').save(png, format='PNG')
        verify()
    return plan['template'], png.getvalue()


def _publish(workspace, plan, stage, output, receipt):
    with _hold_report(workspace, plan['report']):
        # Check the report before doing I/O for the batch. The report is held again
        # at publication so an update during a long build can invalidate it.
        pass

    with _hold_template(plan) as (_, verify):
        @contextmanager
        def publication():
            verify()
            with _hold_report(workspace, plan['report']):
                yield

        try:
            packages = stage.build()
            durable_json(receipt, packages)
            stage.publish(output, publication=publication, packages=packages)
        except (OSError, ValueError) as exc:
            try:
                stage.discard()
            except (OSError, ValueError) as cleanup_error:
                raise InputError(f'{exc}。暂存输出未能清理，{cleanup_error}') from exc
            raise

    stage.discard()
    return packages


def _completed_result(plan, output, packages):
    archives = [{'path': str(output / entry['name']), 'name': entry['name'], 'count': entry['images'],
                 'bytes': entry['bytes'], 'sha256': entry['sha256']} for entry in packages]
    return {**{key: plan[key] for key in ('preview_id', 'asin_count', 'image_count', 'zip_count')},
            'status': 'packaged', 'output_dir': str(output), 'archives': archives}


def run(workspace, preview_id):
    workspace = local_input_path(workspace)
    records = _record_folder(workspace, preview_id)
    plan = _load_plan(records, preview_id)
    output = archive_stage.output_entry(Path(plan['output_root']) / plan['delivery_name'])
    receipt = archive_stage.output_entry(records / 'packages.json')
    source = Path(plan['template']['path'])
    stage = archive_stage.ArchiveStage(output.parent, 'liquidation-' + preview_id, TITLE, _entries(plan), lambda _: source)
    with file_claim(archive_stage.output_entry(records / 'run.lock')) as claimed:
        require(claimed, '正在生成本批清算图包，请稍候')
        with hold_output_directory(plan):
            if output.exists():
                require(receipt.is_file(), '本批输出目录已被占用，无法确认归属')
                packages = archive_stage.verified_delivery(output, stage.expected)
                require(packages == load_json(receipt), '已有清算图包与生成记录不同')
                stage.discard()
            else:
                if plan['mode'] == 'product':
                    require(all(len(group['asins']) > 1 and group['asins'][0] == group.get('parent_asin')
                                for group in plan['groups']), '按款号清算预览缺少父体，请重新预览')
                packages = _publish(workspace, plan, stage, output, receipt)
    return _completed_result(plan, output, packages)


def finished_output(workspace, preview_id):
    records = _record_folder(workspace, preview_id)
    plan = _load_plan(records, preview_id)
    receipt = archive_stage.output_entry(records / 'packages.json')
    require(receipt.is_file(), '本批清算图包尚未生成')
    packages = load_json(receipt)
    output_directory_id(plan)
    output = archive_stage.output_entry(Path(plan['output_root']) / plan['delivery_name'])
    require(output.is_dir(), '找不到已生成的清算图包目录')
    files = {path.name: path for path in archive_stage.direct_children(output)}
    names = archive_stage.archive_names(TITLE, plan['zip_count'])
    require(isinstance(packages, list) and [item['name'] for item in packages] == names
            and set(files) == set(names) and all(files[item['name']].is_file()
            and files[item['name']].stat().st_size == item['bytes'] for item in packages),
            '清算图包目录与生成记录不同')
    return output
