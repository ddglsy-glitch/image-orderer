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
import liquidation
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


class LiquidationTests(unittest.TestCase):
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

    def check_archives(self, result, asins, template, *, parts=1):
        self.assertEqual(result['asin_count'], len(asins))
        self.assertEqual(result['image_count'], len(asins) * len(SLOTS))
        self.assertEqual(result['zip_count'], parts)
        self.assertEqual(len(result['archives']), parts)
        delivery = Path(result['output_dir'])
        self.assertEqual(delivery.parent, self.output)
        expected_names = {f'{asin}.{slot}{template.suffix}' for asin in asins for slot in SLOTS}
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
