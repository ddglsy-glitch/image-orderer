"""Check that a bad report or temporary mapping cannot authorize wrong ASINs."""
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from PIL import Image


DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()


class ReportMappingTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory(prefix='image-orderer-report-mapping-'))
        self.base = Path(temporary)
        self.workspace = self.base / 'workspace'
        self.root = self.base / 'ME123'
        self.output = self.base / 'output'
        self.root.mkdir()
        self.output.mkdir()

    def command(self, name, *args, expect=0):
        result = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'),
             name, '--workspace', str(self.workspace), *map(str, args)],
            capture_output=True, text=True, encoding='utf8', check=False,
        )
        self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def report_preview(self, name, rows):
        path = self.base / (name + '.tsv')
        with path.open('w', encoding='utf8', newline='') as stream:
            csv.writer(stream, delimiter='\t').writerows([('seller-sku', 'asin1'), *rows])
        return self.command('report-preview', '--source', path)

    def open_session(self, *colors):
        for color in colors:
            Image.new('RGB', (7, 5), color.lower()).save(self.root / (color + '.jpg'))
        return self.command('open', '--root', self.root)['session_id']

    def test_report_with_no_safe_color_retains_original_active_catalog(self):
        valid = self.report_preview('valid', [('ME123-Red-S', 'B000000001')])
        self.assertEqual(valid['usable_mappings'], 1)
        self.command('report-apply', '--preview-id', valid['preview_id'])
        pointer = self.workspace / 'catalog-current.json'
        before = pointer.read_bytes()

        conflict = self.report_preview('conflict', [('ME123-Red-S', 'B000000002'),
                                                    ('ME123-Blue-S', ' b000000002 ')])
        self.assertEqual(conflict['usable'], 2)
        self.assertEqual(conflict['usable_mappings'], 0)
        self.assertIn('B000000002', conflict['conflict_details']['ME123'][0])
        rejected = self.command('report-apply', '--preview-id', conflict['preview_id'], expect=2)
        self.assertIn('没有可用的款号颜色映射', rejected['error'])
        self.assertEqual(pointer.read_bytes(), before)
        self.assertEqual(self.command('status')['catalog']['version'], valid['version'])

    def test_partially_conflicted_report_still_allows_clean_color(self):
        report = self.report_preview('partially-conflicted', [
            ('ME123-Red-S', 'B000000002'), ('ME123-Blue-S', ' b000000002 '), ('ME123-Green-S', 'B000000003'),
        ])
        self.assertEqual(report['usable_mappings'], 1)
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red', 'Blue', 'Green')

        for color in ('Red', 'Blue'):
            blocked = self.command('slot-preview', '--session', session, '--color', color,
                                   '--slot', 'MAIN', '--output-root', self.output, expect=2)
            self.assertIn('范围外颜色', blocked['error'])
        green = self.command('slot-preview', '--session', session, '--color', 'Green',
                             '--slot', 'MAIN', '--output-root', self.output)
        self.assertEqual([entry['asin'] for entry in green['entries']], ['B000000003'])

    def test_manual_mapping_checks_duplicates_against_unmatched_colors(self):
        report = self.report_preview('valid', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red')
        mapping = self.base / 'temporary.json'
        mapping.write_text(json.dumps({'Red': ['B000000002'], 'Blue': ' b000000002 '}), encoding='utf8')

        arguments = ('--session', session, '--action', 'package', '--mapping', mapping,
                     '--output-root', self.output)
        for options in ((), ('--color', 'Red')):
            rejected = self.command('preview', *arguments, *options, expect=2)
            self.assertIn('所选 ASIN 同时对应', rejected['error'])

        mapping.write_text(json.dumps({
            'Red': ['B000000002', ' b000000002 '],
            'Blue': ['B000000009'],
            'Green': [' b000000009 '],
            'Yellow': {'malformed': True},
        }), encoding='utf8')
        plan = self.command('preview', *arguments)
        self.assertEqual(plan['asin_by_color'], {'Red': ['B000000002']})


if __name__ == '__main__':
    unittest.main()
