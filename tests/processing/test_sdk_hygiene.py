from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook

from tableflow.processing.hygiene import review_generated_script


class SDKHygieneTests(unittest.TestCase):
    def test_missing_openpyxl_accounting_constant_is_rewritten(self) -> None:
        source = '''\
from openpyxl.styles import numbers

def style(cell):
    cell.number_format = numbers.FORMAT_ACCOUNTING_USD
'''
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = root / "solution.py"
            patched = root / "solution.hygiene.py"
            script.write_text(source, encoding="utf-8")
            with patch.dict(os.environ, {"DF_PROCESSING_SDK_WORKBOOK_HYGIENE_V2": "1"}):
                report = review_generated_script(script, patched_script_path=patched)
            code = (patched if patched.is_file() else script).read_text(encoding="utf-8")

        self.assertTrue(report.patched)
        self.assertNotIn("FORMAT_ACCOUNTING_USD", code)
        self.assertIn("#,##0.00", code)
        compile(code, "solution.hygiene.py", "exec")

    def test_existing_merged_cell_helper_is_not_rewritten_recursively(self) -> None:
        source = '''\
from openpyxl import load_workbook

def _dataflow_write_cell_value(cell, value):
    from openpyxl.cell.cell import MergedCell
    if isinstance(cell, MergedCell):
        return
    cell.value = value

def update(ws):
    cell = ws.cell(1, 1)
    cell.value = 42  # keep this explanation
'''
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = root / "solution.py"
            patched = root / "solution.hygiene.py"
            script.write_text(source, encoding="utf-8")
            with patch.dict(os.environ, {"DF_PROCESSING_SDK_WORKBOOK_HYGIENE_V2": "1"}):
                report = review_generated_script(
                    script,
                    patched_script_path=patched,
                )
            self.assertTrue(report.patched)
            code = patched.read_text(encoding="utf-8")

        self.assertIn("cell.value = value", code)
        self.assertIn("_dataflow_write_cell_value(cell, 42)  # keep this explanation", code)
        helper_body = code.split("def update", 1)[0]
        self.assertNotIn("\n    _dataflow_write_cell_value(cell, value)", helper_body)
        compile(code, "solution.hygiene.py", "exec")

    def test_openpyxl_compatibility_misuses_are_rewritten(self) -> None:
        source = '''\
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter, coordinate_from_string

def inspect(wb, ws):
    print([nr.name for nr in wb.defined_names])
    for definition in wb.defined_names.definedName:
        print(definition.name)
    for definition in wb.defined_names:
        print(definition.value)
    optional = wb.get('Assumptions')
    cell = ws.cell(1, 1)
    cell.value = 42
    return optional, coordinate_from_string('A1')
'''
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = root / "solution.py"
            patched = root / "solution.hygiene.py"
            script.write_text(source, encoding="utf-8")
            with patch.dict(os.environ, {"DF_PROCESSING_SDK_WORKBOOK_HYGIENE_V2": "1"}):
                report = review_generated_script(script, patched_script_path=patched)
            code = patched.read_text(encoding="utf-8")

        self.assertTrue(report.patched)
        self.assertIn("from openpyxl.utils import get_column_letter", code)
        self.assertIn("from openpyxl.utils.cell import coordinate_from_string", code)
        self.assertIn("list(wb.defined_names)", code)
        self.assertIn("wb.defined_names.values()", code)
        self.assertIn("wb['Assumptions'] if 'Assumptions' in wb.sheetnames else None", code)
        compile(code, "solution.hygiene.py", "exec")

    def test_openpyxl_chart_imports_and_literal_titles_are_rewritten(self) -> None:
        source = '''\
from openpyxl.chart.series import Series, SeriesFactory
from openpyxl.chart.data_table import DataTable
from openpyxl.drawing.colors import RGBColor

def configure(chart, ws):
    series1 = Series(ws['A1'])
    series1.title = ws['B1'].value
    chart.series[-1].title = 'Revenue'
    return DataTable(), SeriesFactory, RGBColor(1, 15, 255)
'''
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = root / "solution.py"
            patched = root / "solution.hygiene.py"
            script.write_text(source, encoding="utf-8")
            with patch.dict(os.environ, {"DF_PROCESSING_SDK_WORKBOOK_HYGIENE_V2": "1"}):
                report = review_generated_script(script, patched_script_path=patched)
            code = patched.read_text(encoding="utf-8")

        self.assertTrue(report.patched)
        self.assertIn("from openpyxl.chart import Series", code)
        self.assertIn("from openpyxl.chart.series_factory import SeriesFactory", code)
        self.assertIn("from openpyxl.chart.plotarea import DataTable", code)
        self.assertIn("SeriesLabel(v=str(ws['B1'].value))", code)
        self.assertIn("SeriesLabel(v=str('Revenue'))", code)
        self.assertIn("return f'{int(red):02X}{int(green):02X}{int(blue):02X}'", code)
        compile(code, "solution.hygiene.py", "exec")

    def test_invalid_series_reference_labels_are_removed_when_dlbls_exist(self) -> None:
        source = '''\
from openpyxl import load_workbook
from openpyxl.chart.label import DataLabelList

def configure(series, labels):
    series.labels = labels
    series.dLbls = DataLabelList()
'''
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = root / "solution.py"
            patched = root / "solution.hygiene.py"
            script.write_text(source, encoding="utf-8")
            with patch.dict(os.environ, {"DF_PROCESSING_SDK_WORKBOOK_HYGIENE_V2": "1"}):
                report = review_generated_script(script, patched_script_path=patched)
            code = patched.read_text(encoding="utf-8")

        self.assertTrue(report.patched)
        self.assertNotIn("series.labels = labels", code)
        self.assertIn("series.dLbls = DataLabelList()", code)
        compile(code, "solution.hygiene.py", "exec")

    def test_direct_cell_writes_and_chart_descriptor_values_are_rewritten(self) -> None:
        source = '''\
from openpyxl import load_workbook
from openpyxl.drawing.colors import ColorChoice
from openpyxl.drawing.fill import SolidColorFillProperties

def update(ws, chart, point):
    ws.cell(row=2, column=3).value = 42
    chart.x_axis.majorGridlines = True
    point.graphicalProperties.solidFill = SolidColorFillProperties()
    point.graphicalProperties.solidFill.schemeClr = ColorChoice(prstClr='green')
    point.graphicalProperties.solidFill = SolidColorFillProperties(ColorChoice(srgbClr='FF0000'))
    pt = GraphicalProperties()
    pt.idx = 2
    pt.solidFill = '00FF00'
'''
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = root / "solution.py"
            patched = root / "solution.hygiene.py"
            script.write_text(source, encoding="utf-8")
            with patch.dict(os.environ, {"DF_PROCESSING_SDK_WORKBOOK_HYGIENE_V2": "1"}):
                report = review_generated_script(script, patched_script_path=patched)
            code = patched.read_text(encoding="utf-8")

        self.assertTrue(report.patched)
        self.assertIn("_dataflow_write_cell_value(ws.cell(row=2, column=3), 42)", code)
        self.assertIn("chart.x_axis.majorGridlines = ChartLines()", code)
        self.assertIn(
            "point.graphicalProperties.solidFill = ColorChoice(prstClr='green')",
            code,
        )
        self.assertIn(
            "point.graphicalProperties.solidFill = ColorChoice(srgbClr='FF0000')",
            code,
        )
        self.assertIn("pt = DataPoint(idx=2)", code)
        self.assertIn("pt.graphicalProperties.solidFill = '00FF00'", code)
        compile(code, "solution.hygiene.py", "exec")

    def test_rewritten_chart_script_executes_and_saves_a_workbook(self) -> None:
        source = '''\
from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.chart.series import Series

def build(path):
    wb = Workbook()
    ws = wb.active
    ws.append(['Quarter', 'Revenue'])
    ws.append(['Q1', 10])
    ws.append(['Q2', 20])
    chart = BarChart()
    chart.add_data(Reference(ws, min_col=2, min_row=1, max_row=3), titles_from_data=True)
    chart.set_categories(Reference(ws, min_col=1, min_row=2, max_row=3))
    chart.x_axis.majorGridlines = True
    chart.series[0].title = 'Revenue'
    ws.add_chart(chart, 'D2')
    wb.save(path)
'''
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = root / "solution.py"
            patched = root / "solution.hygiene.py"
            output = root / "output.xlsx"
            script.write_text(source, encoding="utf-8")
            with patch.dict(os.environ, {"DF_PROCESSING_SDK_WORKBOOK_HYGIENE_V2": "1"}):
                report = review_generated_script(script, patched_script_path=patched)
            code = patched.read_text(encoding="utf-8")
            namespace: dict[str, object] = {}
            exec(compile(code, str(patched), "exec"), namespace)
            namespace["build"](output)  # type: ignore[operator]
            workbook = load_workbook(output, data_only=False)
            try:
                self.assertEqual(len(workbook.active._charts), 1)
                self.assertEqual(workbook.active["B3"].value, 20)
            finally:
                workbook.close()

        self.assertTrue(report.patched)

    def test_public_literals_are_handled_from_evidence_not_fixed_examples(self) -> None:
        source = '''\
def clean(df):
    df['Status'] = df['Status'].replace({'?': 'MISSING'})
    fallback = 'Not Found'
    return df, fallback
'''
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = root / "solution.py"
            patched = root / "solution.hygiene.py"
            script.write_text(source, encoding="utf-8")
            report = review_generated_script(
                script,
                task_objective=(
                    "Fill missing values in Status with 'MISSING'. "
                    "Use the fallback literal 'NOT FOUND'."
                ),
                patched_script_path=patched,
            )
            code = patched.read_text(encoding="utf-8")

        issue_codes = {item.code for item in report.issues}
        self.assertIn("public_missing_literal_fill_absent", issue_codes)
        self.assertIn("public_quoted_literal_case_mismatch", issue_codes)
        self.assertIn("df['Status'] = df['Status'].fillna('MISSING')", code)
        # Literal casing is semantic and therefore reported, not silently
        # rewritten across arbitrary Python string constants.
        self.assertIn("fallback = 'Not Found'", code)

    def test_preservation_phrase_does_not_invent_a_missing_value_fill(self) -> None:
        source = '''\
def clean(df):
    df['Status'] = df['Status'].replace({'unknown': 'Unknown'})
    return df
'''
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = root / "solution.py"
            patched = root / "solution.hygiene.py"
            script.write_text(source, encoding="utf-8")
            report = review_generated_script(
                script,
                task_objective="Unknown remains Unknown.",
                patched_script_path=patched,
            )
            code = (patched if patched.is_file() else script).read_text(encoding="utf-8")

        self.assertNotIn(
            "public_missing_literal_fill_absent",
            {item.code for item in report.issues},
        )
        self.assertNotIn(".fillna(", code)


if __name__ == "__main__":
    unittest.main()
