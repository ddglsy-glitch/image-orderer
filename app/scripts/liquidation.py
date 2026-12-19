"""Build the chosen ASIN image positions from one local replacement image."""

from collections import Counter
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
import asin_ownership
import catalog_data
import sku_review
from image_validation import require_image
from image_zip import InputError, confirmed_preview, load_json, read_verified_input, require
from output_mapping import hold_output_directory, output_directory_id, preview_output_id
from path_identity import local_input_path
from picture_move import open_stable_reader
from project_paths import LOCAL_DIRECTORY, PROJECT_ROOT
from rename_files import create_owned_json, durable_json
from session_v3 import existing_directory, position, slot
from task_journal import file_claim, transaction


DEFAULT_TEMPLATE = LOCAL_DIRECTORY / 'templates' / 'amazon_white_1244x1610_v02.jpg'
BUNDLED_TEMPLATE = PROJECT_ROOT / 'app' / 'assets' / 'liquidation-white-1244x1610.jpg'
SLOTS = tuple(slot(position) for position in range(1, 10))
ASIN_PATTERN = re.compile(r'[A-Z0-9]{10}', re.ASCII)
TITLE = '清算图包'
PREVIEW_VERSION = 3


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
    require(local_input_path(workspace / 'catalog-current.json').is_file(),
            '按款号清算需要商品报告。请先在首页更新商品报告，或选择「指定 ASIN」。')
    current, path = catalog_data.current_catalog(workspace)
    require(current.get('cleaner_schema', 0) >= catalog_data.SKU_RULES_SCHEMA,
            '旧报告缺少 SKU 版本和发货方式信息。请在首页重新导入商品报告，或选择「指定 ASIN」。')
    catalog, digest = read_verified_input(path, catalog_data.read_catalog_version, current['version'])
    return catalog, {'version': catalog['version'], 'sha256': digest, 'saved_mappings': {}}


def _match_product(products, product_aliases, value):
    if value in products:
        return value
    matches = product_aliases.get(value.casefold(), ())
    if not matches:
        return value  # A previously unknown style may have an explicit manual mapping.
    require(len(matches) == 1, f'款号大小写有歧义，请输入报告中的完整款号：{value}')
    return matches[0]


def _report_skus(catalog):
    parents = {}
    for row in catalog['records']:
        if row.get('sku_role') == 'parent':
            # A parent has the exact product SKU and no variant suffix.
            sku = row['seller_sku']
            parents.setdefault(sku, []).append(row)
    if catalog['source'].get('mode') == 'incremental':
        # Incremental imports may keep a parent change only in the report issues.
        for issue in catalog['issues']:
            sku = issue['seller_sku']
            if sku in parents:
                parents[sku].append({'asin': issue['asin'], 'usable': issue['reasons'] == ['unparsed_product_color']})
    return parents, asin_ownership.report_owners(catalog)


def _parent_asin(product, rows):
    require(rows, f'报告中找不到与款号同名的父体 SKU：{product}')
    asins = {row['asin'] for row in rows}
    require(len(asins) == 1 and all(row['usable'] for row in rows),
            f'父体 SKU 的 ASIN 无效或不唯一，请核对报告：{product}')
    asin, = asins
    return asin


def _saved_mapping(workspace, catalog, report, product):
    path = sku_review.saved_path(workspace, report['version'], product)
    if not path.exists():
        report['saved_mappings'][product] = None
        return None
    try:
        saved, digest = read_verified_input(path, asin_ownership.read_saved, catalog['version'], product)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise InputError('本款已保存的 ASIN 对应表无法核对，请重新检查') from exc
    report['saved_mappings'][product] = digest
    return saved


def _check_incremental_sources(catalog, product, parent, mapping, manual):
    # An increment can carry forward rows from snapshots created before SKU classification.
    inherited = [row for row in catalog['records']
                 if row.get('source_cleaner_schema', 0) < catalog_data.SKU_RULES_SCHEMA
                 and (row['spu'] == product or row['seller_sku'] == product or row.get('variant_product') == product)]
    if not inherited:
        return
    try:
        if manual:
            catalog_data.require_temporary_asin_ownership(catalog, product, mapping)
        else:
            catalog_data.require_output_catalog(catalog, product)
        # The child checks above don't verify parent rows or manually approved review candidates.
        selected = {asin for values in mapping.values() for asin in values}
        selected.add(parent)
        for row in inherited:
            if row.get('sku_role') in ('parent', 'review') and row['asin'] in selected:
                catalog_data._verify_legacy_asins(
                    row['source_path'], row['source_sha256'], row.get('source_selection'), [row],
                    first_sheet=row.get('source_first_sheet', False), verify_sku=True)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise InputError('增量报告含无法核验的旧 SKU，请重新导入完整商品报告') from exc


def _product_group(workspace, catalog, report, product, parents, owners, *, saved_owners=None):
    saved = _saved_mapping(workspace, catalog, report, product)
    require(saved or product in catalog['products'], f'报告中找不到款号：{product}')
    manual_colors = catalog_data.manual_mapping_required(catalog, product)
    # A manual color assignment may cover only the photos the user edited.
    # For white images the entire report, including its unresolved rows, is authoritative.
    use_saved = bool(saved) and not manual_colors
    parent = (saved.get('parent_asin') if use_saved else None) or _parent_asin(product, parents.get(product))
    require(ASIN_PATTERN.fullmatch(parent), f'父体 SKU 的 ASIN 无效，请核对报告：{product}')
    asin_ownership.require_parent_ownership(owners, product, parent)
    pending = saved['pending'] if use_saved else sku_review.group_items(catalog_data.review_items(catalog, product))
    if pending:
        skus = [option['sku'] for item in pending[:3] for option in item['candidates']]
        details = '（' + '、'.join(skus[:3]) + '）' if skus else ''
        raise InputError(f"{pending[0]['reason']}{details}，共 {len(pending)} 项待核对")

    # All exceptions were checked above. White images need the ASIN set, not a color match.
    mapping = saved['mapping'] if use_saved else catalog['products'][product]['colors']
    if use_saved:
        catalog_data.require_temporary_asin_ownership(catalog, product, mapping)
    if catalog['source'].get('mode') == 'incremental':
        _check_incremental_sources(catalog, product, parent, mapping, use_saved)
    children = list(dict.fromkeys(asin for variants in mapping.values() for asin in variants))
    require(children, '该款号没有可用的子 ASIN')
    require(all(ASIN_PATTERN.fullmatch(asin) for asin in children), '报告包含无效的子 ASIN')
    require(parent not in children, f'父体和子体使用同一个 ASIN：{parent}')
    if manual_colors:
        original = catalog_data.manual_mapping_rows(catalog, product)
        require(all(row['usable'] and row['sku_role'] == 'child' for row in original)
                and {row['asin'] for row in original} == set(children),
                '完整子体清单与报告索引不同，请重新导入完整报告')
        if saved:
            saved_children = {asin for variants in saved['mapping'].values() for asin in variants}
            require(saved.get('parent_asin') in (None, parent) and saved_children.issubset(children),
                    '已手动填写报告外的 ASIN，无法确认整款范围')
    asin_ownership.require_saved_ownership(workspace, catalog['version'], product, mapping, parent, owners=saved_owners)
    group = {'product': product, 'parent_asin': parent, 'asins': [parent, *children]}
    if manual_colors:
        group['manual_mapping_required'] = True
    return group


def _known_products(workspace):
    # Checking for pasted product codes is optional. Manual ASIN input also works offline
    # with no usable report, e.g. when recovering an old workspace.
    try:
        catalog, _ = catalog_data.current_catalog(workspace)
    except (OSError, ValueError, KeyError, TypeError):
        return set()
    return {product.upper() for product in catalog['products']}


def _manual_selection(workspace, requested, confirm_asins):
    known = set() if confirm_asins else _known_products(workspace)
    seen, asins, problems = set(), [], []
    for value in requested:
        asin = value.upper() if value.isascii() else value
        if asin in seen:
            continue
        seen.add(asin)
        if asin in known:
            problems.append({'input': value, 'looks_like_product': True, 'message': '与已知款号相同'})
        elif not ASIN_PATTERN.fullmatch(asin):
            problems.append({'input': value, 'message': 'ASIN 应为 10 位英文字母或数字'})
        else:
            asins.append(asin)
    groups = [{'product': None, 'asins': asins}] if asins else []
    return groups, problems, len(requested), len(requested) - len(seen), None


def _check_batch_parents(groups, problems):
    # Newly entered ASINs may have no prior claim in the report.
    parents = Counter(group['parent_asin'] for group in groups.values())
    children = {asin for group in groups.values() for asin in group['asins'][1:]}
    collision = {asin for asin, count in parents.items() if count > 1 or asin in children}
    if collision:
        for product, group in list(groups.items()):
            if collision.intersection(group['asins']):
                problems.append({'input': product, 'product': product, 'message': '本批父体 ASIN 与其他款号重复，请核对'})
                del groups[product]


def _selection(workspace, mode, values, *, confirm_asins=False):
    require(mode in ('product', 'asin'), '请选择按款号或指定 ASIN')
    require(type(confirm_asins) is bool and (not confirm_asins or mode == 'asin'),
            '只有指定 ASIN 时才能确认按 ASIN 处理')
    require(isinstance(values, str), '请输入款号或 ASIN，每行一个')
    requested = [value for value in re.split(r'[\s,，]+', values) if value]
    require(requested, '请至少输入一个款号或 ASIN')
    if mode == 'asin':
        return _manual_selection(workspace, requested, confirm_asins)

    catalog, report = _report(workspace)
    products = catalog['products']
    aliases = {}
    for product in products:
        aliases.setdefault(product.casefold(), []).append(product)
    parents, owners = _report_skus(catalog)
    saved_owners = asin_ownership.saved_owners(workspace, catalog['version'])

    seen_products, groups, problems = set(), {}, []
    unique = dict.fromkeys(requested)
    duplicates = len(requested) - len(unique)
    for value in unique:
        product = None
        try:
            product = _match_product(products, aliases, value)
            if product in seen_products:
                duplicates += 1
                continue
            seen_products.add(product)
            groups[product] = _product_group(workspace, catalog, report, product, parents, owners,
                                             saved_owners=saved_owners)
        except InputError as exc:
            problem = {'input': value, 'message': str(exc)}
            if product:
                problem['product'] = product
                if catalog_data.manual_mapping_required(catalog, product):
                    problem.update(manual_asins_required=True, message=f'{exc}。请改用「指定 ASIN」')
            problems.append(problem)

    _check_batch_parents(groups, problems)
    report['ownership'] = _ownership_snapshot(groups.values(), saved_owners)
    return list(groups.values()), problems, len(requested), duplicates, report


def _ownership_snapshot(groups, owners):
    # Only records touching one of the confirmed ASINs can invalidate a batch.
    relevant = {asin for group in groups for asin in group['asins']}
    return _preview_checksum({asin: sorted((code, color or '') for code, color in claims)
                              for asin, claims in owners.items() if asin in relevant})


def _selected_slots(values):
    require(isinstance(values, list) and values, '请选择至少一个清算位置')
    numbers = [position(value) for value in values]
    require(len(set(numbers)) == len(numbers), '清算位置重复，请核对')
    return [slot(number) for number in sorted(numbers)]


def _entries(plan):
    source = Path(plan['template']['path'])
    evidence = {key: plan['template_receipt'][key] for key in ('file_id', 'size', 'sha256')}
    asins = dict.fromkeys(asin for group in plan['groups'] for asin in group['asins'])
    return [
        {**evidence, 'source': source.name, 'target': f'{asin}.{position}{source.suffix.lower()}'}
        for asin in asins
        for position in plan['slots']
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
def _hold_report(workspace, report, groups):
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
            # Hold the same directory transaction as a manual save until the
            # output is published. Checking only this product misses new owners.
            lock = sku_review.saved_path(workspace, version, '')
            lock.parent.mkdir(parents=True, exist_ok=True)
            handles.enter_context(transaction(lock))
            owners = asin_ownership.saved_owners(workspace, version)
            require(_ownership_snapshot(groups, owners) == report['ownership'], message)
            for product, digest in report.get('saved_mappings', {}).items():
                path = sku_review.saved_path(workspace, version, product)
                if digest is None:
                    require(not path.exists(), message)
                else:
                    mapping = handles.enter_context(open_stable_reader(path))
                    require(hashlib.file_digest(mapping, 'sha256').hexdigest() == digest, message)
        except (OSError, ValueError) as exc:
            raise InputError(message) from exc
        yield


def _preview_checksum(plan):
    return hashlib.sha256(json.dumps(plan, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def preview(workspace, *, mode, values, template=None, output_root=None, confirm_asins=False, slots=None):
    workspace = local_input_path(workspace)
    selected = list(SLOTS) if slots is None else _selected_slots(slots)
    public_template, template_receipt = _template_snapshot(template)
    groups, problems, input_count, duplicate_count, report = _selection(workspace, mode, values, confirm_asins=confirm_asins)
    output = _output_root(workspace, output_root)
    plan = {
        'format_version': PREVIEW_VERSION, 'mode': mode, 'template': public_template,
        'template_receipt': template_receipt, 'report': report, 'groups': groups,
        'output_root': str(output), 'output_root_id': preview_output_id(output),
        'problems': problems, 'input_count': input_count, 'duplicate_count': duplicate_count,
        'slots': selected,
    }
    entries = _entries(plan)
    batches = archive_stage.split_entries(entries)
    plan.update(
        preview_id=None, asin_count=len(entries) // len(selected), image_count=len(entries), zip_count=len(batches),
    )
    if entries and not problems:
        preview_id = uuid.uuid4().hex
        plan['preview_id'] = preview_id
        plan['delivery_name'] = f'{TITLE}-{datetime.now():%Y%m%d-%H%M%S}-{preview_id[:12]}'
        records = _record_folder(workspace, preview_id)
        with _hold_report(workspace, report, groups):
            records.mkdir(parents=True)
            create_owned_json(records / 'preview.json', {**plan, 'checksum': _preview_checksum(plan)})
    return {key: value for key, value in plan.items()
            if key not in {'format_version', 'template_receipt', 'report', 'output_root_id', 'delivery_name'}}


def _load_plan(records, preview_id):
    path = archive_stage.output_entry(records / 'preview.json')
    require(path.is_file(), '找不到清算预览，请重新预览')
    plan = confirmed_preview(load_json(path), preview_id)
    if plan.get('format_version') == PREVIEW_VERSION:
        checksum = plan.pop('checksum', None)
        require(checksum == _preview_checksum(plan) and _selected_slots(plan.get('slots')) == plan['slots'],
                '清算预览记录已变化，请重新预览')
    else:
        # Versions 1 and 2 always wrote all nine positions, regardless of the UI.
        require(plan.get('format_version') in (1, 2) and plan.get('slots') == list(SLOTS),
                '清算预览版本或位置无效，请重新预览')
    require(not plan['problems'] and plan['groups']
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
    report = plan['report']
    if report and 'ownership' not in report:
        # Unpublished legacy previews predate the checks for review candidates
        # and cross-product edits. Revalidate their original parent/child sets.
        products = ' '.join(group['product'] for group in plan['groups'])
        groups, problems, _, _, current = _selection(workspace, 'product', products)
        require(not problems and groups == plan['groups'] and current['version'] == report['version'],
                '清算归属规则已更新，请重新预览')
        report = {**report, 'ownership': current['ownership']}
    with _hold_report(workspace, report, plan['groups']):
        # Check the report before doing I/O for the batch. The report is held again
        # at publication so an update during a long build can invalidate it.
        pass

    with _hold_template(plan) as (_, verify):
        @contextmanager
        def publication():
            verify()
            with _hold_report(workspace, report, plan['groups']):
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
    return {**{key: plan[key] for key in ('preview_id', 'asin_count', 'image_count', 'zip_count', 'slots')},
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
                    require(plan['format_version'] >= 2, '清算规则已更新，请重新预览')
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
