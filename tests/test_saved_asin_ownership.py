"""A report's manual ASIN assignments are shared by all its desktop windows and CLI tasks."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier

from PIL import Image

from test_liquidation import DesktopWorkflowCase, REPORT_ROWS
import sku_review
from image_zip import InputError


class SavedOwnershipTests(DesktopWorkflowCase):
    def setUp(self):
        super().setUp()
        self.activate_report()
        self.start_server()

    def choose(self, product, color, asin, *, parent=None, expect=200):
        query = {'product': product, 'manual': True}
        status, selection = self.request('/api/sku-review', query)
        self.assertEqual(status, 200, selection)
        status, response = self.request('/api/sku-choose', {
            **query, 'token': selection['token'], 'save': True, 'parent_asin': parent,
            'extra': [{'color': color, 'asin': asin}],
        })
        self.assertEqual(status, expect, response)
        return response

    def test_save_rejects_cross_color_and_parent_child_collisions_but_allows_explicit_same_color(self):
        self.choose('CC3', 'Red', 'B000000088', parent='B000000087')
        for color, asin, parent in [('Blue', 'B000000088', None), ('Red', 'B000000087', None),
                                    ('Blue', 'B000000086', 'B000000088')]:
            with self.subTest(asin=asin, parent=parent):
                rejected = self.choose('DD4', color, asin, parent=parent, expect=400)
                self.assertIn('CC3', rejected['error'])
        self.choose('DD4', 'red', 'B000000088', parent='B000000086')
        preview = self.cli('liquidation-preview', '--product', 'CC3 DD4', '--output-root', self.output)
        self.assertEqual(preview['asin_count'], 3)
        self.activate_report([*REPORT_ROWS, ('ZZ9-Red-M', 'B000000092')])
        self.choose('EE5', 'Blue', 'B000000088')

    def test_concurrent_conflicting_saves_commit_exactly_one_assignment(self):
        catalog = self.server.sessions.catalog()
        barrier = Barrier(2)

        def save(product, label):
            selection = {'version': catalog['version'], 'product': product, 'parent_asin': None,
                         'mapping': {label: ['B000000088']}, 'pending': []}
            barrier.wait(timeout=5)
            try:
                sku_review._store(self.workspace, {}, selection, catalog)
                return 'saved'
            except InputError as exc:
                self.assertIn('颜色归属冲突', str(exc))
                return 'conflict'

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(save, ['AA1', 'BB2'], ['Red', 'Blue']))
        self.assertCountEqual(results, ['saved', 'conflict'])
        self.assertEqual(len(list((self.workspace / 'sku-mappings').glob('*.json'))), 1)

    def test_temporary_previews_recheck_saved_owners_on_publication(self):
        folder = self.root / 'AA1'
        folder.mkdir()
        Image.new('RGB', (30, 30), 'red').save(folder / 'Red-1.jpg')
        session = self.cli('open', '--root', folder)
        mapping = self.root / 'once.json'
        mapping.write_text(json.dumps({'Red': ['B000000088']}), encoding='utf-8')
        options = ('--session', session['session_id'], '--sku', 'AA1', '--mapping', mapping,
                   '--color', 'Red', '--output-root', self.output)
        plans = {command: self.cli(command + 'preview', *options) for command in ('', 'slot-')}
        self.choose('BB2', 'Blue', 'B000000088')
        for command, plan in plans.items():
            with self.subTest(command=command):
                stale = self.cli(command + 'run', '--preview-id', plan['preview_id'], expect=2)
                self.assertIn('BB2', stale['error'])
                fresh = self.cli(command + 'preview', *options, expect=2)
                self.assertIn('BB2', fresh['error'])
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertTrue((folder / 'Red-1.jpg').is_file())

    def test_old_conflict_added_after_white_preview_requires_new_review_only_for_affected_products(self):
        self.choose('CC3', 'Red', 'B000000088', parent='B000000087')
        plans = {product: self.cli('liquidation-preview', '--product', product, '--output-root', self.output)
                 for product in ['AA1', 'CC3']}
        catalog = self.server.sessions.catalog()
        # Simulate a conflicting mapping saved by a previous client during the preview.
        legacy = {'version': catalog['version'], 'product': 'DD4', 'mapping': {'Blue': ['B000000088']},
                  'parent_asin': 'B000000086', 'pending': []}
        path = sku_review.saved_path(self.workspace, catalog['version'], 'DD4')
        path.write_text(json.dumps({**legacy, 'checksum': sku_review._digest(legacy)}), encoding='utf-8')
        preview_id = plans['CC3']['preview_id']
        failure = self.cli('liquidation-run', '--preview-id', preview_id, expect=2)
        self.assertIn('重新预览', failure['error'])
        self.assertEqual(list(self.output.iterdir()), [])
        with self.assertRaisesRegex(InputError, '颜色归属冲突'):
            sku_review.saved_mapping(self.workspace, catalog, 'CC3')
        invalid = self.cli('liquidation-preview', '--product', 'CC3 DD4 AA1', '--output-root', self.output, expect=2)
        self.assertEqual({item['product'] for item in invalid['problems']}, {'CC3', 'DD4'})
        self.assertEqual(self.cli('liquidation-run', '--preview-id', plans['AA1']['preview_id'])['asin_count'], 4)

    def test_unresolved_same_style_alias_requires_an_explicit_dismissal(self):
        self.activate_report([*REPORT_ROWS, ('AA1-Solid', 'B000000010')])
        options = ('liquidation-preview', '--product', 'AA1', '--output-root', self.output)
        invalid = self.cli(*options, expect=2)
        self.assertIn('AA1-Solid', invalid['problems'][0]['message'])
        query = {'manual': True, 'product': 'AA1'}
        status, info = self.request('/api/sku-review', query)
        self.assertEqual(status, 200, info)
        status, saved = self.request('/api/sku-choose', {
            **query, 'token': info['token'], 'save': True, 'parent_asin': 'B000000010',
            'answers': {info['pending'][0]['id']: {'skip': True}},
        })
        self.assertEqual(status, 200, saved)
        self.assertEqual(self.cli(*options)['asin_count'], 4)
