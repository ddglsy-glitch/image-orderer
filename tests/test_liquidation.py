"""Exercise liquidation packaging through the public CLI and local HTTP service."""
from contextlib import redirect_stdout
from http.client import HTTPConnection
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/scripts'))
import catalog_data
import liquidation
import sku_review
from local_app_v34 import LocalServer
from session_v34 import Sessions
import workflow_v34


SLOTS = ['MAIN', *(f'PT{number:02d}' for number in range(1, 9))]
REPORT_ROWS = [
    ('AA1', 'B000000010'),
    ('AA1-Red-S', 'B000000011'),
    ('AA1-Red-M', 'B000000012'),
    ('AA1-Blue-S', 'B000000013'),
    ('BB2', 'B000000020'),
    ('BB2-Black-S', 'B000000021'),
    ('ZZ9', 'B000000090'),
    ('ZZ9-White-S', 'B000000091'),
]


class DesktopWorkflowCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix='图序 清算合成-'))).resolve()
        self.workspace = self.root / 'workspace'
        self.output = self.root / '图包输出'
        self.output.mkdir()
        self.default = self.root / '.local' / 'templates' / '默认白图.jpg'
        self.default.parent.mkdir(parents=True)
        self.custom = self.root / '自定义粉图.png'
        Image.new('RGB', (17, 23), 'white').save(self.default)
        Image.new('RGB', (19, 21), 'pink').save(self.custom)
        self.enterContext(patch.object(liquidation, 'DEFAULT_TEMPLATE', self.default))
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.root / 'state')))

    def cli(self, *args, expect=0):
        argument_vector = ['workflow_v34.py', '--workspace', str(self.workspace), *map(str, args)]
        output = StringIO()
        with patch.object(sys, 'argv', argument_vector), redirect_stdout(output):
            status = workflow_v34.main()
        self.assertEqual(status, expect, output.getvalue()[:1200])
        return json.loads(output.getvalue())

    def activate_report(self, rows=REPORT_ROWS, *, asin_header='child-asin'):
        report = self.root / '合成商品报告.csv'
        report.write_text(f'seller-sku,{asin_header},parent-asin\n' + '\n'.join(
            f'{sku},{asin},B000000999' for sku, asin in rows
        ), encoding='utf-8')
        preview = self.cli('report-preview', '--source', report)
        self.cli('report-apply', '--preview-id', preview['preview_id'])

    def start_server(self, picker=None):
        self.server = LocalServer(self.workspace, picker=picker)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .01})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, path, body=None, *, method='POST', authenticated=True):
        headers = {'Content-Type': 'application/json'}
        if authenticated:
            headers['X-Glassbox-Token'] = self.server.token
        connection = HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
        try:
            connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
            response = connection.getresponse()
            content = response.read()
            content_type = response.getheader('Content-Type')
            return response.status, json.loads(content) if content_type.startswith('application/json') else content
        finally:
            connection.close()


class LiquidationTests(DesktopWorkflowCase):
    def check_archives(self, result, asins, template, *, parts=1, slots=SLOTS):
        self.assertEqual(result['asin_count'], len(asins))
        self.assertEqual(result['slots'], slots)
        self.assertEqual(result['image_count'], len(asins) * len(slots))
        self.assertEqual(result['zip_count'], parts)
        self.assertEqual(len(result['archives']), parts)
        delivery = Path(result['output_dir'])
        self.assertEqual(delivery.parent, self.output)
        expected_names = {f'{asin}.{slot}{template.suffix}' for asin in asins for slot in slots}
        expected_bytes = template.read_bytes()
        observed_names = set()
        for part in result['archives']:
            archive_path = Path(part['path'])
            self.assertEqual(archive_path.parent, delivery)
            self.assertIn('清算', archive_path.name)
            self.assertEqual(part['bytes'], archive_path.stat().st_size)
            self.assertLess(part['bytes'], 900_000_000)
            with ZipFile(archive_path) as archive:
                self.assertIsNone(archive.testzip())
                self.assertEqual(part['count'], len(archive.namelist()))
                self.assertLessEqual(part['count'], 1000)
                for name in archive.namelist():
                    self.assertNotIn(name, observed_names)
                    observed_names.add(name)
                    self.assertEqual(archive.read(name), expected_bytes, name)
        self.assertEqual(observed_names, expected_names)
        self.assertEqual({path.suffix for path in delivery.iterdir()}, {'.zip'})

    def test_cli_multiline_products_zip_parents_and_children_and_preserve_current_draft(self):
        self.activate_report()
        self.cli('settings', '--output-root', self.output)
        original = self.root / 'AA1'
        original.mkdir()
        picture = original / 'Red-1.jpg'
        Image.new('RGB', (13, 11), 'red').save(picture)
        before = picture.read_bytes()
        session_id = self.cli('open', '--root', original)['session_id']
        draft_file = Sessions(self.workspace).file(session_id)
        saved_draft = draft_file.read_bytes()

        preview = self.cli('liquidation-preview', '--product', ' AA1\r\n\t BB2，  ', '--product', 'AA1')
        self.assertEqual(preview['problems'], [])
        self.assertEqual(preview['slots'], SLOTS)
        self.assertEqual(preview['duplicate_count'], 1)
        self.assertEqual(preview['image_count'], 54)
        self.assertTrue(preview['template']['is_default'])
        self.assertEqual(preview['groups'], [
            {'product': 'AA1', 'parent_asin': 'B000000010',
             'asins': ['B000000010', 'B000000011', 'B000000012', 'B000000013']},
            {'product': 'BB2', 'parent_asin': 'B000000020', 'asins': ['B000000020', 'B000000021']},
        ])
        self.assertEqual(list(self.output.iterdir()), [])

        result = self.cli('liquidation-run', '--preview-id', preview['preview_id'])
        self.check_archives(result, ['B000000010', 'B000000011', 'B000000012', 'B000000013',
                                     'B000000020', 'B000000021'], self.default)
        self.assertEqual({path.name: path.read_bytes() for path in original.iterdir()}, {picture.name: before})
        self.assertEqual(draft_file.read_bytes(), saved_draft)

        ordinary = self.cli('slot-preview', '--session', session_id, '--slot', 'MAIN', '--color', 'Red',
                            '--output-root', self.output)
        task = self.cli('slot-run', '--preview-id', ordinary['preview_id'])
        with ZipFile(task['zip_files'][0]) as archive:
            self.assertEqual(set(archive.namelist()), {'B000000011.MAIN.jpg', 'B000000012.MAIN.jpg'})
            self.assertTrue(all(archive.read(name) == before for name in archive.namelist()))

    def test_http_product_liquidation_packages_225_images_for_one_parent_and_24_children(self):
        parent = 'B000000200'
        children = [f'B{number:09d}' for number in range(201, 225)]
        rows = [(f'CC3-Red-{size}', asin) for size, asin in zip(range(20, 44), children, strict=True)]
        self.activate_report([*rows, ('CC3', parent)], asin_header='asin1')
        self.start_server()
        status, preview = self.request('/api/liquidation/preview', {
            'mode': 'product', 'values': 'CC3', 'output_root': str(self.output),
        })
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview['problems'], [])
        self.assertEqual(preview['groups'], [{'product': 'CC3', 'parent_asin': parent,
                                              'asins': [parent, *children]}])
        self.assertEqual(preview['asin_count'], 25)
        self.assertEqual(preview['image_count'], 225)
        status, result = self.request('/api/liquidation/run', {'preview_id': preview['preview_id']})
        self.assertEqual(status, 200, result)
        self.check_archives(result, [parent, *children], self.default)

    def test_manual_asins_and_custom_picture_work_through_cli_web_handoff_without_report(self):
        picker_calls = []

        def pick(kind):
            picker_calls.append(kind)
            return str(self.custom)

        self.start_server(picker=pick)
        status, default = self.request('/api/liquidation/template', {})
        self.assertEqual(status, 200, default)
        self.assertTrue(default['is_default'])
        self.assertEqual(Path(default['path']), self.default)
        self.assertEqual((default['width'], default['height'], default['format']), (17, 23, 'JPEG'))
        status, selected = self.request('/api/liquidation/select', {})
        self.assertEqual(status, 200, selected)
        self.assertEqual(selected['path'], str(self.custom))
        self.assertEqual(picker_calls, ['liquidation'])
        status, custom = self.request('/api/liquidation/template', {'template': str(self.custom)})
        self.assertEqual(status, 200, custom)
        self.assertFalse(custom['is_default'])
        self.assertEqual((custom['width'], custom['height'], custom['format']), (19, 21, 'PNG'))
        status, denied = self.request(custom['thumbnail_url'], method='GET', authenticated=False)
        self.assertEqual(status, 400)
        self.assertIn('本机会话', denied['error'])
        status, thumbnail = self.request(custom['thumbnail_url'], method='GET')
        self.assertEqual(status, 200)
        with Image.open(BytesIO(thumbnail)) as image:
            self.assertEqual(image.size, (19, 21))
            self.assertEqual(image.getpixel((0, 0))[:3], (255, 192, 203))
        status, restored = self.request('/api/liquidation/template', {})
        self.assertEqual(status, 200, restored)
        self.assertTrue(restored['is_default'])

        preview = self.cli('liquidation-preview', '--asin', 'b000001234，B000005678',
                           '--asin', 'B000001234', '--template', self.custom, '--output-root', self.output)
        self.assertEqual(preview['duplicate_count'], 1)
        self.assertEqual(preview['asin_count'], 2)
        self.assertEqual(preview['groups'], [{'product': None, 'asins': ['B000001234', 'B000005678']}])
        self.assertFalse(preview['template']['is_default'])
        status, denied = self.request('/api/liquidation/run', authenticated=False)
        self.assertEqual(status, 400)
        self.assertIn('本机会话', denied['error'])
        self.assertEqual(list(self.output.iterdir()), [])
        status, result = self.request('/api/liquidation/run', {'preview_id': preview['preview_id']})
        self.assertEqual(status, 200, result)
        self.check_archives(result, ['B000001234', 'B000005678'], self.custom)
        self.assertEqual(self.cli('liquidation-run', '--preview-id', preview['preview_id']), result)
        self.assertEqual(list(self.output.iterdir()), [Path(result['output_dir'])])

    def test_http_preview_splits_the_confirmed_list_without_missing_or_repeating_slots(self):
        self.start_server()
        asins = [f'B{number:09d}' for number in range(112)]
        status, preview = self.request('/api/liquidation/preview', {
            'mode': 'asin', 'values': '\n'.join(asins), 'output_root': str(self.output),
        })
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview['image_count'], 1008)
        self.assertEqual(preview['zip_count'], 2)
        self.assertEqual(preview['problems'], [])
        result = self.cli('liquidation-run', '--preview-id', preview['preview_id'])
        self.check_archives(result, asins, self.default, parts=2)

    def test_selected_slots_are_frozen_for_parents_and_children_across_cli_and_http(self):
        self.activate_report()
        self.start_server()
        preview = self.cli('liquidation-preview', '--product', 'AA1', '--slot', 'PT06', '--slot', 'PT03',
                           '--output-root', self.output)
        self.assertEqual(preview['slots'], ['PT03', 'PT06'])
        self.assertEqual((preview['asin_count'], preview['image_count']), (4, 8))
        preview_id = preview['preview_id']
        self.cli('liquidation-run', '--preview-id', preview_id, '--slot', 'MAIN', expect=2)
        status, result = self.request('/api/liquidation/run', {'preview_id': preview_id, 'slots': ['MAIN']})
        self.assertEqual(status, 400, result)
        self.assertEqual(list(self.output.iterdir()), [])
        status, result = self.request('/api/liquidation/run', {'preview_id': preview_id})
        self.assertEqual(status, 200, result)
        self.check_archives(result, ['B000000010', 'B000000011', 'B000000012', 'B000000013'],
                            self.default, slots=['PT03', 'PT06'])
        self.assertEqual(self.cli('liquidation-run', '--preview-id', preview_id), result)

    def test_custom_image_manual_asins_count_and_split_only_selected_slots(self):
        self.start_server()
        asins = [f'B{number:09d}' for number in range(126)]
        for slots, parts in ((['MAIN'], 1), (SLOTS[1:], 2)):
            with self.subTest(slots=slots):
                status, preview = self.request('/api/liquidation/preview', {
                    'mode': 'asin', 'values': '\n'.join(asins + [asins[0]]), 'template': str(self.custom),
                    'output_root': str(self.output), 'slots': slots,
                })
                self.assertEqual(status, 200, preview)
                self.assertEqual(preview['duplicate_count'], 1)
                self.assertEqual(preview['zip_count'], parts)
                self.assertEqual(preview['image_count'], len(asins) * len(slots))
                result = self.cli('liquidation-run', '--preview-id', preview['preview_id'])
                self.check_archives(result, asins, self.custom, parts=parts, slots=slots)

    def test_invalid_or_empty_position_lists_never_default_to_all(self):
        self.start_server()
        for slots in (None, [], 'PT01', ['MAIN', 'MAIN'], ['PT09'], ['PT1'], ['MAIN', None], [1]):
            with self.subTest(slots=slots):
                status, error = self.request('/api/liquidation/preview', {
                    'mode': 'asin', 'values': 'B000000010', 'output_root': str(self.output), 'slots': slots,
                })
                self.assertEqual(status, 400, error)
        for args in (('--slot', ''), ('--slot', 'PT09'), ('--slot', 'MAIN', '--slot', 'MAIN')):
            self.cli('liquidation-preview', '--asin', 'B000000010', '--output-root', self.output, *args, expect=2)
        self.assertFalse((self.workspace / 'liquidation-previews').exists())
        self.assertEqual(list(self.output.iterdir()), [])

    def test_slot_edits_after_confirmation_are_rejected_even_if_counts_match(self):
        preview = self.cli('liquidation-preview', '--asin', 'B000000010', '--slot', 'PT03', '--output-root', self.output)
        preview_id = preview['preview_id']
        record = self.workspace / 'liquidation-previews' / preview_id / 'preview.json'
        plan = json.loads(record.read_text(encoding='utf-8'))
        plan['slots'] = ['PT06']
        record.write_text(json.dumps(plan), encoding='utf-8')
        error = self.cli('liquidation-run', '--preview-id', preview_id, expect=2)
        self.assertIn('请重新预览', error['error'])
        self.assertEqual(list(self.output.iterdir()), [])

    def test_v2_preview_retains_its_original_nine_positions(self):
        self.activate_report()
        preview = self.cli('liquidation-preview', '--product', 'BB2', '--output-root', self.output)
        preview_id = preview['preview_id']
        record = self.workspace / 'liquidation-previews' / preview_id / 'preview.json'
        legacy = json.loads(record.read_text(encoding='utf-8'))
        legacy.pop('checksum')
        legacy['format_version'] = 2
        record.write_text(json.dumps(legacy), encoding='utf-8')
        result = self.cli('liquidation-run', '--preview-id', preview_id)
        self.check_archives(result, ['B000000020', 'B000000021'], self.default)

    def test_asin_input_resembling_a_product_requires_explicit_intent(self):
        code = 'AA12345678'
        self.activate_report([(code, 'B000000010'), (code + '-Red-S', 'B000000011')])
        self.start_server()
        query = {'mode': 'asin', 'values': code.lower(), 'output_root': str(self.output)}
        status, warning = self.request('/api/liquidation/preview', query)
        self.assertEqual(status, 200, warning)
        self.assertTrue(warning['problems'][0]['looks_like_product'])
        self.assertIsNone(warning['preview_id'])
        self.assertFalse(warning['groups'])
        status, by_product = self.request('/api/liquidation/preview', {**query, 'mode': 'product'})
        self.assertEqual(status, 200, by_product)
        self.assertEqual(by_product['groups'][0]['asins'], ['B000000010', 'B000000011'])

        self.cli('liquidation-preview', '--asin', code, '--output-root', self.output, expect=2)
        explicit = self.cli('liquidation-preview', '--asin', code, '--confirm-asins', '--output-root', self.output)
        self.check_archives(self.cli('liquidation-run', '--preview-id', explicit['preview_id']),
                            [code], self.default)
        status, invalid = self.request('/api/liquidation/preview', {**query, 'confirm_asins': 'false'})
        self.assertEqual(status, 400, invalid)

    def test_version_priority_and_excluded_skus_allow_complete_products_only(self):
        self.activate_report([*REPORT_ROWS,
                              ('AA1-Red-S-MFN', 'B000000011'),
                              ('AA1-Red-M-MFN', 'B000000040'),
                              ('AA1-Red-M-T01', 'B000000041'),
                              ('AA1-Red-M-T01-MFN', 'B000000041'),
                              ('AA1-Blue-S-T02-MFN', 'B000000042'),
                              ('BB2-Black-L-T02', 'B000000025'),
                              ('ZZ9-White-S-1', 'B000000095')], asin_header='asin1')
        self.start_server()
        query = {'mode': 'product', 'values': 'BB2 AA1 ZZ9', 'output_root': str(self.output)}
        status, response = self.request('/api/liquidation/preview', query)
        self.assertEqual(status, 200, response)
        self.assertIsNone(response['preview_id'])
        issues = {issue['product']: issue['message'] for issue in response['problems']}
        self.assertEqual(issues.keys(), {'BB2', 'ZZ9'})
        self.assertIn('T02', issues['BB2'])
        self.assertIn('ZZ9-White-S-1', issues['ZZ9'])
        self.assertEqual([group['product'] for group in response['groups']], ['AA1'])
        status, ready = self.request('/api/liquidation/preview', {**query, 'values': 'AA1'})
        self.assertEqual(status, 200, ready)
        self.assertTrue(ready['preview_id'])
        status, result = self.request('/api/liquidation/run', {'preview_id': ready['preview_id']})
        self.assertEqual(status, 200, result)
        self.check_archives(result, ['B000000010', 'B000000011', 'B000000041', 'B000000013'], self.default)

    def test_manually_saved_mapping_changes_invalidate_a_product_preview(self):
        self.activate_report()
        preview = self.cli('liquidation-preview', '--product', 'AA1', '--output-root', self.output)
        version = self.cli('status')['catalog']['version']
        saved = sku_review.saved_path(self.workspace, version, 'AA1')
        saved.parent.mkdir(exist_ok=True, parents=True)
        saved.write_text('{}', encoding='utf-8')
        stale = self.cli('liquidation-run', '--preview-id', preview['preview_id'], expect=2)
        self.assertIn('重新预览', stale['error'])
        self.assertEqual(list(self.output.iterdir()), [])

    def test_only_full_manual_resolution_of_t02_can_publish_a_complete_style(self):
        self.activate_report([*REPORT_ROWS, ('AA1-Red-M-T02', 'B000000031'),
                              ('AA1-Blue-S-T02', 'B000000032')], asin_header='asin1')
        self.start_server()
        query = {'product': 'AA1', 'manual': True}
        for remaining, color, asin in [(1, 'Red', 'B000000031'), (0, 'Blue', 'B000000013')]:
            status, selection = self.request('/api/sku-review', query)
            self.assertEqual(status, 200, selection)
            self.assertEqual(len(selection['pending']), remaining + 1)
            group = next(item for item in selection['pending'] if item['color'] == color)
            choice = {'color': color, 'asin': asin}
            status, result = self.request('/api/sku-choose', {
                **query, 'token': selection['token'], 'answers': {group['id']: choice}, 'save': True,
            })
            self.assertEqual(status, 200, result)
            preview = self.cli('liquidation-preview', '--product', 'AA1',
                               '--output-root', self.output, expect=2 if remaining else 0)
            if remaining:
                self.assertIsNone(preview['preview_id'])
                self.assertIn('Blue-S-T02', preview['problems'][0]['message'])
                self.assertNotIn('Red-M-T02', preview['problems'][0]['message'])
        result = self.cli('liquidation-run', '--preview-id', preview['preview_id'])
        self.check_archives(result, ['B000000010', 'B000000011', 'B000000031', 'B000000013'], self.default)

    def test_saved_product_outside_report_can_be_selected_with_manual_parent(self):
        self.activate_report()
        self.start_server()
        query = {'product': 'CC3', 'manual': True}
        status, context = self.request('/api/sku-review', query)
        self.assertEqual(status, 200, context)
        status, result = self.request('/api/sku-choose', {
            **query, 'token': context['token'], 'save': True, 'parent_asin': 'B000000050',
            'extra': [{'color': 'White', 'asin': 'B000000051'}],
        })
        self.assertEqual(status, 200, result)
        preview = self.cli('liquidation-preview', '--product', 'CC3', '--output-root', self.output)
        self.assertEqual(preview['groups'][0]['parent_asin'], 'B000000050')
        self.assertEqual(preview['groups'][0]['asins'], ['B000000050', 'B000000051'])
        self.check_archives(self.cli('liquidation-run', '--preview-id', preview['preview_id']),
                            ['B000000050', 'B000000051'], self.default)

    def test_manually_entered_parents_cannot_collide_on_save_or_in_legacy_mappings(self):
        self.activate_report()
        self.start_server()
        for product, asin in [('CC3', 'B000000051'), ('DD4', 'B000000052')]:
            query = {'product': product, 'manual': True}
            status, context = self.request('/api/sku-review', query)
            self.assertEqual(status, 200, context)
            status, result = self.request('/api/sku-choose', {
                **query, 'token': context['token'], 'save': True, 'parent_asin': 'B000000050',
                'extra': [{'color': 'White', 'asin': asin}],
            })
            if product == 'CC3':
                self.assertEqual(status, 200, result)
            else:
                self.assertEqual(status, 400, result)
                self.assertIn('CC3', result['error'])
                # Recreate a mapping saved by the earlier version, which allowed
                # the duplicate parent until both products were in the same batch.
                path = sku_review.saved_path(self.workspace, context['version'], product)
                self.assertFalse(path.exists())
                saved = {'product': product, 'version': context['version'], 'parent_asin': 'B000000050',
                         'mapping': {'White': [asin]}, 'pending': []}
                path.write_text(json.dumps({**saved, 'checksum': sku_review._digest(saved)}), encoding='utf-8')
        preview = self.cli('liquidation-preview', '--product', 'CC3 DD4 AA1', '--output-root', self.output, expect=2)
        self.assertIsNone(preview['preview_id'])
        self.assertEqual([item['product'] for item in preview['problems']], ['CC3', 'DD4'])
        self.assertEqual([item['product'] for item in preview['groups']], ['AA1'])

    def test_report_and_manual_parents_cannot_claim_other_styles_review_children(self):
        self.activate_report([('AA1', 'B000000022'), ('AA1-Red-S', 'B000000011'),
                              ('BB2-Green-M-T02', 'B000000022'), ('CC3-Blue-S', 'B000000031'),
                              ('DD4', 'B000000040'), ('DD4-Black-S', 'B000000041')])
        preview = self.cli('liquidation-preview', '--product', 'AA1 DD4', '--output-root', self.output, expect=2)
        self.assertIsNone(preview['preview_id'])
        self.assertIn('父体 ASIN B000000022', preview['problems'][0]['message'])
        self.assertEqual([group['product'] for group in preview['groups']], ['DD4'])
        self.start_server()
        query = {'product': 'CC3', 'manual': True}
        status, selection = self.request('/api/sku-review', query)
        self.assertEqual(status, 200, selection)
        status, result = self.request('/api/sku-choose', {
            **query, 'token': selection['token'], 'save': True, 'parent_asin': 'B000000022',
        })
        self.assertEqual(status, 400, result)
        self.assertIn('父体 ASIN', result['error'])
        self.assertFalse(sku_review.saved_path(self.workspace, selection['version'], 'CC3').exists())
        self.assertEqual(list(self.output.iterdir()), [])

    def test_partial_manual_color_table_cannot_shrink_white_image_scope(self):
        rows = [('AA1', 'B000000010'), ('AA1-Blue-S', 'B000000011'),
                ('AA1-A-Blue-S', 'B000000012'), ('AA1-G-Blue-S', 'B000000013'),
                ('AA1-K-Blue-S', 'B000000014'), ('AA1-K-Blue-S-MFN', 'B000000015')]
        self.activate_report([*REPORT_ROWS[4:], *rows])
        self.start_server()
        query = {'product': 'AA1', 'manual': True}
        status, selection = self.request('/api/sku-review', query)
        self.assertEqual(status, 200, selection)
        self.assertTrue(selection['manual_only'])
        status, saved = self.request('/api/sku-choose', {
            **query, 'token': selection['token'], 'save': True,
            'extra': [{'color': 'Pattern A', 'asin': 'B000000012'}],
        })
        self.assertEqual(status, 200, saved)
        preview = self.cli('liquidation-preview', '--product', 'AA1', '--slot', 'PT03', '--output-root', self.output)
        self.assertTrue(preview['groups'][0]['manual_mapping_required'])
        self.assertEqual(preview['asin_count'], 5)
        result = self.cli('liquidation-run', '--preview-id', preview['preview_id'])
        self.check_archives(result, [row[1] for row in rows[:-1]], self.default, slots=['PT03'])

    def test_manual_color_style_with_unclear_asins_suggests_direct_entry(self):
        variants = [('AA1-Blue-S', 'B000000011'), ('AA1-A-Blue-S', 'B000000012')]
        for extras in ([], [('AA1', 'B000000010'), ('AA1-A-Blue-M-T02', 'B000000013')]):
            with self.subTest(extras=extras):
                self.activate_report([*REPORT_ROWS[4:], *variants, *extras])
                preview = self.cli('liquidation-preview', '--product', 'AA1 ZZ9',
                                   '--output-root', self.output, expect=2)
                self.assertIsNone(preview['preview_id'])
                self.assertTrue(preview['problems'][0]['manual_asins_required'])
                self.assertIn('指定 ASIN', preview['problems'][0]['message'])
                self.assertEqual([group['product'] for group in preview['groups']], ['ZZ9'])

    def test_legacy_report_needs_reimport_for_products_but_manual_asins_are_still_available(self):
        with patch.object(catalog_data, 'CLEANER_SCHEMA', catalog_data.SKU_RULES_SCHEMA - 1):
            self.activate_report()
        result = self.cli('liquidation-preview', '--product', 'AA1', '--output-root', self.output, expect=2)
        self.assertIn('重新导入', result['error'])
        manual = self.cli('liquidation-preview', '--asin', 'B000000011', '--output-root', self.output)
        self.assertTrue(manual['preview_id'])

    def test_incremental_report_retaining_an_old_parent_rechecks_its_source(self):
        with patch.object(catalog_data, 'CLEANER_SCHEMA', 3):
            self.activate_report([('AA1', 'B000000010'), ('AA1-Red-S', 'B000000011')], asin_header='asin1')
        delta = self.root / '更新子体.csv'
        delta.write_text('seller-sku,asin1\nAA1-Red-S,B000000012\n', encoding='utf-8')
        self.cli('catalog', '--incremental', '--source', delta)
        args = ('liquidation-preview', '--product', 'AA1', '--output-root', self.output)
        preview = self.cli(*args)
        self.assertEqual(preview['groups'][0]['asins'], ['B000000010', 'B000000012'])
        (self.root / '合成商品报告.csv').unlink()
        invalid = self.cli(*args, expect=2)
        self.assertIsNone(invalid['preview_id'])
        self.assertIn('重新导入完整商品报告', invalid['problems'][0]['message'])
        self.assertTrue(self.cli('liquidation-preview', '--asin', 'B000000012',
                                 '--output-root', self.output)['preview_id'])

    def test_invalid_input_and_conflict_never_produce_a_partial_confirmation(self):
        self.activate_report([*REPORT_ROWS, ('BB2-Black-L', 'B000000011')])
        self.cli('settings', '--output-root', self.output)
        bad = self.cli('liquidation-preview', '--asin', 'B000001234, invalid', expect=2)
        self.assertFalse(bad.get('preview_id'))
        self.assertEqual({issue['input'] for issue in bad['problems']}, {'invalid'})

        bad = self.cli('liquidation-preview', '--product', 'AA1, ZZ9，missing', expect=2)
        self.assertFalse(bad.get('preview_id'))
        self.assertEqual({issue['input'] for issue in bad['problems']}, {'AA1', 'missing'})
        self.assertTrue(all(issue['message'] for issue in bad['problems']))
        self.start_server()
        status, invalid = self.request('/api/liquidation/preview', {
            'mode': 'product', 'values': 'AA1\nZZ9\nmissing',
        })
        self.assertEqual(status, 200, invalid)
        self.assertFalse(invalid.get('preview_id'))
        self.assertEqual(invalid['problems'], bad['problems'])
        self.assertEqual(list(self.output.iterdir()), [])

    def test_product_liquidation_blocks_missing_or_conflicting_parent_and_unresolved_child(self):
        variants = [('AA1-Red-S', 'B000000011'), ('BB2', 'B000000020'), ('BB2-Black-S', 'B000000021')]
        for parent_and_problem_rows, message in (
            ([], '父体'),
            ([('AA1', 'B000000010'), ('AA1', 'B000000018')], '父体'),
            ([('AA1', 'B000000011')], '父体'),
            ([('AA1', 'B000000010'), ('AA1-L', 'B000000019')], '无法确认归属的 SKU'),
        ):
            with self.subTest(rows=parent_and_problem_rows):
                self.activate_report([*variants, *parent_and_problem_rows], asin_header='asin1')
                preview = self.cli('liquidation-preview', '--product', 'AA1 BB2',
                                   '--output-root', self.output, expect=2)
                self.assertIsNone(preview['preview_id'])
                self.assertEqual([issue['input'] for issue in preview['problems']], ['AA1'])
                self.assertIn(message, preview['problems'][0]['message'])
                self.assertEqual([group['product'] for group in preview['groups']], ['BB2'])
                self.assertEqual(list(self.output.iterdir()), [])

    def test_incremental_conflicts_do_not_publish_an_ambiguous_parent(self):
        delta = self.root / '增量商品报告.csv'
        for conflicts in (
            [('AA1-Blue-M', 'B000000010'), ('AA1-Blue-M', 'B000000018')],
            [('AA1', 'B000000018')],
        ):
            with self.subTest(conflicts=conflicts):
                self.activate_report()
                delta.write_text('seller-sku,asin1\nBB2-Black-S,B000000022\n' + '\n'.join(
                    f'{sku},{asin}' for sku, asin in conflicts), encoding='utf-8')
                self.cli('catalog', '--incremental', '--source', delta)
                preview = self.cli('liquidation-preview', '--product', 'AA1 BB2',
                                   '--output-root', self.output, expect=2)
                self.assertIsNone(preview['preview_id'])
                self.assertEqual([issue['input'] for issue in preview['problems']], ['AA1'])
                self.assertIn('父体', preview['problems'][0]['message'])
                self.assertEqual([group['product'] for group in preview['groups']], ['BB2'])

    def test_pending_legacy_product_preview_requires_a_fresh_preview_with_the_parent(self):
        self.activate_report()
        preview = self.cli('liquidation-preview', '--product', 'AA1', '--output-root', self.output)
        preview_id = preview['preview_id']
        record = self.workspace / 'liquidation-previews' / preview_id / 'preview.json'
        legacy = json.loads(record.read_text(encoding='utf-8'))
        group = legacy['groups'][0]
        group['asins'].remove(group.pop('parent_asin'))
        legacy['asin_count'] = len(group['asins'])
        legacy['image_count'] = len(group['asins']) * len(SLOTS)
        record.write_text(json.dumps(legacy, ensure_ascii=False), encoding='utf-8')

        result = self.cli('liquidation-run', '--preview-id', preview_id, expect=2)
        self.assertIn('请重新预览', result['error'])
        self.assertEqual(list(self.output.iterdir()), [])

    def test_pre_classification_plan_cannot_publish_but_completed_delivery_is_accessible(self):
        self.activate_report()
        for already_published in (False, True):
            with self.subTest(already_published=already_published):
                preview = self.cli('liquidation-preview', '--product', 'AA1', '--output-root', self.output)
                preview_id = preview['preview_id']
                if already_published:
                    result = self.cli('liquidation-run', '--preview-id', preview_id)
                record = self.workspace / 'liquidation-previews' / preview_id / 'preview.json'
                legacy = json.loads(record.read_text(encoding='utf-8'))
                legacy['format_version'] = 1
                legacy['report'].pop('saved_mappings')
                record.write_text(json.dumps(legacy, ensure_ascii=False), encoding='utf-8')
                if already_published:
                    self.assertEqual(self.cli('liquidation-run', '--preview-id', preview_id), result)
                    self.assertEqual(liquidation.finished_output(self.workspace, preview_id), Path(result['output_dir']))
                else:
                    stale = self.cli('liquidation-run', '--preview-id', preview_id, expect=2)
                    self.assertIn('重新预览', stale['error'])

    def test_mutated_template_or_changed_report_requires_a_fresh_preview(self):
        self.activate_report()
        self.cli('settings', '--output-root', self.output)
        preview = self.cli('liquidation-preview', '--product', 'AA1')
        self.activate_report([*REPORT_ROWS, ('AA1-Red-L', 'B000000014')])
        report_error = self.cli('liquidation-run', '--preview-id', preview['preview_id'], expect=2)
        self.assertIn('报告', report_error['error'])
        self.assertEqual(list(self.output.iterdir()), [])

        preview = self.cli('liquidation-preview', '--asin', 'B000001234', '--template', self.custom)
        Image.new('RGB', (19, 21), 'purple').save(self.custom)
        template_error = self.cli('liquidation-run', '--preview-id', preview['preview_id'], expect=2)
        self.assertIn('图片', template_error['error'])
        self.assertEqual(list(self.output.iterdir()), [])

        preview = self.cli('liquidation-preview', '--asin', 'B000001234', '--template', self.custom)
        self.check_archives(self.cli('liquidation-run', '--preview-id', preview['preview_id']),
                            ['B000001234'], self.custom)

    def test_bundled_white_template_packages_nine_images_without_local_default(self):
        self.default.unlink()
        bundled = liquidation.BUNDLED_TEMPLATE
        with Image.open(bundled) as image:
            self.assertEqual((image.format, image.size), ('JPEG', (1244, 1610)))
            self.assertEqual(image.convert('RGB').getextrema(), ((255, 255),) * 3)

        preview = self.cli('liquidation-preview', '--asin', 'B000001234', '--output-root', self.output)
        template = preview['template']
        self.assertTrue(template['is_default'])
        self.assertEqual(Path(template['path']), bundled)
        self.assertEqual((template['width'], template['height']), (1244, 1610))
        self.check_archives(self.cli('liquidation-run', '--preview-id', preview['preview_id']),
                            ['B000001234'], bundled)

    def test_invalid_local_default_is_reported(self):
        self.default.write_bytes(b'invalid JPEG')
        result = self.cli('liquidation-preview', '--asin', 'B000001234',
                          '--output-root', self.output, expect=2)
        self.assertIn(self.default.name, result['error'])
        self.assertEqual(list(self.output.iterdir()), [])

    def test_mislabeled_picture_is_rejected_and_custom_bmp_works_without_defaults(self):
        wrong_extension = self.root / '文件类型不符.png'
        wrong_extension.write_bytes(self.default.read_bytes())
        self.default.unlink()
        args = ('liquidation-preview', '--asin', 'B000001234', '--output-root', self.output)
        with patch.object(liquidation, 'BUNDLED_TEMPLATE', self.root / '缺少的白图.jpg'):
            self.assertIn('默认纯白图', self.cli(*args, expect=2)['error'])
            self.assertIn('扩展名', self.cli(*args, '--template', wrong_extension, expect=2)['error'])
            self.assertEqual(list(self.output.iterdir()), [])
            bmp = self.root / '合成自定义模板.bmp'
            Image.new('RGB', (9, 10), 'pink').save(bmp)
            preview = self.cli(*args, '--template', bmp)
            self.check_archives(self.cli('liquidation-run', '--preview-id', preview['preview_id']),
                                ['B000001234'], bmp)


if __name__ == '__main__':
    unittest.main()
