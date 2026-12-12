"""Resolve and freeze the color scope before any original-file operation."""
from __future__ import annotations
import copy
import os
import uuid
from pathlib import Path
from catalog_data import CATALOG_REQUIRED

import archive_stage
from catalog_data import color_spelling
from image_validation import require_image
import image_zip
from image_zip import require, color_key
from path_identity import local_input_path
from output_mapping import RETAINED_OUTPUT_VERSIONS, check_temporary_json_asins, preview_output_id
from rename_files import durable_json, require_movable_picture, valid_name
from session_v3 import (draft_root_id, existing_directory, new_archive_root, path_key, now, require_color_confirmation,
                        require_external_archive, require_output_outside_sources, slot)
from pipeline_v3 import exact_sibling_rename, in_scope
import scope_v32 as scopes


def batch_members(files, summary):
    processed = {row['id'] for row in summary}
    handled_colors = dict.fromkeys(row['color'] for row in summary)
    return {'processed_ids': [row['id'] for row in summary],
            'untouched_ids': [row['id'] for row in files if row['id'] not in processed],
            'handled_colors': list(handled_colors),
            'untouched_colors': list(dict.fromkeys(row['color'] for row in files if row['color'] not in handled_colors))}


def prepare(pipeline, session_id, action='package', *, output_root=None, scope=None,
            operation='organize', targets=None, mapping_override=None, mapping_path=None, expected_mapping_sha256=None,
            mapping_sheet=None, approved_state=None, expected_output_id=None):
    require(action in {'organize','package','images'} and operation in {'organize','rename-only'},'未知执行方式')
    require(operation!='rename-only' or action=='organize','高级替换仅负责改名')
    sessions = pipeline.sessions
    with sessions.lock:
        require(session_id not in sessions.busy,'任务正在执行')
        state = sessions.load(session_id)
        draft_before = None
        if approved_state is not None:
            require(all(approved_state[key] == state[key] for key in ('session_id', 'root', 'revision')),
                    '导出之后任务已有变化，请重新确认')
            draft_before, state = state, approved_state
        if hasattr(sessions, 'require_unique_layout'):
            sessions.require_unique_layout(state)
        root_id = draft_root_id(state)
        original_scope = sessions.allowed(state)
        sessions.require_recovered_sources(original_scope)
        sessions.verify(state)
        scope = scopes.normalize(scope if scope is not None else state['scope'],state,nonempty=True)
        rows = [r for r in state['files'] if scopes.includes(scope,r['color'])]
        require(rows,'所选颜色没有可处理的图片')
        root = Path(state['root'])
        output = None
        if action != 'organize':
            chosen = output_root or sessions.settings()['output_root']
            require(chosen,'请先选择输出目录')
            output = existing_directory(chosen, '输出目录不存在，请重新选择')
            output_id = preview_output_id(output, expected_output_id)
            require_output_outside_sources(output, root, original_scope)
        require(len({tuple(f['file_id']) for f in state['files']})==len(state['files']),'多张图片指向同一文件，无法安全整理')
        job_id = 'v3-' + uuid.uuid4().hex[:24]
        archive = new_archive_root(root, job_id)
        allowed = [str(p) for p in original_scope] + [str(archive)]
        desired = {}
        shared_rename_targets = {}
        selected = [r for r in rows if r['position'] is not None]
        if operation=='organize':
            for row in rows:
                require_color_confirmation(row)
            require(selected,'请至少选一张本次范围内的图片放入槽位')
            positions = set()
            for row in selected:
                n,color = row['position'],row['color']
                slot(n);valid_name(color)
                key = color_spelling(color), n
                require(key not in positions,'同色同位置有多张图片')
                positions.add(key)
                name = f"{color}-{n}{Path(row['source_path']).suffix}"
                valid_name(name)
                desired[row['id']] = str(root / Path(row['origin_relative']).parent / name)
            for row in rows:
                if row['id'] in desired:continue
                current = Path(row['source_path'])
                desired[row['id']] = str(archive / Path(row['origin_relative']).parent / current.name) if current.resolve().is_relative_to(root.resolve()) else row['source_path']
        else:
            require(isinstance(targets,list) and targets,'请勾选图片并输入替换规则')
            by_id = {r['id']:r for r in rows};seen=set()
            for target in targets:
                uid,name=target.get('id'),target.get('name')
                require(uid in by_id and uid not in seen,'高级替换包含重复、未知或范围外图片')
                require_color_confirmation(by_id[uid])
                seen.add(uid);valid_name(name)
                current = Path(by_id[uid]['source_path'])
                require(Path(name).suffix==current.suffix,'高级替换必须保留扩展名')
                destination = current.with_name(name)
                desired[uid] = str(destination)
                if str(current) != str(destination) and exact_sibling_rename(current, destination, original_scope):
                    shared_rename_targets[uid] = str(destination)
                    allowed.append(str(destination))
        entries,summary,destinations = [],[],set()
        moving = {path_key(r['source_path']) for r in rows if r['id'] in desired}
        for row in rows:
            if row['id'] not in desired:continue
            target=Path(desired[row['id']])
            key=path_key(target)
            require(key not in destinations,'多张图片将同名：'+target.name)
            require(key in moving or not os.path.lexists(target),'目标名被未处理文件占用：'+str(target))
            in_scope(target,allowed)
            destinations.add(key)
            if str(target)!=row['source_path']:
                require_movable_picture(Path(row['source_path']))
                entries.append({'id':row['id'],'old':row['source_path'],'new':str(target),'temporary':None,
                                **{k:row[k] for k in ('sha256','size','file_id')}})
            summary.append({'id':row['id'],'old':row['source_path'],'new':str(target),'color':row['color'],
                            'slot':slot(row['position']) if row['position'] else None,
                            'extra':row['position'] is None and operation=='organize'})
        require_external_archive(root, archive, entries)
        mapping,catalog_file,output_count,asin_count=None,None,0,0
        asin_by_color = {}
        if action!='organize':
            require(state['product'],'请输入款号或 seller SKU 后再输出')
            pipeline.product_provenance.check_product(state, selected_ids={row['id'] for row in selected})
            for row in selected:
                require_image(row['source_path'])
            colors=list(dict.fromkeys(r['color'] for r in selected))
            require(len({color_key(c) for c in colors}) == len(colors),
                    '所选颜色标准化后冲突，请先核对颜色，再生成图片或 ZIP')
            if mapping_override is None:
                require(state['catalog_version'], CATALOG_REQUIRED)
                mapping=scopes.mapping_for(sessions.catalog(state['catalog_version']),state['product'],scope,colors)
                catalog_file=str(sessions.workspace/'catalogs'/state['catalog_version']/'catalog.json')
            else:
                require(mapping_path,'临时映射需要记录其来源文件')
                mapping=mapping_override;catalog_file=str(local_input_path(mapping_path))
            if hasattr(sessions, 'check_mapping_colors'):
                sessions.check_mapping_colors(state, mapping, colors, '商品报告' if mapping_override is None else '临时映射')
            groups=[{'label':c,'order':[r['id'] for r in selected if r['color']==c]} for c in colors]
            normalized=scopes.normalize_mapping(mapping,groups,scope)
            if mapping_override is not None:
                check_temporary_json_asins(sessions, state, catalog_file, normalized)
            asin_by_color = {label: normalized[color_key(label)] for label in colors}
            asin_count=len({a for values in normalized.values() for a in values})
            estimates=[{'source':r['source_path'],'target':f"{asin}.{slot(r['position'])}{Path(r['source_path']).suffix.lower()}",'size':r['size']}
                       for r in selected for asin in normalized[color_key(r['color'])]]
            if action == 'package':
                archive_stage.split_entries(estimates)
            output_count=len(estimates)
        mapping_sha256=image_zip.local_input_digest(catalog_file) if catalog_file else None
        if expected_mapping_sha256 and catalog_file:
            require(mapping_sha256 == expected_mapping_sha256, '读取期间临时映射已变化，请重新预览')
        before=copy.deepcopy(state)
        before['root_file_id'] = root_id
        plan={'tool_version':pipeline.version,'preview_id':uuid.uuid4().hex,'job_id':job_id,'session_id':session_id,
              'revision':state['revision'],'action':'organize' if action=='organize' else 'package',
              'output_mode':'images' if action=='images' else 'zip','operation':operation,'root':state['root'],
              'archive_root':str(archive),'archive_location':str(archive),'allowed_roots':allowed,'created_at':now(),'entries':entries,
              'desired':desired,'summary':summary,'mapping':mapping,'catalog_file':catalog_file,
              'mapping_sha256':mapping_sha256,'output_count':output_count,
              'asin_count':asin_count,'asin_by_color':asin_by_color,'before':before,'scope':scope,
              **batch_members(state['files'], summary)}
        if draft_before is not None:
            plan['draft_before'] = draft_before
        if shared_rename_targets:
            plan['shared_rename_targets'] = shared_rename_targets
        if output:
            delivery=output/(state['product']+'_'+job_id);valid_name(delivery.name)
            require(not archive_stage.output_entry(delivery).exists(),'本批输出目录已存在，请重新预览')
            plan.update(output_root=str(output),output_root_id=output_id,delivery_root=str(delivery))
            if mapping_sheet is not None:
                plan['mapping_sheet'] = mapping_sheet
            if hasattr(pipeline, 'output_preview_revision'):
                if pipeline.version in RETAINED_OUTPUT_VERSIONS:
                    pipeline.validate_previous_mapping(plan, before)
                plan['output_preview_revision'] = pipeline.output_preview_revision
        durable_json(pipeline.previews/(plan['preview_id']+'.json'),plan)
        return plan


def package_order(state, scope):
    root=Path(state['root'])
    selected=[r for r in state['files'] if scopes.includes(scope,r['color']) and r['position'] is not None]
    records=[{'path':Path(r['source_path']).relative_to(root).as_posix(),'size':r['size'],'sha256':r['sha256'],
              'file_id':r['file_id'],'source_number':r['position']}
             for r in state['files'] if Path(r['source_path']).is_relative_to(root)]
    chosen={Path(r['source_path']).relative_to(root).as_posix() for r in selected}
    groups=[]
    for i,color in enumerate(dict.fromkeys(r['color'] for r in selected)):
        rows=sorted((r for r in selected if r['color']==color),key=lambda r:r['position'])
        paths=[Path(r['source_path']).relative_to(root).as_posix() for r in rows]
        groups.append({'id':f'g{i}','label':color,'order':paths,'excluded':[],'confirmed':True,'confirmed_at':now(),
                       'slots':{p:slot(r['position']) for p,r in zip(paths,rows)}})
    return {'format':'glassbox-image-order','format_version':2,'kind':'confirmed','operation':'pack-only',
            'folder_name':root.name,'product':state['product'],'catalog_version':state['catalog_version'],
            'files':records,'groups':groups,'untouched':[r['path'] for r in records if r['path'] not in chosen],
            'unmarked_policy':'keep'}
