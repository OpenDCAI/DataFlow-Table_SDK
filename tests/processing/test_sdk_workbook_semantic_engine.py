from __future__ import annotations

import tempfile
import unittest
import zipfile
from copy import copy
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import PatternFill

from tableflow.processing.agents.orchestrator import _compact_data_profile
from tableflow.processing.runtime.workbook_local_repair import run_bounded_local_repair
from tableflow.processing.runtime.public_profile import build_public_profile
from tableflow.processing.runtime.workbook_public_profile import profile_workbook
from tableflow.processing.runtime.standalone_runner import (
    _compile_workbook_semantic_contracts,
    _finalize_workbook_semantics,
    _semantic_contracts_require_model_grounding,
)
from tableflow.processing.runtime.intent_classification import (
    extract_workbook_intent,
    grounded_model_capabilities,
    public_directive_text,
)
from tableflow.processing.runtime.tabular_ir import (
    build_tabular_ir,
    required_operation_sequence,
)
from tableflow.processing.runtime.workbook_semantic_compiler import (
    compile_workbook_semantics,
    reconcile_workbook_operation_intent,
    resolve_public_target_ranges,
)
from tableflow.processing.runtime.workbook_transaction import validate_workbook_transaction


class SDKWorkbookSemanticEngineTests(unittest.TestCase):
    def test_intent_ontology_handles_paraphrase_negation_and_model_grounding(self) -> None:
        for instruction in (
            "Materialize the summary as its own worksheet.",
            "Put the summary on a fresh tab.",
        ):
            self.assertIn(
                "new_sheet",
                extract_workbook_intent(instruction)["capabilities"],
            )
        self.assertNotIn(
            "new_sheet",
            extract_workbook_intent(
                "Update the values without creating a new sheet."
            )["capabilities"],
        )
        self.assertNotIn(
            "new_sheet",
            extract_workbook_intent(
                "If the task creates a new sheet, place it at the front."
            )["capabilities"],
        )
        mixed_with_constraints = extract_workbook_intent(
            "Calculate the margin, but do not create a new sheet. "
            "Leave the existing chart unchanged."
        )
        self.assertIn("formula_completion", mixed_with_constraints["capabilities"])
        self.assertNotIn("new_sheet", mixed_with_constraints["capabilities"])
        self.assertNotIn("visualization", mixed_with_constraints["capabilities"])

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            workbook.active.append(["Year", "Revenue"])
            workbook.active.append([2026, 10])
            workbook.save(path)
            workbook.close()
            instruction = "Give the figures a visual treatment using columns."
            deterministic = compile_workbook_semantics(
                public_input=path,
                instruction=instruction,
            )

        self.assertEqual(deterministic.operation_family, "general_mutation")
        self.assertTrue(
            _semantic_contracts_require_model_grounding([deterministic])
        )
        grounded, report = reconcile_workbook_operation_intent(
            deterministic,
            instruction=instruction,
            model_task_contract={
                "mutation_capabilities": ["visualization"],
                "public_evidence": {
                    "visualization": "figures a visual treatment using columns"
                },
            },
        )
        self.assertIn("visualization", grounded.operation_capabilities)
        self.assertEqual(report["accepted_capabilities"], ["visualization"])
        ungrounded, rejected = reconcile_workbook_operation_intent(
            deterministic,
            instruction=instruction,
            model_task_contract={
                "mutation_capabilities": ["new_sheet"],
                "public_evidence": {"new_sheet": "create a new worksheet"},
            },
        )
        self.assertNotIn("new_sheet", ungrounded.operation_capabilities)
        self.assertTrue(rejected["rejected_claims"])
        wrong_capability, wrong_report = reconcile_workbook_operation_intent(
            deterministic,
            instruction=instruction,
            model_task_contract={
                "mutation_capabilities": ["new_sheet"],
                "public_evidence": {
                    "new_sheet": "figures a visual treatment using columns"
                },
            },
        )
        self.assertNotIn("new_sheet", wrong_capability.operation_capabilities)
        self.assertEqual(
            wrong_report["rejected_claims"][0]["reason"],
            "public_evidence_lacks_capability_object",
        )
        multilingual = grounded_model_capabilities(
            instruction="把汇总结果放到一个新的工作表中。",
            task_contract={
                "mutation_capabilities": ["new_sheet"],
                "public_evidence": {"new_sheet": "放到一个新的工作表中"},
            },
            operation_plan=None,
        )
        self.assertEqual(multilingual["accepted_capabilities"], ["new_sheet"])
        negated_claim = grounded_model_capabilities(
            instruction="Do not create a chart. Recalculate the Result column.",
            task_contract={
                "mutation_capabilities": ["visualization"],
                "public_evidence": {"visualization": "Do not create a chart"},
            },
            operation_plan=None,
        )
        self.assertEqual(negated_claim["accepted_capabilities"], [])
        self.assertEqual(
            negated_claim["rejected_claims"][0]["reason"],
            "public_evidence_not_found_in_instruction",
        )
        decimal_instruction = extract_workbook_intent(
            "Calculate the rate using a 5.0 threshold. Do not create a chart."
        )
        self.assertIn("formula_completion", decimal_instruction["capabilities"])
        self.assertNotIn("visualization", decimal_instruction["capabilities"])
        trailing_punctuation = grounded_model_capabilities(
            instruction="Put the result on a fresh tab.",
            task_contract={
                "mutation_capabilities": ["new_sheet"],
                "public_evidence": {"new_sheet": "Put the result on a fresh tab."},
            },
            operation_plan=None,
        )
        self.assertEqual(trailing_punctuation["accepted_capabilities"], ["new_sheet"])

        direct_object = extract_workbook_intent("Create a summary tab for the results.")
        self.assertIn("new_sheet", direct_object["capabilities"])
        destination_sheet = extract_workbook_intent(
            "On the Sales sheet, add a new Margin column."
        )
        self.assertNotIn("new_sheet", destination_sheet["capabilities"])
        chart_destination = extract_workbook_intent(
            "Create a column chart in the Sales sheet."
        )
        self.assertIn("visualization", chart_destination["capabilities"])
        self.assertNotIn("new_sheet", chart_destination["capabilities"])

        leading_constraint = extract_workbook_intent(
            "Without changing formulas, format the cells as currency."
        )
        self.assertIn("formatting", leading_constraint["capabilities"])
        self.assertNotIn("formula_completion", leading_constraint["capabilities"])
        self.assertEqual(leading_constraint["constraints"][0]["kind"], "negative")
        self.assertIn(
            "without values",
            public_directive_text("Remove rows without values in Amount.").casefold(),
        )

    def test_negative_constraints_never_become_write_authorization(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Data"
            sheet.append(["Sales", "Cost"])
            sheet.append([10, 4])
            sheet.append([20, 7])
            workbook.save(path)
            workbook.close()
            contract = compile_workbook_semantics(
                public_input=path,
                instruction=(
                    "Do not add a new column named Profit. "
                    "Do not write to target range Data!C2:C3. "
                    "Do not highlight cells above average."
                ),
            )

        self.assertEqual(contract.operation_family, "general_mutation")
        self.assertEqual(contract.authorized_ranges(), [])
        self.assertEqual(contract.output_layout_contract, {})
        self.assertEqual(contract.formatting_contract, {})

    def test_low_confidence_ir_noun_does_not_become_hard_required_operator(self) -> None:
        plan = build_tabular_ir(
            task_objective=(
                "Use values from the existing pivot table without changing it "
                "to populate Result."
            ),
            workspace_manifest=[{"local_name": "input.xlsx", "suffix": ".xlsx"}],
            data_profiling={"inputs": [{"columns": ["Result"]}]},
        )
        self.assertEqual(plan["nodes"][0]["confidence"], "medium")
        self.assertEqual(required_operation_sequence(plan), [])

        negated = build_tabular_ir(
            task_objective="Do not create a pivot table. Update the Result cells.",
            workspace_manifest=[{"local_name": "input.xlsx", "suffix": ".xlsx"}],
            data_profiling={"inputs": [{"columns": ["Result"]}]},
        )
        self.assertNotIn("pivot", negated["nodes"][0]["operations"])

        join_noun = build_tabular_ir(
            task_objective="The workbook includes a join key. Update the Result cells.",
            workspace_manifest=[{"local_name": "input.xlsx", "suffix": ".xlsx"}],
            data_profiling={"inputs": [{"columns": ["Result"]}]},
        )
        self.assertEqual(join_noun["nodes"][0]["confidence"], "medium")
        self.assertEqual(required_operation_sequence(join_noun), [])

        negative_sort = build_tabular_ir(
            task_objective=(
                "Add a new Net column by subtracting Cost from Revenue, "
                "but do not sort by Date."
            ),
            workspace_manifest=[{"local_name": "input.csv", "suffix": ".csv"}],
            data_profiling={
                "inputs": [{"columns": ["Revenue", "Cost", "Date"]}]
            },
        )
        self.assertNotIn("sort", negative_sort["nodes"][0]["operations"])
        self.assertNotIn("sort", negative_sort["nodes"][0]["parameters"])

    def test_add_column_is_derive_not_row_append(self) -> None:
        plan = build_tabular_ir(
            task_objective="Add a new quality_band column based on score.",
            workspace_manifest=[{"local_name": "input.csv", "suffix": ".csv"}],
            data_profiling={"inputs": [{"columns": ["score"]}]},
        )

        operations = plan["nodes"][0]["operations"]
        self.assertIn("derive", operations)
        self.assertNotIn("append", operations)

    def test_semantic_contract_survives_prompt_compaction(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            for column in range(3, 17):
                sheet.cell(1, column, 2000 + column)
            workbook.save(path)
            workbook.close()
            instruction = (
                "Divide the values through column C to P by 1 million and put "
                "the results with the year headers in a new sheet."
            )
            contract = compile_workbook_semantics(
                public_input=path,
                instruction=instruction,
            )

        compact = _compact_data_profile(
            {
                "schema_version": "profile.v1",
                "inputs": [],
                "workbook_semantic_contracts": [contract.prompt_summary()],
            }
        )
        retained = compact["workbook_semantic_contracts"][0]
        self.assertEqual(
            retained["output_layout_contract"]["source_columns"],
            [chr(ord("C") + offset) for offset in range(14)],
        )
        self.assertEqual(
            retained["output_layout_contract"]["output_column_count"],
            14,
        )

    def test_new_sheet_explicit_column_projection_is_validated(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw_path = root / "raw.xlsx"
            bad_path = root / "bad.xlsx"
            good_path = root / "good.xlsx"
            relocated_path = root / "relocated.xlsx"
            workbook = Workbook()
            source = workbook.active
            source.title = "Data"
            for column in range(1, 17):
                source.cell(1, column, f"H{column}")
                source.cell(2, column, column)
            workbook.save(raw_path)

            bad = workbook.copy_worksheet(source)
            bad.title = "Bad Output"
            workbook.save(bad_path)
            workbook.remove(bad)

            good = workbook.create_sheet("Good Output", 0)
            for output_column, source_column in enumerate(range(3, 17), start=1):
                good.cell(1, output_column, source.cell(1, source_column).value)
                good.cell(2, output_column, source.cell(2, source_column).value / 1_000_000)
            workbook.save(good_path)
            workbook.remove(good)
            relocated = workbook.create_sheet("Relocated Output")
            relocated["A1"] = "Requested projection"
            for output_column, source_column in enumerate(range(3, 17), start=3):
                relocated.cell(3, output_column, source.cell(1, source_column).value)
                relocated.cell(
                    4,
                    output_column,
                    source.cell(2, source_column).value / 1_000_000,
                )
            workbook.save(relocated_path)
            workbook.close()

            instruction = (
                "Divide the values through column C to P by 1 million and put "
                "the results along with the year headers in a new sheet."
            )
            contract = compile_workbook_semantics(
                public_input=raw_path,
                instruction=instruction,
            )
            explicit_start_instruction = (
                "Divide the values through column C to P by 1 million and put "
                "the results along with the year headers in a new sheet, "
                "starting the output at cell C3."
            )
            explicit_start_contract = compile_workbook_semantics(
                public_input=raw_path,
                instruction=explicit_start_instruction,
            )
            bad_report = validate_workbook_transaction(
                public_input=raw_path,
                candidate=bad_path,
                instruction=instruction,
                contract=contract,
            )
            good_report = validate_workbook_transaction(
                public_input=raw_path,
                candidate=good_path,
                instruction=instruction,
                contract=contract,
            )
            relocated_report = validate_workbook_transaction(
                public_input=raw_path,
                candidate=relocated_path,
                instruction=instruction,
                contract=contract,
            )
            explicit_start_wrong = validate_workbook_transaction(
                public_input=raw_path,
                candidate=good_path,
                instruction=explicit_start_instruction,
                contract=explicit_start_contract,
            )
            explicit_start_good = validate_workbook_transaction(
                public_input=raw_path,
                candidate=relocated_path,
                instruction=explicit_start_instruction,
                contract=explicit_start_contract,
            )

        bad_codes = {
            item["code"] for item in bad_report["repairable_violations"]
        }
        good_codes = {
            item["code"] for item in good_report["repairable_violations"]
        }
        self.assertIn("workbook_transaction_unrequested_projection_columns", bad_codes)
        self.assertFalse(any("project" in code for code in good_codes))
        self.assertFalse(
            any(
                "project" in item["code"]
                for item in relocated_report["repairable_violations"]
            ),
            relocated_report,
        )
        self.assertNotIn("output_start_cell", contract.output_layout_contract)
        self.assertFalse(contract.output_layout_contract["output_start_binding"])
        self.assertEqual(
            explicit_start_contract.output_layout_contract["output_start_cell"],
            "C3",
        )
        self.assertIn(
            "workbook_transaction_projected_table_wrong_public_start",
            {
                item["code"]
                for item in explicit_start_wrong["repairable_violations"]
            },
        )
        self.assertNotIn(
            "workbook_transaction_projected_table_wrong_public_start",
            {
                item["code"]
                for item in explicit_start_good["repairable_violations"]
            },
        )

    def test_named_column_copy_with_header_compiles_exact_projection(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.append(["Account", "Revenue", "Notes"])
            sheet.append(["A", 10, "ok"])
            workbook.save(path)
            workbook.close()
            contract = compile_workbook_semantics(
                public_input=path,
                instruction=(
                    "Copy the Revenue column along with the header to a new sheet."
                ),
            )

        self.assertEqual(
            contract.output_layout_contract["source_columns"],
            ["B"],
        )
        self.assertEqual(
            contract.output_layout_contract["source_headers"],
            ["Revenue"],
        )
        self.assertEqual(
            contract.output_layout_contract["output_column_count"],
            1,
        )

    def test_public_table_selection_ignores_negative_sheet_mentions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sales = workbook.active
            sales.title = "Sales"
            sales.append(["Revenue", "Cost"])
            sales.append([100, 60])
            archive = workbook.create_sheet("Archive")
            archive.append(["Revenue", "Cost"])
            archive.append([80, 50])
            workbook.save(path)
            workbook.close()

            contract = compile_workbook_semantics(
                public_input=path,
                instruction=(
                    "On the Sales sheet, add a new Margin column using Revenue "
                    "and Cost. Do not modify the Archive sheet."
                ),
            )

        self.assertEqual(contract.output_layout_contract["source_sheet"], "Sales")
        self.assertEqual(contract.output_layout_contract["target_header"], "Margin")

    def test_negated_conditional_formatting_is_not_a_required_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.append(["Revenue"])
            sheet.append([10])
            workbook.save(path)
            workbook.close()

            contract = compile_workbook_semantics(
                public_input=path,
                instruction=(
                    "Format Revenue as currency, but do not use conditional "
                    "formatting."
                ),
            )

        self.assertIn("formatting", contract.operation_capabilities)
        self.assertEqual(contract.formatting_contract, {})

    def test_named_derived_column_binds_formula_write_set_and_validates_every_row(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw_path = root / "raw.xlsx"
            good_path = root / "good.xlsx"
            bad_path = root / "bad.xlsx"
            literal_path = root / "literal.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Weekly"
            sheet.append(["Week", "Sales", "COGS"])
            sheet.append(["W1", 100, 60])
            sheet.append(["W2", 120, 70])
            workbook.save(raw_path)
            sheet["D1"] = "Profit"
            sheet["D2"] = "=B2-C2"
            sheet["D3"] = "=B3-C3"
            workbook.save(good_path)
            sheet["D3"] = "=B3+C3"
            workbook.save(bad_path)
            sheet["D2"] = 40
            sheet["D3"] = 50
            workbook.save(literal_path)
            workbook.close()
            instruction = (
                "Profit = Sales - COGS. Add a new column named 'Profit' and "
                "calculate the profit for each week by subtracting COGS from Sales."
            )
            contract = compile_workbook_semantics(
                public_input=raw_path,
                instruction=instruction,
            )
            good = validate_workbook_transaction(
                public_input=raw_path,
                candidate=good_path,
                instruction=instruction,
                contract=contract,
            )
            bad = validate_workbook_transaction(
                public_input=raw_path,
                candidate=bad_path,
                instruction=instruction,
                contract=contract,
            )
            literal = validate_workbook_transaction(
                public_input=raw_path,
                candidate=literal_path,
                instruction=instruction,
                contract=contract,
            )
            formula_instruction = (
                "Profit = Sales - COGS. Add a new column named 'Profit' and "
                "write an Excel formula for each data row."
            )
            formula_required_contract = compile_workbook_semantics(
                public_input=raw_path,
                instruction=formula_instruction,
            )
            formula_required_literal = validate_workbook_transaction(
                public_input=raw_path,
                candidate=literal_path,
                instruction=formula_instruction,
                contract=formula_required_contract,
            )
            with patch(
                "tableflow.processing.runtime.workbook_semantic_compiler.is_large_workbook_package",
                return_value=True,
            ):
                streaming_contract = compile_workbook_semantics(
                    public_input=raw_path,
                    instruction=instruction,
                    public_profile={"sheets": []},
                )
            with patch(
                "tableflow.processing.runtime.workbook_transaction.is_large_workbook_package",
                return_value=True,
            ):
                streaming_good = validate_workbook_transaction(
                    public_input=raw_path,
                    candidate=good_path,
                    instruction=instruction,
                    contract=streaming_contract,
                )
                streaming_bad = validate_workbook_transaction(
                    public_input=raw_path,
                    candidate=bad_path,
                    instruction=instruction,
                    contract=streaming_contract,
                )
                streaming_literal = validate_workbook_transaction(
                    public_input=raw_path,
                    candidate=literal_path,
                    instruction=instruction,
                    contract=streaming_contract,
                )

        self.assertEqual(
            [(item.a1_range, item.value_kind) for item in contract.write_set],
            [("D1", "text"), ("D2:D3", "formula_or_value")],
        )
        self.assertEqual(contract.output_layout_contract["target_header"], "Profit")
        self.assertEqual(
            [item.formula for item in contract.formula_proposals],
            ["=B2-C2", "=B3-C3"],
        )
        self.assertTrue(good["valid"], good)
        self.assertIn(
            "workbook_transaction_derived_column_formula_mismatch",
            {item["code"] for item in bad["repairable_violations"]},
        )
        self.assertTrue(literal["valid"], literal)
        self.assertEqual(contract.write_set[1].value_kind, "formula_or_value")
        self.assertEqual(formula_required_literal["status"], "repairable")
        self.assertIn(
            "workbook_transaction_derived_column_formula_mismatch",
            {
                item["code"]
                for item in formula_required_literal["repairable_violations"]
            },
        )
        self.assertEqual(formula_required_contract.write_set[1].value_kind, "formula")
        for key in (
            "mode",
            "source_sheet",
            "source_table_range",
            "target_header",
            "target_column",
            "target_range",
            "data_start_row",
            "data_end_row",
            "row_derivation",
        ):
            self.assertEqual(
                streaming_contract.output_layout_contract[key],
                contract.output_layout_contract[key],
            )
        self.assertTrue(streaming_good["valid"], streaming_good)
        self.assertIn(
            "workbook_transaction_derived_column_formula_mismatch",
            {item["code"] for item in streaming_bad["repairable_violations"]},
        )
        self.assertTrue(streaming_literal["valid"], streaming_literal)

    def test_named_conditional_format_target_is_bound_and_wrong_column_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw_path = root / "raw.xlsx"
            good_path = root / "good.xlsx"
            wrong_path = root / "wrong.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Invoices"
            sheet.append(["Invoice", "Sales"])
            sheet.append([1, 10])
            sheet.append([2, 20])
            sheet.append([3, 30])
            workbook.save(raw_path)
            fill = PatternFill(fill_type="solid", fgColor="00FF0000")
            sheet.conditional_formatting.add(
                "B2:B4",
                FormulaRule(formula=["B2>AVERAGE($B$2:$B$4)"], fill=fill),
            )
            workbook.save(good_path)
            sheet.conditional_formatting._cf_rules.clear()
            sheet.conditional_formatting.add(
                "A2:A4",
                FormulaRule(formula=["A2>AVERAGE($A$2:$A$4)"], fill=fill),
            )
            workbook.save(wrong_path)
            workbook.close()
            instruction = "Highlight sales above average as red fill."
            contract = compile_workbook_semantics(
                public_input=raw_path,
                instruction=instruction,
            )
            good = validate_workbook_transaction(
                public_input=raw_path,
                candidate=good_path,
                instruction=instruction,
                contract=contract,
            )
            wrong = validate_workbook_transaction(
                public_input=raw_path,
                candidate=wrong_path,
                instruction=instruction,
                contract=contract,
            )
            with patch(
                "tableflow.processing.runtime.workbook_semantic_compiler.is_large_workbook_package",
                return_value=True,
            ):
                streaming_contract = compile_workbook_semantics(
                    public_input=raw_path,
                    instruction=instruction,
                    public_profile={"sheets": []},
                )
            with patch(
                "tableflow.processing.runtime.workbook_transaction.is_large_workbook_package",
                return_value=True,
            ):
                streaming_good = validate_workbook_transaction(
                    public_input=raw_path,
                    candidate=good_path,
                    instruction=instruction,
                    contract=streaming_contract,
                )
                streaming_wrong = validate_workbook_transaction(
                    public_input=raw_path,
                    candidate=wrong_path,
                    instruction=instruction,
                    contract=streaming_contract,
                )

        self.assertEqual(contract.write_set[0].a1_range, "B2:B4")
        self.assertEqual(contract.formatting_contract["target_header"], "Sales")
        self.assertTrue(good["valid"], good)
        self.assertIn(
            "workbook_transaction_conditional_formatting_rule_missing",
            {item["code"] for item in wrong["repairable_violations"]},
        )
        self.assertEqual(streaming_contract.write_set[0].a1_range, "B2:B4")
        self.assertTrue(streaming_good["valid"], streaming_good)
        self.assertNotIn(
            "workbook_transaction_target_unwritten",
            {item["code"] for item in streaming_good["repairable_violations"]},
        )
        self.assertIn(
            "workbook_transaction_conditional_formatting_rule_missing",
            {item["code"] for item in streaming_wrong["repairable_violations"]},
        )

    def test_value_dependent_highlight_requires_conditional_format_rule(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw_path = root / "raw.xlsx"
            candidate_path = root / "candidate.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Sheet1"
            sheet.append(["Gross Profit"])
            sheet.append([10])
            sheet.append([20])
            sheet.append([30])
            workbook.save(raw_path)
            sheet["A4"].fill = PatternFill(fill_type="solid", fgColor="00FF00")
            workbook.save(candidate_path)
            workbook.close()
            instruction = (
                "Highlight cells in target range Sheet1!A2:A4 with a green "
                "background if their values are above average."
            )
            contract = compile_workbook_semantics(
                public_input=raw_path,
                instruction=instruction,
            )
            report = validate_workbook_transaction(
                public_input=raw_path,
                candidate=candidate_path,
                instruction=instruction,
                contract=contract,
            )

        self.assertEqual(
            contract.formatting_contract["mode"],
            "dynamic_conditional_formatting",
        )
        self.assertIn(
            "workbook_transaction_conditional_formatting_rule_missing",
            {item["code"] for item in report["repairable_violations"]},
        )

    def test_unrelated_if_sentence_does_not_make_static_style_dynamic(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            workbook.active.append(["Status"])
            workbook.active.append(["Married"])
            workbook.save(path)
            workbook.close()
            contract = compile_workbook_semantics(
                public_input=path,
                instruction=(
                    "Highlight married respondents with a yellow background. "
                    "If the task creates a new sheet, place it at the front."
                ),
            )

        self.assertEqual(contract.formatting_contract, {})
        self.assertEqual(contract.operation_family, "formatting")
        self.assertEqual(contract.operation_capabilities, ("formatting",))

    def test_categorical_record_formatting_binds_only_public_matching_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw_path = root / "raw.xlsx"
            good_path = root / "good.xlsx"
            bad_path = root / "bad.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.append(["Respondents", "Sex", "Civil Status", "Education"])
            sheet.append([1, "Female", "Single", "College"])
            sheet.append([2, "Male", "Married", "High School"])
            sheet.append([3, "Female", "Widow", "College"])
            sheet.append([4, "Female", "Married", "Elementary"])
            workbook.save(raw_path)
            fill = PatternFill(fill_type="solid", fgColor="00FFFF00")
            for row in (3, 5):
                for column in range(1, 5):
                    sheet.cell(row=row, column=column).fill = fill
            workbook.save(good_path)
            for column in range(1, 5):
                sheet.cell(row=2, column=column).fill = fill
            workbook.save(bad_path)
            workbook.close()
            instruction = "Highlight married respondents with white text and yellow fill."
            contract = compile_workbook_semantics(
                public_input=raw_path,
                instruction=instruction,
            )
            good = validate_workbook_transaction(
                public_input=raw_path,
                candidate=good_path,
                instruction=instruction,
                contract=contract,
            )
            bad = validate_workbook_transaction(
                public_input=raw_path,
                candidate=bad_path,
                instruction=instruction,
                contract=contract,
            )
            with patch(
                "tableflow.processing.runtime.workbook_semantic_compiler.is_large_workbook_package",
                return_value=True,
            ):
                streaming_contract = compile_workbook_semantics(
                    public_input=raw_path,
                    instruction=instruction,
                    public_profile={"sheets": []},
                )

        self.assertEqual(
            [item.a1_range for item in contract.write_set],
            ["A3:D3", "A5:D5"],
        )
        self.assertEqual(
            [item.a1_range for item in streaming_contract.write_set],
            ["A3:D3", "A5:D5"],
        )
        self.assertTrue(good["valid"], good)
        self.assertIn(
            "workbook_transaction_cells_changed_outside_typed_write_set",
            {item["code"] for item in bad["hard_violations"]},
        )

    def test_row_sort_authorizes_reorder_but_not_row_content_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw_path = root / "raw.xlsx"
            sorted_path = root / "sorted.xlsx"
            corrupt_path = root / "corrupt.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "People"
            sheet.append(["Name", "Sex", "Score"])
            sheet.append(["Kai", "M", 20])
            sheet.append(["Ari", "F", 30])
            sheet.append(["Bo", "F", 10])
            workbook.save(raw_path)
            for row, values in enumerate(
                (["Ari", "F", 30], ["Bo", "F", 10], ["Kai", "M", 20]),
                start=2,
            ):
                for column, value in enumerate(values, start=1):
                    sheet.cell(row=row, column=column, value=value)
            workbook.save(sorted_path)
            sheet["C2"] = 999
            workbook.save(corrupt_path)
            workbook.close()

            instruction = "Sort the data by the Sex column from A to Z."
            contract = compile_workbook_semantics(
                public_input=raw_path,
                instruction=instruction,
            )
            sorted_report = validate_workbook_transaction(
                public_input=raw_path,
                candidate=sorted_path,
                instruction=instruction,
                contract=contract,
            )
            corrupt_report = validate_workbook_transaction(
                public_input=raw_path,
                candidate=corrupt_path,
                instruction=instruction,
                contract=contract,
            )

        self.assertEqual(contract.operation_family, "row_reorder")
        self.assertEqual(
            contract.output_layout_contract["mode"],
            "existing_table_row_reorder",
        )
        self.assertIn(
            ("People", "A1:C4"),
            contract.authorized_ranges(),
        )
        self.assertTrue(sorted_report["valid"], sorted_report)
        self.assertIn(
            "workbook_transaction_row_reorder_changed_row_content",
            {item["code"] for item in corrupt_report["hard_violations"]},
        )

    def test_operation_family_prefers_concrete_work_over_generic_error_tail(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            _formula_gap_workbook(path)

            completion = compile_workbook_semantics(
                public_input=path,
                instruction=(
                    "Complete the financial model and calculate the margin. "
                    "Finally, identify and fix any calculation errors."
                ),
            )
            formatting = compile_workbook_semantics(
                public_input=path,
                instruction=(
                    "Audit and fix the workbook. It uses a font-color convention; "
                    "correct cells whose font color does not match their contents."
                ),
            )
            pure_highlight = compile_workbook_semantics(
                public_input=path,
                instruction="Highlight values above average with a red fill.",
            )
            calculated_highlight = compile_workbook_semantics(
                public_input=path,
                instruction=(
                    "Calculate Gross Profit with the given formula, then highlight "
                    "values above average with a green fill."
                ),
            )
            chart_on_new_sheet = compile_workbook_semantics(
                public_input=path,
                instruction="Create a line chart from the data on a new worksheet.",
            )
            reverse_new_sheet = compile_workbook_semantics(
                public_input=path,
                instruction=(
                    "Under column A named Year_Profit in a new sheet, display the "
                    "Year as text appended by '_' with the corresponding Profit value."
                ),
            )

            self.assertEqual(completion.operation_family, "formula_completion")
            self.assertEqual(formatting.operation_family, "formatting")
            self.assertEqual(pure_highlight.operation_family, "formatting")
            self.assertEqual(calculated_highlight.operation_family, "formula_completion")
            self.assertEqual(
                calculated_highlight.operation_capabilities,
                ("formula_completion", "formatting"),
            )
            self.assertEqual(chart_on_new_sheet.operation_family, "visualization")
            self.assertEqual(
                chart_on_new_sheet.operation_capabilities,
                ("visualization", "new_sheet"),
            )
            self.assertEqual(reverse_new_sheet.operation_family, "new_sheet")
            self.assertIn("new_sheet", reverse_new_sheet.operation_capabilities)

    def test_streaming_large_profile_keeps_catalog_and_explicit_target(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            _formula_gap_workbook(path)
            with patch.dict(
                "os.environ",
                {"DF_PROCESSING_SDK_WORKBOOK_SEMANTIC_ENGINE_V1": "1"},
            ), patch(
                "tableflow.processing.runtime.workbook_public_profile.is_large_workbook_package",
                return_value=True,
            ):
                profile = profile_workbook(
                    path,
                    task_objective="Write the formula to target range Forecast!C10.",
                )

            self.assertTrue(profile["profile_policy"]["streaming_large_workbook_profile"])
            self.assertEqual(profile["sheet_catalog"][0]["sheet"], "Forecast")
            self.assertEqual(
                profile["sheets"][0]["candidate_target_regions"][0]["range"],
                "C10",
            )

    def test_streaming_profile_binds_fuzzy_public_sheet_and_metric_label(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Employees Expenses"
            for coordinate, value in (("B4", 2024), ("C4", 2025), ("D4", 2026)):
                sheet[coordinate] = value
            sheet["A10"] = "SEO Salary"
            sheet["B10"] = "=B6"
            for coordinate in ("B10", "C10", "D10"):
                sheet[coordinate].number_format = "$#,##0"
            workbook.save(path)
            workbook.close()
            instruction = "In the Employee Expense sheet, calculate SEO Salary for all periods."
            with patch.dict(
                "os.environ",
                {"DF_PROCESSING_SDK_WORKBOOK_SEMANTIC_ENGINE_V1": "1"},
            ), patch(
                "tableflow.processing.runtime.workbook_public_profile.is_large_workbook_package",
                return_value=True,
            ):
                profile = profile_workbook(path, task_objective=instruction)

            self.assertEqual(profile["task_mentioned_sheets"], ["Employees Expenses"])
            anchor = profile["sheets"][0]["task_label_anchors"][0]
            self.assertEqual(anchor["label"], "SEO Salary")
            self.assertEqual(anchor["candidate_write_ranges"], ["C10:D10"])
            self.assertEqual(anchor["adjacent_formula_seeds"], ["B10"])

    def test_streaming_large_compiler_retains_formula_consensus(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            _formula_gap_workbook(path)
            with patch(
                "tableflow.processing.runtime.workbook_semantic_compiler.is_large_workbook_package",
                return_value=True,
            ):
                contract = compile_workbook_semantics(
                    public_input=path,
                    instruction="Write the formula to target range Forecast!C10.",
                    public_profile={"sheets": []},
                )

            self.assertTrue(contract.preservation_contract["streaming_large_workbook"])
            self.assertEqual(contract.write_set[0].a1_range, "C10")
            self.assertEqual(contract.formula_proposals[0].formula, "=C6/C7")
            self.assertTrue(contract.formula_dependency_graph["streaming_large_workbook"])

    def test_streaming_audit_repairs_two_sided_hardcode_outlier(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw_path = root / "raw.xlsx"
            candidate_path = root / "candidate.xlsx"
            output_path = root / "output.xlsx"
            _formula_gap_workbook(raw_path)
            workbook = load_workbook(raw_path)
            workbook["Forecast"]["C10"] = 999
            workbook.save(raw_path)
            workbook.save(candidate_path)
            workbook.close()
            instruction = "Audit and fix formula errors and embedded hardcodes in this workbook."
            with patch(
                "tableflow.processing.runtime.workbook_semantic_compiler.is_large_workbook_package",
                return_value=True,
            ):
                contract = compile_workbook_semantics(
                    public_input=raw_path,
                    instruction=instruction,
                    public_profile={"sheets": []},
                )
            proposal = next(item for item in contract.formula_proposals if item.cell == "C10")
            self.assertEqual(proposal.formula, "=C6/C7")
            self.assertIn("public_formula_outlier_consensus", proposal.evidence)

            with patch(
                "tableflow.processing.runtime.workbook_local_repair.is_large_workbook_package",
                return_value=True,
            ):
                report = run_bounded_local_repair(
                    public_input=raw_path,
                    candidate=candidate_path,
                    output_path=output_path,
                    instruction=instruction,
                    contract=contract,
                )

            self.assertTrue(report["committed"])
            repaired = load_workbook(output_path, data_only=False)
            self.assertEqual(repaired["Forecast"]["C10"].value, "=C6/C7")
            repaired.close()

    def test_audit_outlier_excludes_distinct_style_assumption(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            _formula_gap_workbook(path)
            workbook = load_workbook(path)
            sheet = workbook["Forecast"]
            sheet["C10"] = 0.15
            font = copy(sheet["C10"].font)
            font.color = "0000FF"
            sheet["C10"].font = font
            workbook.save(path)
            workbook.close()

            contract = compile_workbook_semantics(
                public_input=path,
                instruction="Audit and fix formula errors and embedded hardcodes.",
            )

            self.assertFalse(any(item.cell == "C10" for item in contract.formula_proposals))

    def test_generic_audit_does_not_infer_across_different_metric_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            for row, year in ((2, 2022), (3, 2023), (4, 2024)):
                sheet.cell(row, 1, year)
                sheet.cell(row, 4).number_format = "0.0%"
            sheet["D2"] = "=AVERAGE($B2:$C2)"
            sheet["D3"] = "=AVERAGE(B3:D3)"
            sheet["D4"] = "=AVERAGE($B4:$C4)"
            workbook.save(path)
            workbook.close()

            contract = compile_workbook_semantics(
                public_input=path,
                instruction="Audit and fix formula errors in this workbook.",
            )

            self.assertFalse(any(item.cell == "D3" for item in contract.formula_proposals))

    def test_formula_consensus_rejects_incomplete_error_translation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            workbook.create_sheet("Other")
            for coordinate, year in (("B4", 2024), ("C4", 2025), ("D4", 2026)):
                sheet[coordinate] = year
            for coordinate in ("B10", "C10", "D10"):
                sheet[coordinate].number_format = "0.0%"
            sheet["B10"] = "='Other'!#REF!"
            sheet["D10"] = "='Other'!#REF!"
            workbook.save(path)
            workbook.close()

            contract = compile_workbook_semantics(
                public_input=path,
                instruction="Write the formula to target range Model!C10.",
            )

            self.assertFalse(any(item.cell == "C10" for item in contract.formula_proposals))

    def test_period_extension_does_not_backfill_before_first_seed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            sheet["A10"] = "Change in Working Capital"
            for coordinate, year in (
                ("B4", 2024),
                ("C4", 2025),
                ("D4", 2026),
                ("E4", 2027),
            ):
                sheet[coordinate] = year
            for coordinate in ("B10", "C10", "D10", "E10"):
                sheet[coordinate].number_format = "$#,##0"
            sheet["C10"] = "=B9-C9"
            sheet["D10"] = "=C9-D9"
            workbook.save(path)
            workbook.close()

            contract = compile_workbook_semantics(
                public_input=path,
                instruction=(
                    "Calculate target range Model!B10:E10 for forecast years "
                    "2025-2027."
                ),
            )
            proposals = {item.cell: item for item in contract.formula_proposals}

            self.assertNotIn("B10", proposals)
            self.assertEqual(proposals["E10"].formula, "=D9-E9")
            self.assertEqual(proposals["E10"].rule, "period_aligned_formula_extension")

    def test_period_filter_uses_the_target_metric_clause(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Revenue Drivers"
            for column, header in enumerate(
                ("FY23A", "FY24A", "FY25A", "FY26E", "FY27E", "FY28E", "FY29E", "FY30E"),
                start=6,
            ):
                sheet.cell(5, column, header)
                sheet.cell(30, column).number_format = "$#,##0"
                letter = sheet.cell(1, column).column_letter
                sheet.cell(28, column, f"={letter}27*{letter}26/100")
            sheet["I9"] = 1380
            sheet["J9"] = 2000
            sheet["K9"] = 2550
            sheet["B30"] = "Total Revenue"
            sheet["L30"] = "=L10+L16+L22"
            sheet["M30"] = "=M10+M16+M22"
            workbook.save(path)
            workbook.close()
            instruction = (
                "In the IS sheet, calculate Gross Margin for FY20A-FY30E. "
                "In the Revenue Drivers sheet, calculate Total Revenue for FY25A-FY30E "
                "in target range 'Revenue Drivers'!F30:M30."
            )

            contract = compile_workbook_semantics(
                public_input=path,
                instruction=instruction,
            )
            proposals = {
                item.cell: item
                for item in contract.formula_proposals
                if item.sheet == "Revenue Drivers"
            }

            self.assertNotIn("F30", proposals)
            self.assertNotIn("G30", proposals)
            self.assertEqual(proposals["H30"].formula, "=H10+H16+H22")
            self.assertEqual(proposals["K30"].formula, "=K10+K16+K22")
            target_region = next(
                item
                for item in contract.write_set
                if item.sheet == "Revenue Drivers" and "30" in item.a1_range
            )
            j_binding = next(item for item in target_region.period_axis if item.index == 10)
            self.assertEqual(j_binding.header_cell, "J5")

    def test_period_axis_resolves_bounded_formula_linked_headers(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            model = workbook.active
            model.title = "Model"
            graphs = workbook.create_sheet("Graphs")
            dates = workbook.create_sheet("Dates")
            source = workbook.create_sheet("BS")
            graphs["C3"] = 2019
            dates["D5"] = datetime(2025, 3, 31)
            source["B18"] = "Trade and Other Receivables"
            source["B19"] = "Changes in Working Capital"
            model["B5"] = "=Graphs!C3"
            for column in range(3, 12):
                previous = model.cell(5, column - 1).coordinate
                model.cell(5, column, f"={previous}+1")
            model["M5"] = "='Dates'!D5"
            model["N5"] = "=EOMONTH(M5,3)"
            model["A10"] = "Margin"
            for column in range(2, 15):
                model.cell(10, column).number_format = "0.0%"
            model["B10"] = "=B8/B9"
            model["K10"] = "=K8/K9"
            model["M10"] = "=M8/M9"
            model["N10"] = "=N8/N9"
            model["B15"] = "=+BS!B18"
            model["B16"] = "=+BS!B19"
            for column in range(3, 12):
                model.cell(15, column).number_format = "$#,##0"
                model.cell(16, column).number_format = "$#,##0"
            workbook.save(path)
            workbook.close()

            contract = compile_workbook_semantics(
                public_input=path,
                instruction=(
                    "In the Model sheet, calculate Margin for FY2019-FY2028 in "
                    "target range Model!B10:K10."
                ),
            )
            target = next(
                item
                for item in contract.write_set
                if item.sheet == "Model" and item.a1_range == "B10:K10"
            )
            self.assertEqual(
                [item.normalized_period for item in target.period_axis],
                [str(year) for year in range(2019, 2029)],
            )

            month_contract = compile_workbook_semantics(
                public_input=path,
                instruction=(
                    "In the Model sheet, calculate Margin in target range "
                    "Model!M10:N10."
                ),
            )
            month_target = next(
                item
                for item in month_contract.write_set
                if item.sheet == "Model" and item.a1_range == "M10:N10"
            )
            self.assertEqual(
                [item.normalized_period for item in month_target.period_axis],
                ["2025-03-31", "2025-06"],
            )

            label_instruction = (
                "In the Model sheet, link Trade and Other Receivables for "
                "FY2019-FY2028 from the BS sheet, then calculate Change in "
                "Working Capital for FY2019-FY2028."
            )
            with patch.dict(
                "os.environ",
                {
                    "DF_PROCESSING_SDK_WORKBOOK_PROFILE_V2": "1",
                    "DF_PROCESSING_SDK_WORKBOOK_TARGET_HYPOTHESES_V1": "1",
                },
            ):
                profile = profile_workbook(path, task_objective=label_instruction)
                label_contract = compile_workbook_semantics(
                    public_input=path,
                    instruction=label_instruction,
                    public_profile=profile,
                )
            label_target = next(
                item
                for item in label_contract.write_set
                if item.sheet == "Model" and item.a1_range == "C15:K15"
            )
            self.assertEqual(label_target.label, "Trade and Other Receivables")
            change_target = next(
                item
                for item in label_contract.write_set
                if item.sheet == "Model" and item.a1_range == "C16:K16"
            )
            self.assertEqual(change_target.label, "Changes in Working Capital")
            model_profile = next(
                item for item in profile["sheets"] if item["sheet"] == "Model"
            )
            label_anchor = next(
                item
                for item in model_profile["task_label_anchors"]
                if item["cell"] == "B15"
            )
            self.assertIn("formula_linked_public_label", label_anchor["evidence"])

    def test_streaming_large_transaction_detects_label_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw_path = root / "raw.xlsx"
            candidate_path = root / "candidate.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            sheet["A1"] = "Revenue"
            workbook.save(raw_path)
            sheet["A1"] = 999
            sheet["C5"] = "=1+1"
            workbook.save(candidate_path)
            workbook.close()
            instruction = "Write the requested formula to target range Model!C5."
            contract = compile_workbook_semantics(
                public_input=raw_path,
                instruction=instruction,
            )
            with patch(
                "tableflow.processing.runtime.workbook_transaction.is_large_workbook_package",
                return_value=True,
            ):
                validation = validate_workbook_transaction(
                    public_input=raw_path,
                    candidate=candidate_path,
                    instruction=instruction,
                    contract=contract,
                )

            self.assertTrue(validation["evidence"]["streaming_large_workbook"])
            self.assertIn(
                "workbook_transaction_text_label_overwritten",
                {item["code"] for item in validation["hard_violations"]},
            )
            self.assertEqual(validation["safe_rollback_actions"][0]["new_value"], "Revenue")

    def test_runner_integration_uses_nested_public_input_profile(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw_path = root / "input.xlsx"
            output_dir = root / "output"
            candidate_path = output_dir / "output.xlsx"
            output_dir.mkdir()
            _formula_gap_workbook(raw_path)
            _formula_gap_workbook(candidate_path)
            instruction = "In the Forecast sheet, calculate EBITDA Margin for all periods."
            manifest = [{"workspace_path": str(raw_path), "input_index": 1}]
            with patch.dict(
                "os.environ",
                {"DF_PROCESSING_SDK_WORKBOOK_SEMANTIC_ENGINE_V1": "1"},
            ):
                profile = build_public_profile(manifest, task_objective=instruction)
                contracts, compilation = _compile_workbook_semantic_contracts(
                    manifest=manifest,
                    task_objective=instruction,
                    workbook_task_contract={},
                    public_profile=profile,
                )
                transaction = _finalize_workbook_semantics(
                    contracts=contracts,
                    output_dir=output_dir,
                    task_objective=instruction,
                )

            self.assertTrue(compilation["valid"])
            self.assertTrue(any(item.a1_range == "C10" for item in contracts[0].write_set))
            self.assertTrue(transaction["committed"])
            repaired = load_workbook(candidate_path, data_only=False)
            self.assertEqual(repaired["Forecast"]["C10"].value, "=C6/C7")
            repaired.close()

    def test_compiler_builds_typed_write_set_periods_and_formula_dependencies(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            _formula_gap_workbook(path)

            with patch.dict(
                "os.environ",
                {"DF_PROCESSING_SDK_WORKBOOK_SEMANTIC_ENGINE_V1": "1"},
            ):
                contract = compile_workbook_semantics(
                    public_input=path,
                    instruction="In the Forecast sheet, calculate EBITDA Margin for all periods.",
                )

            target = next(
                item
                for item in contract.write_set
                if item.sheet == "Forecast" and item.a1_range == "C10"
            )
            self.assertEqual(target.role, "output")
            self.assertEqual(target.value_kind, "formula")
            self.assertEqual(target.unit, "percent")
            self.assertEqual(target.confidence, "high")
            self.assertEqual([item.normalized_period for item in target.period_axis], ["2025"])
            proposal = next(item for item in contract.formula_proposals if item.cell == "C10")
            self.assertEqual(proposal.formula, "=C6/C7")
            self.assertEqual(proposal.rule, "two_sided_formula_consensus")
            self.assertIn("Forecast!B6", contract.formula_dependency_graph["nodes"]["Forecast!B10"]["dependencies"])

    def test_compiler_formula_graph_reports_cycles(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "cycle.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet["A1"] = "=B1"
            sheet["B1"] = "=A1"
            workbook.save(path)
            workbook.close()

            contract = compile_workbook_semantics(
                public_input=path,
                instruction="Fix the broken formulas in Sheet.",
            )

            self.assertFalse(contract.formula_dependency_graph["acyclic"])
            self.assertEqual(contract.formula_dependency_graph["cycle_count"], 1)

    def test_public_target_range_resolver_requires_public_target_context(self) -> None:
        ranges = resolve_public_target_ranges(
            instruction=(
                "Use python3 and inspect Sheet1. Write the result to target range "
                "'Model'!$C$5:$D$5."
            ),
            workbook_task_contract={},
            sheet_names=["Model"],
        )
        self.assertEqual(ranges, [("Model", "C5:D5")])

    def test_transaction_identifies_and_repairs_outside_label_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw_path = root / "raw.xlsx"
            candidate_path = root / "candidate.xlsx"
            output_path = root / "repaired.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            sheet["A1"] = "Revenue"
            sheet["C5"] = None
            workbook.save(raw_path)
            sheet["A1"] = 999
            sheet["C5"] = "=1+1"
            workbook.save(candidate_path)
            workbook.close()
            instruction = "Write the requested formula to target range Model!C5."
            contract = compile_workbook_semantics(
                public_input=raw_path,
                instruction=instruction,
            )

            validation = validate_workbook_transaction(
                public_input=raw_path,
                candidate=candidate_path,
                instruction=instruction,
                contract=contract,
            )
            self.assertIn(
                "workbook_transaction_text_label_overwritten",
                {item["code"] for item in validation["hard_violations"]},
            )
            self.assertEqual(validation["safe_rollback_actions"][0]["cell"], "A1")

            report = run_bounded_local_repair(
                public_input=raw_path,
                candidate=candidate_path,
                output_path=output_path,
                instruction=instruction,
                contract=contract,
                initial_validation=validation,
            )
            self.assertTrue(report["committed"])
            repaired = load_workbook(output_path, data_only=False)
            self.assertEqual(repaired["Model"]["A1"].value, "Revenue")
            self.assertEqual(repaired["Model"]["C5"].value, "=1+1")
            repaired.close()

    def test_bounded_repair_refuses_partial_repair_of_shifted_label_block(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw_path = root / "raw.xlsx"
            candidate_path = root / "candidate.xlsx"
            output_path = root / "output.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            for row in range(1, 11):
                sheet.cell(row, 1, f"Label {row}")
            workbook.save(raw_path)
            sheet.delete_rows(1, 1)
            workbook.save(candidate_path)
            workbook.close()
            instruction = "Write the formula to target range Model!C20."
            contract = compile_workbook_semantics(
                public_input=raw_path,
                instruction=instruction,
            )

            report = run_bounded_local_repair(
                public_input=raw_path,
                candidate=candidate_path,
                output_path=output_path,
                instruction=instruction,
                contract=contract,
            )

            self.assertFalse(report["committed"])
            self.assertEqual(
                report["commit_reason"],
                "structural_label_shift_requires_row_transaction",
            )
            self.assertEqual(report["structural_repair_required"]["row_offset"], 1)
            retained = load_workbook(output_path, data_only=False)
            self.assertEqual(retained["Model"]["A1"].value, "Label 2")
            retained.close()

    def test_formula_write_set_does_not_authorize_structural_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw_path = root / "raw.xlsx"
            candidate_path = root / "candidate.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            sheet["C5"] = None
            workbook.save(raw_path)
            sheet.merge_cells("C5:D5")
            sheet["C5"] = "=1+1"
            workbook.save(candidate_path)
            workbook.close()
            instruction = "Write the requested formula to target range Model!C5:D5."
            contract = compile_workbook_semantics(
                public_input=raw_path,
                instruction=instruction,
            )

            validation = validate_workbook_transaction(
                public_input=raw_path,
                candidate=candidate_path,
                instruction=instruction,
                contract=contract,
            )

            self.assertIn(
                "workbook_merged_ranges_changed_outside_public_write_set",
                {item["code"] for item in validation["hard_violations"]},
            )
            with patch(
                "tableflow.processing.runtime.workbook_transaction.is_large_workbook_package",
                return_value=True,
            ):
                streaming_validation = validate_workbook_transaction(
                    public_input=raw_path,
                    candidate=candidate_path,
                    instruction=instruction,
                    contract=contract,
                )
            self.assertIn(
                "workbook_transaction_merged_ranges_changed",
                {item["code"] for item in streaming_validation["hard_violations"]},
            )

    def test_noop_serializer_changes_are_not_treated_as_model_mutations(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw_path = root / "raw.xlsx"
            rewritten_path = root / "rewritten.xlsx"
            candidate_path = root / "candidate.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            sheet["A1"] = 1
            sheet["B1"] = 1.1
            workbook.save(raw_path)
            workbook.close()

            replaced = False
            with zipfile.ZipFile(raw_path, "r") as source, zipfile.ZipFile(
                rewritten_path,
                "w",
            ) as destination:
                for item in source.infolist():
                    payload = source.read(item.filename)
                    if item.filename == "xl/worksheets/sheet1.xml":
                        updated = payload.replace(
                            b"<v>1.1</v>",
                            b"<v>1.0863974799127811</v>",
                        )
                        replaced = updated != payload
                        payload = updated
                    destination.writestr(item, payload)
            self.assertTrue(replaced)
            rewritten_path.replace(raw_path)

            candidate = load_workbook(raw_path, data_only=False)
            candidate["Model"]["A1"] = 2
            candidate.save(candidate_path)
            candidate.close()
            instruction = "Write 2 to target range Model!A1."
            contract = compile_workbook_semantics(
                public_input=raw_path,
                instruction=instruction,
            )
            validation = validate_workbook_transaction(
                public_input=raw_path,
                candidate=candidate_path,
                instruction=instruction,
                contract=contract,
            )

        mutation = validation["evidence"]["mutation_diff"]
        self.assertTrue(validation["valid"], validation)
        self.assertEqual(mutation["evidence"]["outside_write_set_cell_change_count"], 0)
        self.assertEqual(
            mutation["evidence"]["serializer_normalized_cells"],
            ["Model!B1"],
        )

    def test_bounded_repair_fills_proven_formula_gap_and_preserves_unrelated_zip_entry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw_path = root / "raw.xlsx"
            candidate_path = root / "candidate.xlsx"
            output_path = root / "output.xlsx"
            _formula_gap_workbook(raw_path)
            _formula_gap_workbook(candidate_path)
            with zipfile.ZipFile(candidate_path, "a") as archive:
                archive.writestr("customXml/audit-marker.txt", b"preserve-me")
            instruction = "In the Forecast sheet, calculate EBITDA Margin for all periods."
            with patch.dict(
                "os.environ",
                {"DF_PROCESSING_SDK_WORKBOOK_SEMANTIC_ENGINE_V1": "1"},
            ):
                contract = compile_workbook_semantics(
                    public_input=raw_path,
                    instruction=instruction,
                )
            report = run_bounded_local_repair(
                public_input=raw_path,
                candidate=candidate_path,
                output_path=output_path,
                instruction=instruction,
                contract=contract,
            )

            self.assertTrue(report["committed"])
            self.assertEqual(report["action_counts"], {"two_sided_formula_consensus": 1})
            repaired = load_workbook(output_path, data_only=False)
            self.assertEqual(repaired["Forecast"]["C10"].value, "=C6/C7")
            repaired.close()
            with zipfile.ZipFile(output_path, "r") as archive:
                self.assertEqual(archive.read("customXml/audit-marker.txt"), b"preserve-me")
            self.assertTrue(report["cell_transaction"]["unrelated_entry_hashes_preserved"])

    def test_bounded_repair_uses_short_atomic_names_in_deep_result_tree(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw_path = root / "raw.xlsx"
            candidate_path = root / "candidate.xlsx"
            output_path = (
                root
                / ("research-" + "a" * 48)
                / ("results-" + "b" * 48)
                / ("financial-model-" + "c" * 32)
                / "01_01_output.xlsx"
            )
            _formula_gap_workbook(raw_path)
            _formula_gap_workbook(candidate_path)
            instruction = "Calculate EBITDA Margin in target range Forecast!C10."
            contract = compile_workbook_semantics(
                public_input=raw_path,
                instruction=instruction,
            )

            report = run_bounded_local_repair(
                public_input=raw_path,
                candidate=candidate_path,
                output_path=output_path,
                instruction=instruction,
                contract=contract,
            )

            self.assertTrue(report["committed"], report)
            self.assertTrue(output_path.is_file())


def _formula_gap_workbook(path: Path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Forecast"
    sheet["A10"] = "EBITDA Margin %"
    for coordinate, year in (("B4", 2024), ("C4", 2025), ("D4", 2026)):
        sheet[coordinate] = year
    for column, revenue, ebitda in (("B", 100, 20), ("C", 120, 30), ("D", 140, 42)):
        sheet[f"{column}6"] = ebitda
        sheet[f"{column}7"] = revenue
        sheet[f"{column}10"].number_format = "0.0%"
    sheet["B10"] = "=B6/B7"
    sheet["D10"] = "=D6/D7"
    workbook.save(path)
    workbook.close()


if __name__ == "__main__":
    unittest.main()
