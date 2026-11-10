"""Lazy sparse XML-prefix reuse for openpyxl 3.1.5 readonly scalar reads.

The upstream parser remains authoritative. Writable sheets and row iteration
are untouched. No cell object, live handle or cached value crosses processes.
"""
from collections import OrderedDict
from copy import deepcopy
import sys
import weakref
from threading import RLock


def install(*, max_bytes=32 * 1024 * 1024, max_sheets=16):
    import openpyxl
    if openpyxl.__version__ != '3.1.5':return False
    from openpyxl.worksheet._read_only import ReadOnlyWorksheet
    from openpyxl.worksheet._reader import WorkSheetParser
    from openpyxl.cell.read_only import ReadOnlyCell, EMPTY_CELL
    from openpyxl.workbook.workbook import Workbook
    if getattr(ReadOnlyWorksheet._get_cell, '_tableflow_accelerated', False):return True
    original, original_close = ReadOnlyWorksheet._get_cell, Workbook.close
    entries = OrderedDict()
    disabled = weakref.WeakKeyDictionary()
    lock = RLock()

    class Index:
        def __init__(self, sheet, signature):
            self.signature, self.rows, self.last, self.done = signature, {}, 0, False
            self.bytes = 256
            self.source = sheet._get_source()
            parser = WorkSheetParser(self.source, sheet._shared_strings,
                data_only=sheet.parent.data_only, epoch=sheet.parent.epoch,
                date_formats=sheet.parent._date_formats,
                timedelta_formats=sheet.parent._timedelta_formats)
            self.iterator = parser.parse()

        def close(self):
            try:self.iterator.close()
            finally:self.source.close()

        def advance(self, row):
            while self.last < row and not self.done:
                try:idx, cells = next(self.iterator)
                except StopIteration:
                    self.done = True;self.close();break
                if idx <= self.last:
                    # Noncanonical XML ordering has subtle upstream semantics.
                    # Fall back rather than guess at a repaired interpretation.
                    raise ValueError('Nonmonotonic worksheet rows')
                self.last = idx
                record = {}
                for cell in cells:
                    if cell['row'] != idx:
                        raise ValueError('Cell coordinate differs from its XML row')
                    record[cell['column']] = (cell['value'], cell['data_type'], cell.get('style_id',0))
                self.rows[idx] = record
                self.bytes += sys.getsizeof(record) + sys.getsizeof(idx) + sum(
                    sys.getsizeof(c) + sys.getsizeof(v) + sys.getsizeof(v[0]) for c,v in record.items())
                if sum(item.bytes for item in entries.values()) > max_bytes:
                    raise MemoryError('Readonly prefix cache budget')

    def discard(ref):
        with lock:
            index = entries.pop(ref, None)
            if index is not None:index.close()

    def get_cell(sheet, row, column):
        with lock:return lookup(sheet,row,column)

    def lookup(sheet, row, column):
        if type(row) is not int or type(column) is not int:
            return original(sheet,row,column)
        if sheet.parent._archive.fp is None:return original(sheet,row,column)
        signature = (id(sheet.parent._archive), sheet.parent.data_only, sheet.parent.epoch,
            id(sheet._shared_strings), frozenset(sheet.parent._date_formats),
            frozenset(sheet.parent._timedelta_formats))
        if disabled.get(sheet)==signature:return original(sheet,row,column)
        ref = weakref.ref(sheet, discard)
        index = entries.get(ref)
        if index is not None and index.signature != signature:
            discard(ref);index=None
        try:
            if index is None:
                while len(entries)>=max_sheets:
                    oldest=next(iter(entries));discard(oldest)
                index=Index(sheet,signature);entries[ref]=index
            entries.move_to_end(ref)
            index.advance(row)
            value = index.rows.get(row,{}).get(column)
            if value is None:return EMPTY_CELL
            return ReadOnlyCell(sheet,row=row,column=column,value=deepcopy(value[0]),
                data_type=value[1],style_id=value[2])
        except Exception:
            # Optimisation must neither mask a real upstream error nor change
            # results on unsupported XML. Retry once through the exact old path.
            discard(ref);disabled[sheet]=signature
            return original(sheet,row,column)

    def close(workbook):
        with lock:
            for sheet in workbook.worksheets:
                discard(weakref.ref(sheet));disabled.pop(sheet,None)
            return original_close(workbook)

    get_cell._tableflow_accelerated=True
    ReadOnlyWorksheet._get_cell=get_cell
    Workbook.close=close
    return True
