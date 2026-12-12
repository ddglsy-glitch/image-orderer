"""Review a proposed filename order before it can become the latest draft.

Compare the actual assignments after color recovery. Never interpret the digits
in an arbitrary source filename as a previous slot.
"""
from collections import defaultdict
import hashlib
import json
from pathlib import Path

from catalog_data import color_spelling
from image_zip import InputError, require
from session_v3 import slot


class ReorderRequired(InputError):
    def __init__(self, review):
        self.review = review
        reason = ('原排图的图片缺失或发生变化。请恢复原文件再用 --resume 继续原草稿，'
                  if review['changed_files'] or review['missing_files']
                  else '按文件名重排会改变已保存的排图或范围。请用 --resume 继续原草稿，')
        super().__init__(reason + '或核对差异后用 --confirm-reorder 和本次 review_id 新建任务。')


def _identity(row):
    return tuple(row['file_id']), row['size'], row['sha256']


def _slot_key(row):
    if row['position'] is not None:
        return color_spelling(row['color']), row['position']
    return None


def _label(row, root):
    path = Path(row['source_path'])
    return path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)


def _source_changes(saved, proposed):
    # Same name is evidence for a warning only. It must never authorize a
    # replacement to inherit the old photo's slot, product or review.
    current = {Path(row['source_path']): row for row in proposed['files']}
    found = {_identity(row) for row in proposed['files']}
    changed, missing = [], []
    for old in saved['files']:
        row = current.get(Path(old['source_path']))
        if row is None:
            if old['position'] is not None and _identity(old) not in found:
                missing.append(_label(old, saved['root']))
        elif _identity(old) != _identity(row):
            changed.append({'file': _label(row, proposed['root']),
                            'content_changed': (old['size'], old['sha256']) != (row['size'], row['sha256']),
                            'identity_changed': tuple(old['file_id']) != tuple(row['file_id'])})
    return changed, missing


def _snapshot(session):
    # Row IDs and timestamps are generated anew when scanning. They cannot
    # identify the proposed order. Bind even unplaced files to this review.
    return (session['root'], session.get('root_file_id'), session.get('product'), session.get('catalog_version'),
            session.get('scope'), [(row['source_path'], _identity(row), row['color'], row['position'],
                                    row['supported'], row.get('color_candidates')) for row in session['files']])


def compare_layouts(saved, proposed):
    """Describe changed slots, retaining duplicate entries from older drafts."""
    before, after = defaultdict(list), defaultdict(list)
    sources = defaultdict(list)
    for state, groups in ((saved, before), (proposed, after)):
        for row in state['files']:
            key = _slot_key(row)
            if key:
                groups[key].append(row)
            if state is saved:
                sources[_identity(row)].append(row)

    # A photo pushed beyond PT08 would otherwise disappear from the slot
    # comparison when an entirely new file takes the ninth place.
    unplaced = [_label(row, proposed['root']) for row in proposed['files']
                if row['position'] is None and any(item['position'] is not None
                                                   for item in sources.get(_identity(row), ()))]
    changes = []
    for key in sorted(before.keys() | after.keys(), key=lambda pair: (pair[1], pair[0])):
        old, new = before[key], after[key]
        if list(map(_identity, old)) == list(map(_identity, new)):
            continue
        from_slots = []
        for row in new:
            matches = sources.get(_identity(row), [])
            for item in matches:
                label = slot(item['position']) if item['position'] is not None else '额外图'
                if item['color'] and color_spelling(item['color']) != key[0]:
                    label = item['color'] + ' ' + label
                from_slots.append(label)
        changes.append({'slot': slot(key[1]), 'color': (new or old)[0]['color'],
                        'before': [_label(row, saved['root']) for row in old],
                        'after': [_label(row, proposed['root']) for row in new], 'from_slots': from_slots})

    previous_scope = saved.get('scope') or {}
    scope_reset = previous_scope.get('mode') == 'colors'
    changed_files, missing_files = _source_changes(saved, proposed)
    # Filling an empty slot with a brand new file preserves the old assignments.
    # Replacing an occupied slot or promoting a previous extra does not.
    affected = any(change['before'] or change['from_slots'] for change in changes)
    if not (affected or unplaced or scope_reset or changed_files or missing_files):
        return None
    digest = json.dumps([saved['session_id'], saved['revision'], _snapshot(saved), _snapshot(proposed)],
                        sort_keys=True, separators=(',', ':')).encode()
    return {'review_id': hashlib.sha256(digest).hexdigest(), 'session_id': saved['session_id'],
            'changes': changes, 'unplaced': unplaced, 'changed_files': changed_files, 'missing_files': missing_files,
            'previous_colors': previous_scope.get('colors') if scope_reset else None,
            'product': proposed['product'], 'previous_product': saved['product'],
            'catalog_changed': saved.get('catalog_version') != proposed.get('catalog_version')}


def require_review(saved, proposed, confirmation):
    review = compare_layouts(saved, proposed)
    if confirmation is not None:
        require(review and confirmation == review['review_id'], '原草稿、图片或重排结果已变化，请重新打开目录核对')
    elif review:
        raise ReorderRequired(review)
