"""Exercise both XLSX shared-string readers using synthetic, read-only workbooks."""

from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory, TemporaryFile
import tracemalloc
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import Workbook, load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app' / 'scripts'))
import catalog_data
from catalog_v31 import Reports
from image_zip import InputError, read_mapping, sha256, xlsx_workbook
import readonly_xlsx
from session_v34 import Sessions


def make_shared_workbook(root, *, descriptions=0, broken_table=False, bad_index=False):
    skeleton = root / 'template.xlsx'
    book = Workbook(write_only=True)
    book.create_sheet('Cover').append(('SST7',))
    sheet = book.create_sheet('Report')
    sheet.append(('SST0', 'SST1', 'SST2', 'SST6'))
    for index in range(max(descriptions, 1)):
        sheet.append(('SST3', 'SST4', 'SST' + str(8 + index) if descriptions else 'SST5', 'SST6'))
    if bad_index:
        sheet.append(('SST3', 'SST4000000', '', ''))
    book.save(skeleton)
    book.close()
    source = root / 'shared.xlsx'
    with ZipFile(skeleton) as original, ZipFile(source, 'w', compression=ZIP_DEFLATED) as target:
        for member in original.infolist():
            data = original.read(member)
            if member.filename == '[Content_Types].xml':
                data = data.replace(b'</Types>', b'<Override PartName="/xl/sharedStrings.xml" '
                                    b'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/></Types>')
            elif member.filename == 'xl/_rels/workbook.xml.rels':
                data = data.replace(b'</Relationships>', b'<Relationship Id="rId50" Target="sharedStrings.xml" '
                                    b'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings"/></Relationships>')
            elif member.filename.startswith('xl/worksheets/'):
                data = re.sub(rb't="inlineStr"><is><t>SST(\d+)</t></is>', rb't="s"><v>\1</v>', data)
            target.writestr(member, data)
        with target.open('xl/sharedStrings.xml', 'w') as out:
            out.write(b'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">')
            for entry in ('<t>SKU</t>', '<r><t>Child </t></r><r><t>ASIN</t></r>', '<t>备注</t>',
                          '<r><t>ME123-</t></r><r><t>红色-M</t></r>', '<t>B000000091</t>',
                          '<t xml:space="preserve">  A&amp;B 🌼e\u0301_x005F_text  </t>', '<t></t>',
                          '<r><t>说明</t></r><r><t>🧵</t></r>'):
                out.write(('<si>' + entry + '</si>').encode('utf8'))
            for index in range(descriptions):
                out.write(b'<si><t>' + f'{index:04d}'.encode() + b'z' * 16380 + b'</t></si>')
            out.write(b'<malformed>' if broken_table else b'</sst>')
    return source


class SharedWorkbookTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'locks')))

    @contextmanager
    def tracked_scratch(self):
        handles = []
        def create():
            handle = TemporaryFile(dir=self.base)
            handles.append(handle)
            return handle
        with patch.object(readonly_xlsx, 'TemporaryFile', side_effect=create):
            yield handles
        for handle in handles:
            self.assertTrue(handle.closed)
            if isinstance(handle.name, str):
                self.assertFalse(Path(handle.name).exists())

    def test_large_unused_descriptions_stay_out_of_memory(self):
        count = 768  # Twelve MiB in sharedStrings.xml, on every normal read of this workbook.
        source = make_shared_workbook(self.base, descriptions=count)
        original = sha256(source)
        reports = Reports(Sessions(self.base / 'workspace'))
        with self.tracked_scratch() as files:
            tracemalloc.start()
            try:
                result = reports.preview(source, sheet='Report')
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertEqual(len(files), 2)
            self.assertLess(peak, count * 8192)
            self.assertEqual((result['records'], result['issues'], result['usable_mappings']), (count, 0, 1))
            self.assertEqual(result['sheets'], ['Cover', 'Report'])
            reports.apply(result['preview_id'])
        self.assertEqual(sha256(source), original)
        self.assertEqual(catalog_data.current_catalog(reports.workspace)[0]['products']['ME123']['colors'],
                         {'红色':['B000000091']})

    def test_independent_readers_preserve_openpyxl_text_and_sheet_semantics(self):
        source = make_shared_workbook(self.base)
        original = sha256(source)
        native = load_workbook(source, read_only=True, data_only=True)
        try:
            expected = {ws.title:list(ws.values) for ws in native.worksheets}
        finally:
            native.close()
        with self.tracked_scratch() as files, xlsx_workbook(source) as small:
            self.assertEqual({ws.title:list(ws.values) for ws in small.worksheets}, expected)
            self.assertFalse(files)
        with self.tracked_scratch() as files, patch.object(readonly_xlsx, 'MEMORY_TABLE_BYTES', 0):
            with xlsx_workbook(source) as first:
                one = iter(first['Report'].values)
                self.assertEqual(next(one), expected['Report'][0])
                with xlsx_workbook(source) as second:
                    self.assertEqual(list(second['Cover'].values), expected['Cover'])
                    self.assertEqual(list(second['Report'].values), expected['Report'])
                    self.assertEqual(len(files), 4)
                self.assertEqual(list(one), expected['Report'][1:])
            self.assertEqual(read_mapping(source, 'ME123', sheet='Report'), {'红色':['B000000091']})
        self.assertEqual(sha256(source), original)

    def test_releases_index_files_on_table_and_worksheet_errors(self):
        for options in ({'broken_table':True}, {'bad_index':True}):
            with self.subTest(options=options):
                source = make_shared_workbook(self.base, **options)
                initial = sha256(source)
                with self.tracked_scratch() as files, patch.object(readonly_xlsx, 'MEMORY_TABLE_BYTES', 0):
                    with self.assertRaisesRegex(InputError, '无法读取 XLSX'):
                        Reports(Sessions(self.base / 'workspace')).preview(source, sheet='Report')
                    self.assertEqual(len(files), 2)
                self.assertEqual(sha256(source), initial)
                self.assertFalse((self.base / 'workspace/catalog-current.json').exists())

    def test_concurrent_worksheet_iterators_keep_their_own_string_values(self):
        source = make_shared_workbook(self.base, descriptions=640)
        with xlsx_workbook(source) as book:
            def read_report():
                rows = iter(book['Report'].values)
                self.assertEqual(next(rows)[:2], ('SKU', 'Child ASIN'))
                for number, row in enumerate(rows):
                    self.assertEqual(row[:2], ('ME123-红色-M', 'B000000091'))
                    self.assertEqual(row[2], f'{number:04d}' + 'z' * 16380)
            with ThreadPoolExecutor(4) as threads:
                futures = [threads.submit(read_report) for _ in range(4)]
                for future in futures:
                    future.result()


if __name__ == '__main__':
    unittest.main()
