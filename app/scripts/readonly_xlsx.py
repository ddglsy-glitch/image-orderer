"""Read-only openpyxl workbooks with a disk index for large shared-string tables."""

from contextlib import ExitStack, contextmanager
from struct import Struct
from tempfile import TemporaryFile
from threading import Lock

from openpyxl.cell.text import Text
from openpyxl.reader.excel import ExcelReader
from openpyxl.xml.constants import SHARED_STRINGS, SHEET_MAIN_NS
from openpyxl.xml.functions import iterparse


MEMORY_TABLE_BYTES = 8 * 1024 * 1024
OFFSET = Struct('<Q')
BOUNDS = Struct('<QQ')
STRING_ELEMENT = '{%s}si' % SHEET_MAIN_NS


class DiskStrings:
    """Resolve worksheet string indices using two workbook-owned temporary files."""

    def __init__(self, source, resources):
        self.text = resources.enter_context(TemporaryFile())
        self.offsets = resources.enter_context(TemporaryFile())
        self.count = 0
        self.read_lock = Lock()
        self.offsets.write(OFFSET.pack(0))
        events = iterparse(source, events=('start', 'end'))
        _, root = next(events)
        for event, node in events:
            if event == 'end' and node.tag == STRING_ELEMENT:
                # Match openpyxl 3.1.5 read_string_table, including rich runs and escaped underscores.
                value = Text.from_tree(node).content.replace('x005F_', '')
                self.text.write(value.encode('utf-8'))
                self.offsets.write(OFFSET.pack(self.text.tell()))
                self.count += 1
                root.clear()

    def __getitem__(self, index):
        if index < 0:
            index += self.count
        if not 0 <= index < self.count:
            raise IndexError('shared string index out of range')
        # Concurrent worksheets in one workbook share these two seek positions.
        with self.read_lock:
            self.offsets.seek(index * OFFSET.size)
            start, end = BOUNDS.unpack(self.offsets.read(BOUNDS.size))
            self.text.seek(start)
            data = self.text.read(end - start)
        return data.decode('utf-8')


class ReportReader(ExcelReader):
    def __init__(self, stream, resources):
        super().__init__(stream, read_only=True, data_only=True)
        self.resources = resources

    def read_strings(self):
        table = self.package.find(SHARED_STRINGS)
        if table is None:
            return
        member = self.archive.getinfo(table.PartName[1:])
        if member.file_size <= MEMORY_TABLE_BYTES:
            return super().read_strings()
        with self.archive.open(member) as source:
            self.shared_strings = DiskStrings(source, self.resources)


@contextmanager
def open_workbook(stream):
    with ExitStack() as resources:
        reader = ReportReader(stream, resources)
        resources.callback(reader.archive.close)
        reader.read()
        resources.callback(reader.wb.close)
        yield reader.wb
