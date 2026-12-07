"""Stage | Mechanism | Tag | Requirements
-------|-----------|-----|-------------
HEALTH | Report readiness without opening project files | [mandatory] | R1
TEMPLATES | Generate Rules and CTPEdQA workbook templates | [mandatory] | R2-R3
INGEST | Parse bounded operation rules and cached QA expectations | [mandatory] | R4,R6,R9,R18
PROJECT | Load one Gamefile project through the shared app model | [mandatory] | R5
TRANSFORM | Apply ordered rules through File.mass_modify | [mandatory] | R7-R8,R12
COMPARE | Compare final scalar values with complete workbook expectations | [mandatory] | R9-R10
PREVIEW | Return rule summaries and QA mismatches without file writes | [mandatory] | R11
PUBLISH | Stage changed files as an atomic relative-path overlay | [mandatory] | R13-R14
CLI | Run required QA and publish through the same service functions | [mandatory] | R17
TARGETED | Seed a named Entry value and transform only that Entry | [mandatory] | R19-R22
PROGRESS | Render per-rule Entry traversal in the service terminal | [mandatory] | R16
SERVE | Expose preview/apply over a loopback-only FastAPI service | [mandatory] | R1,R4,R15-R16

R1. When GET /health is called, the system shall return readiness without reading project data.
R2. When the Rules template route is called, the system shall return the exact operation workbook schema.
R3. When the QA template route is called, the system shall return the exact expectation workbook schema.
R4. When preview or apply is called, the system shall accept the Rules workbook and optional QA workbook; apply shall also require an output directory.
R5. When a Gamefile is loaded, the system shall delegate path inference and validation to app.load_gamefile.
R6. When a Rules workbook is read, the system shall require one sheet, exact headers, 1-500 rules, <=10 MiB, and no formula-typed operation cells.
R7. When a rule is executed, the system shall resolve one declared .ces and exact field path, apply an allowlisted operation, and preserve worksheet order across all Entries.
R8. When Formula is used, the system shall delegate to File.mass_modify and app.resolve_project_formula_reference.
R9. When QA is supplied, the system shall require formula cells with cached scalar values, unique target keys, and complete target coverage.
R10. When QA runs, the system shall compare final in-memory values to cached expectations and report every mismatch.
R11. When preview runs, the system shall return counts, samples, QA results, and relative changed paths without writing files.
R12. When apply runs, the system shall stage changed data Files relative to the inferred data root after all rules and QA complete.
R13. When publication succeeds, the system shall atomically rename a complete temporary sibling to a new output directory outside the source root.
R14. If workbook, project, rule, QA, serialization, or publication validation fails, then the system shall leave sources and destination untouched.
R15. When the service is launched, the system shall bind only to 127.0.0.1.
R16. When an API rule runs, the system shall render and close a terminal progress bar without streaming it through HTTP.
R17. When CLI apply runs, the system shall require both workbooks and use the API transformation and publication functions.
R18. When Excel expectations are read, the system shall use cached values and reject missing caches.
R19. When a targeted Rules worksheet is read, the system shall require exact StructureFile, EntryName, FieldPath, InputValue, Operation, Operand columns.
R20. When a targeted rule runs, the system shall resolve one unique Entry by name, set its mapped input, then apply the operation only to that Entry.
R21. When QA runs for targeted rules, the system shall require exactly one expectation for each targeted Entry and field, and reject extras.
R22. If a targeted Entry is missing or ambiguous, then the system shall stop before publishing any overlay.

CLOSED
- Excel formulas are never evaluated by CTPEd; formula cells are read only for their saved cached result.
- A cache's recalculation timestamp cannot be proved from the XLSX value alone; the operator must recalculate and save before a run.
- Apply produces a changed-file overlay for a generator staging handoff; it does not publish into a generator-owned scenario directory.
- The existing Tk app remains independent of FastAPI and openpyxl.

Preconditions: caller supplies an accessible Gamefile, default.ced, Structure directory, editable format-1/3 target Files, and (for QA) a recalculated workbook with complete expectations. Targeted rules also require unique named Entries.
Failures: invalid inputs, mismatches, serialization, or publication errors leave source files and output destination untouched.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from io import BytesIO
import argparse
from decimal import Decimal, InvalidOperation
import json
import math
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any
from zipfile import BadZipFile

from fastapi import FastAPI, File as UploadField, Form, HTTPException, UploadFile
from fastapi.responses import Response
from openpyxl.comments import Comment
from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from tqdm import tqdm

from app import (
    LoadedProject,
    load_gamefile,
    resolve_project_formula_reference,
    resolve_project_structure_file,
)
from file import File as DataFile


MAX_WORKBOOK_BYTES = 10 * 1024 * 1024
MAX_RULES = 500
MAX_QA_ROWS = 100_000
RULE_HEADERS = ("StructureFile", "FieldPath", "Operation", "Operand")
TARGET_RULE_HEADERS = (
    "StructureFile", "EntryName", "FieldPath", "InputValue", "Operation", "Operand"
)
QA_HEADERS = ("StructureFile", "EntryOrdinal", "FieldPath", "Expected")
QA_SHEET = "CTPEdQA"
SUPPORTED_OPERATIONS = {"set", "concatenate", "add", "multiply", "formula"}
WORKBOOK_MEDIA_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)


@dataclass(frozen=True)
class TransformRule:
    """One ordered workbook row.

    Require: values were validated against the Rules worksheet contract.
    Guarantee: retain the source row number and canonical operation name.
    Maintain: do not mutate the project or workbook.
    Assert: operand and field identifiers are nonempty strings.
    """

    row_number: int
    structure_file: str
    field_path: str
    operation: str
    operand: str
    entry_name: str | None = None
    input_value: str | None = None


@dataclass(frozen=True)
class QAExpectation:
    """One cached expected scalar keyed to a final project value.

    Require: the row came from a validated CTPEdQA worksheet.
    Guarantee: retain its workbook row and canonical target coordinates.
    Maintain: do not evaluate the Excel formula or mutate the project.
    Assert: expected is a cached scalar and Entry ordinals are one-based.
    """

    row_number: int
    structure_file: str
    entry_ordinal: int
    field_path: str
    formula: str
    expected: str | int | float


@dataclass(frozen=True)
class QAResult:
    """Report one expected-versus-actual project value.

    Require: the expectation key resolves to a loaded Entry and field.
    Guarantee: expose comparable values and a match result for CLI/API output.
    Maintain: do not disclose source paths or alter values.
    Assert: matched is true only when the CTPEd and Excel scalars agree.
    """

    row_number: int
    structure_file: str
    entry_ordinal: int
    entry_name: str
    field_path: str
    formula: str
    expected: str | int | float
    actual: str
    matched: bool


@dataclass(frozen=True)
class RuleResult:
    """Summarize one applied in-memory rule for an API response.

    Require: samples contain only JSON-compatible scalar text.
    Guarantee: identify the rule row, changed count, and bounded examples.
    Maintain: report relative paths rather than disclose unrelated local paths.
    Assert: changed count is nonnegative.
    """

    row_number: int
    structure_file: str
    field_path: str
    operation: str
    changed_entries: int
    samples: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class TransformRun:
    """Hold completed in-memory results and changed output bytes.

    Require: every workbook rule completed without writing source files.
    Guarantee: retain ordered rule results and only byte-changed Files.
    Maintain: changed bytes are keyed by safe paths relative to the data root.
    Assert: no relative path escapes its project root.
    """

    results: tuple[RuleResult, ...]
    changed_files: tuple[tuple[Path, bytes], ...]
    data_root: Path
    qa_results: tuple[QAResult, ...] = ()
    qa_passed: bool | None = None


def create_rules_workbook() -> bytes:
    """Return the blank starter workbook.

    Require: openpyxl can construct an in-memory XLSX workbook.
    Guarantee: return one Rules worksheet with the exact API headers.
    Maintain: no workbook is written to disk.
    Assert: the produced bytes can be loaded by openpyxl.
    """
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Rules"
    sheet.append(RULE_HEADERS)
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = "A1:D1"
    for column, width in zip("ABCD", (22, 28, 18, 48)):
        sheet.column_dimensions[column].width = width
    for cell, description in zip(
        sheet[1],
        (
            "Unique declared .ces filename, such as advance.ces.",
            "Exact displayed scalar path, such as Cost or TransformAdd.Time.",
            "set, concatenate, add, multiply, or formula.",
            "Literal operand; for formula, CTPEd expression text such as value * 1.1.",
        ),
    ):
        cell.comment = Comment(description, "CTPEd Python")
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def create_qa_workbook() -> bytes:
    """Return the blank CTPEdQA expectation workbook.

    Require: openpyxl can create an in-memory workbook.
    Guarantee: return one CTPEdQA sheet with the exact QA headers.
    Maintain: no workbook is written to disk.
    Assert: formula results are supplied by Excel when the operator saves it.
    """
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = QA_SHEET
    sheet.append(QA_HEADERS)
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = "A1:D1"
    for column, width in zip("ABCD", (22, 16, 28, 24)):
        sheet.column_dimensions[column].width = width
    for cell, description in zip(
        sheet[1],
        (
            "Unique declared .ces filename, such as advance.ces.",
            "One-based Entry order in the target data File.",
            "Exact displayed scalar path, such as Cost.",
            "Excel formula whose saved calculated result is the expected value.",
        ),
    ):
        cell.comment = Comment(description, "CTPEd Python")
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def parse_rules_workbook(data: bytes) -> tuple[TransformRule, ...]:
    """Validate an uploaded XLSX and return its ordered rules.

    Require: data is the uploaded workbook and does not exceed the API limit.
    Guarantee: return validated rules or raise ValueError with row context.
    Maintain: do not evaluate Excel formulas or modify workbook bytes.
    Assert: all returned operation names are in SUPPORTED_OPERATIONS.
    """
    if not isinstance(data, bytes):
        raise TypeError("workbook upload must be bytes")
    if not data or len(data) > MAX_WORKBOOK_BYTES:
        raise ValueError("workbook must be nonempty and no larger than 10 MiB")
    try:
        workbook = load_workbook(BytesIO(data), read_only=True, data_only=False)
    except (BadZipFile, InvalidFileException, OSError, ValueError, KeyError, EOFError) as error:
        raise ValueError(f"cannot read XLSX workbook: {error}") from error
    try:
        if workbook.sheetnames != ["Rules"]:
            raise ValueError("workbook must contain exactly one worksheet named Rules")
        sheet = workbook["Rules"]
        if sheet.max_column not in {len(RULE_HEADERS), len(TARGET_RULE_HEADERS)}:
            raise ValueError("Rules worksheet must have exactly four or six columns")
        if sheet.max_row > MAX_RULES + 1:
            raise ValueError(f"Rules worksheet may contain at most {MAX_RULES} rules")
        header = tuple(cell.value for cell in next(sheet.iter_rows(min_row=1, max_row=1)))
        if header == RULE_HEADERS:
            headers = RULE_HEADERS
        elif header == TARGET_RULE_HEADERS:
            headers = TARGET_RULE_HEADERS
        else:
            raise ValueError(
                "Rules row 1 headers must be: "
                + ", ".join(RULE_HEADERS)
                + " or "
                + ", ".join(TARGET_RULE_HEADERS)
            )

        parsed: list[TransformRule] = []
        for row_number, cells in enumerate(
            sheet.iter_rows(min_row=2, max_col=len(headers)), start=2
        ):
            values = tuple(cell.value for cell in cells)
            if all(value is None or value == "" for value in values):
                continue
            if any(cell.data_type == "f" for cell in cells):
                raise ValueError(f"Rules row {row_number}: Excel formulas are not supported")
            if any(value is None or (isinstance(value, str) and not value.strip()) for value in values):
                raise ValueError(f"Rules row {row_number}: all {len(headers)} cells are required")
            if headers == RULE_HEADERS:
                structure_file, field_path, operation, operand_value = values
                entry_name = None
                input_value = None
            else:
                structure_file, entry_name, field_path, input_value_value, operation, operand_value = values
                if not isinstance(entry_name, str) or not entry_name.strip():
                    raise ValueError(f"Rules row {row_number}: EntryName must be nonempty text")
                if isinstance(input_value_value, bool) or not isinstance(
                    input_value_value, (str, int, float)
                ):
                    raise ValueError(f"Rules row {row_number}: InputValue must be text or a number")
                entry_name = entry_name.strip()
                input_value = str(input_value_value).strip()
            if not isinstance(structure_file, str) or Path(structure_file).name != structure_file:
                raise ValueError(f"Rules row {row_number}: StructureFile must be a .ces basename")
            if Path(structure_file).suffix.casefold() != ".ces":
                raise ValueError(f"Rules row {row_number}: StructureFile must end in .ces")
            if not isinstance(field_path, str):
                raise ValueError(f"Rules row {row_number}: FieldPath must be text")
            if not isinstance(operation, str):
                raise ValueError(f"Rules row {row_number}: Operation must be text")
            canonical_operation = operation.strip().casefold()
            if canonical_operation not in SUPPORTED_OPERATIONS:
                raise ValueError(
                    f"Rules row {row_number}: unsupported Operation {operation!r}"
                )
            if canonical_operation == "formula" and not isinstance(operand_value, str):
                raise ValueError(f"Rules row {row_number}: Formula Operand must be text")
            if isinstance(operand_value, bool) or not isinstance(
                operand_value, (str, int, float)
            ):
                raise ValueError(f"Rules row {row_number}: Operand must be text or a number")
            operand = str(operand_value).strip() if isinstance(operand_value, str) else str(operand_value)
            if not operand:
                raise ValueError(f"Rules row {row_number}: Operand must not be blank")
            parsed.append(
                TransformRule(
                    row_number,
                    structure_file.strip(),
                    field_path.strip(),
                    canonical_operation,
                    operand,
                    entry_name,
                    input_value,
                )
            )
        if not parsed:
            raise ValueError("Rules worksheet must contain at least one rule")
        return tuple(parsed)
    finally:
        workbook.close()


def parse_qa_workbook(data: bytes) -> tuple[QAExpectation, ...]:
    """Read Excel formulas and their saved cached scalar results.

    Require: data is a bounded .xlsx upload or local workbook byte stream.
    Guarantee: return unique, one-based target expectations without evaluating formulas.
    Maintain: pair formula and data-only workbook views by identical row and column.
    Assert: every expected cell is formula-typed and has a usable cached value.
    """
    if not isinstance(data, bytes):
        raise TypeError("QA workbook must be bytes")
    if not data or len(data) > MAX_WORKBOOK_BYTES:
        raise ValueError("QA workbook must be nonempty and no larger than 10 MiB")
    formula_book = None
    try:
        formula_book = load_workbook(BytesIO(data), read_only=True, data_only=False)
        value_book = load_workbook(BytesIO(data), read_only=True, data_only=True)
    except (BadZipFile, InvalidFileException, OSError, ValueError, KeyError, EOFError) as error:
        if formula_book is not None:
            formula_book.close()
        raise ValueError(f"cannot read QA XLSX workbook: {error}") from error
    try:
        if formula_book.sheetnames != [QA_SHEET] or value_book.sheetnames != [QA_SHEET]:
            raise ValueError(f"QA workbook must contain exactly one worksheet named {QA_SHEET}")
        formula_sheet = formula_book[QA_SHEET]
        value_sheet = value_book[QA_SHEET]
        if formula_sheet.max_column != len(QA_HEADERS):
            raise ValueError(f"{QA_SHEET} worksheet must have exactly four columns")
        if formula_sheet.max_row > MAX_QA_ROWS + 1:
            raise ValueError(f"{QA_SHEET} worksheet may contain at most {MAX_QA_ROWS} rows")
        header = tuple(
            cell.value for cell in next(formula_sheet.iter_rows(min_row=1, max_row=1))
        )
        if header != QA_HEADERS:
            raise ValueError(f"{QA_SHEET} row 1 headers must be: " + ", ".join(QA_HEADERS))

        expectations: list[QAExpectation] = []
        seen: set[tuple[str, int, str]] = set()
        formula_rows = formula_sheet.iter_rows(
            min_row=2, max_col=len(QA_HEADERS)
        )
        value_rows = value_sheet.iter_rows(
            min_row=2, max_col=len(QA_HEADERS), values_only=True
        )
        for row_number, (formula_cells, values) in enumerate(
            zip(formula_rows, value_rows), start=2
        ):
            formula_values = tuple(cell.value for cell in formula_cells)
            if all(value is None or value == "" for value in formula_values):
                continue
            if any(
                value is None or (isinstance(value, str) and not value.strip())
                for value in formula_values[:3]
            ):
                raise ValueError(f"{QA_SHEET} row {row_number}: first three cells are required")
            structure_file, entry_ordinal_value, field_path, formula = formula_values
            expected = values[3]
            if not isinstance(structure_file, str) or Path(structure_file).name != structure_file:
                raise ValueError(f"{QA_SHEET} row {row_number}: StructureFile must be a .ces basename")
            if Path(structure_file).suffix.casefold() != ".ces":
                raise ValueError(f"{QA_SHEET} row {row_number}: StructureFile must end in .ces")
            if isinstance(entry_ordinal_value, bool) or not isinstance(
                entry_ordinal_value, (int, float)
            ) or not float(entry_ordinal_value).is_integer() or entry_ordinal_value < 1:
                raise ValueError(f"{QA_SHEET} row {row_number}: EntryOrdinal must be a positive integer")
            if not isinstance(field_path, str):
                raise ValueError(f"{QA_SHEET} row {row_number}: FieldPath must be text")
            if formula_cells[3].data_type != "f":
                raise ValueError(f"{QA_SHEET} row {row_number}: Expected must be an Excel formula")
            if expected is None or isinstance(expected, bool) or not isinstance(
                expected, (str, int, float)
            ):
                raise ValueError(
                    f"{QA_SHEET} row {row_number}: Expected formula has no cached scalar result"
                )
            if isinstance(expected, float) and not math.isfinite(expected):
                raise ValueError(f"{QA_SHEET} row {row_number}: Expected cache must be finite")
            if isinstance(expected, str) and expected.startswith("#"):
                raise ValueError(f"{QA_SHEET} row {row_number}: Expected formula returned an Excel error")
            ordinal = int(entry_ordinal_value)
            key = (structure_file.casefold(), ordinal, field_path.casefold())
            if key in seen:
                raise ValueError(f"{QA_SHEET} row {row_number}: duplicate expectation key")
            seen.add(key)
            expectations.append(
                QAExpectation(
                    row_number,
                    structure_file.strip(),
                    ordinal,
                    field_path.strip(),
                    str(formula).strip(),
                    expected,
                )
            )
        if not expectations:
            raise ValueError(f"{QA_SHEET} worksheet must contain at least one expectation")
        return tuple(expectations)
    finally:
        formula_book.close()
        value_book.close()


def _load_document(
    gamefile_path: str,
    template_path: str,
    structure_root: str,
    language: str | None,
) -> LoadedProject:
    """Load a fresh Gamefile-backed project for one request.

    Require: caller-supplied paths identify the Gamefile, descriptor template,
    and Structure root.
    Guarantee: return a fresh project model without importing data Files.
    Maintain: use the app's root/language inference and parser contract.
    Assert: returned roots are absolute paths.
    """
    if not gamefile_path or not template_path or not structure_root:
        raise ValueError("gamefile_path, template_path, and structure_root are required")
    return load_gamefile(gamefile_path, template_path, structure_root, language or None)


def _rule_file(document: LoadedProject, rule: TransformRule) -> DataFile:
    """Resolve one unique declared project File for a rule.

    Require: rule names a validated .ces basename.
    Guarantee: import or reuse the matching declared File.
    Maintain: follow the existing project resolver and keep Files in memory.
    Assert: the resolved File belongs to exactly one declaration.
    """
    file_model = resolve_project_structure_file(
        document, rule.structure_file, case_sensitive=False
    )
    if file_model is None:
        raise ValueError(
            f"Rules row {rule.row_number}: project has no structure {rule.structure_file!r}"
        )
    if file_model.structure.format not in {1, 3}:
        raise ValueError(
            f"Rules row {rule.row_number}: mass transformations require format 1 or 3"
        )
    if not file_model.editable:
        raise PermissionError(f"Rules row {rule.row_number}: target File is not editable")
    declared = file_model.fields.item_no_error(rule.field_path)
    observed = any(
        path.casefold() == rule.field_path.casefold()
        and not instance.field.inferred
        for entry in file_model.entries
        for path, instance, _depth in entry.field_instances_with_paths()
    )
    if declared is None and not observed:
        raise ValueError(
            f"Rules row {rule.row_number}: field path {rule.field_path!r} is not declared or present"
        )
    if declared is not None and declared.inferred:
        raise ValueError(f"Rules row {rule.row_number}: inferred fields cannot be transformed")
    return file_model


def _samples_before(
    file_model: DataFile, field_path: str
) -> tuple[tuple[int, str, str], ...]:
    """Capture scalar target values for a bounded before/after response.

    Require: field path was resolved for the current File.
    Guarantee: return (one-based ordinal, Entry name, scalar value) rows.
    Maintain: do not mutate Entries or infer values for missing fields.
    Assert: each sampled value is source text.
    """
    result: list[tuple[int, str, str]] = []
    for ordinal, entry in enumerate(file_model.entries, start=1):
        instance = file_model._mass_modify_instance(entry, field_path)
        if instance is not None and isinstance(instance.value, str):
            if not instance.field.inferred and not (
                instance.field.arguments
                and instance.field.arguments[0].argument_type.startswith("*")
            ):
                result.append((ordinal, entry.name, instance.value))
    return tuple(result)


def _qa_values_match(actual: str, expected: str | int | float) -> bool:
    """Compare a CTPEd scalar with an Excel cached scalar.

    Require: actual is the serialized scalar held by a FieldInstance.
    Guarantee: compare numeric cells by decimal value and text cells exactly.
    Maintain: do not coerce booleans or evaluate either formula language.
    Assert: malformed numeric strings simply produce a mismatch.
    """
    if isinstance(expected, str):
        return actual == expected
    if isinstance(expected, bool):
        return False
    try:
        actual_number = Decimal(actual)
        expected_number = Decimal(str(expected))
    except InvalidOperation:
        return False
    return actual_number.is_finite() and expected_number.is_finite() and actual_number == expected_number


def _compare_qa(
    document: LoadedProject,
    rules: tuple[TransformRule, ...],
    expectations: tuple[QAExpectation, ...],
) -> tuple[QAResult, ...]:
    """Compare complete expectation coverage against final in-memory values.

    Require: all rules have completed on this fresh project and expectations are parsed.
    Guarantee: return one comparison per expected value or raise on coverage errors.
    Maintain: resolve target models through the same declared-File path as rule execution.
    Assert: every targeted Entry/field pair has exactly one expectation.
    """
    target_files: dict[tuple[str, str], tuple[DataFile, str]] = {}
    for rule in rules:
        file_model = _rule_file(document, rule)
        target_files[(rule.structure_file.casefold(), rule.field_path.casefold())] = (
            file_model,
            rule.field_path,
        )

    expected_by_key = {
        (row.structure_file.casefold(), row.entry_ordinal, row.field_path.casefold()): row
        for row in expectations
    }
    target_keys: set[tuple[str, int, str]] = set()
    for rule in rules:
        file_model = target_files[(rule.structure_file.casefold(), rule.field_path.casefold())][0]
        if rule.entry_name is None:
            ordinals = range(1, file_model.entries.count + 1)
        else:
            matches = tuple(
                ordinal
                for ordinal, entry in enumerate(file_model.entries, start=1)
                if entry.name.casefold() == rule.entry_name.casefold()
            )
            if len(matches) != 1:
                condition = "missing" if not matches else "ambiguous"
                raise ValueError(
                    f"Rules row {rule.row_number}: EntryName {rule.entry_name!r} is {condition}"
                )
            ordinals = matches
        target_keys.update(
            (rule.structure_file.casefold(), ordinal, rule.field_path.casefold())
            for ordinal in ordinals
        )
    missing = target_keys - set(expected_by_key)
    extra = set(expected_by_key) - target_keys
    if missing:
        structure_file, ordinal, field_path = sorted(missing)[0]
        raise ValueError(
            f"QA workbook is missing an expectation for {structure_file} "
            f"Entry {ordinal} field {field_path}"
        )
    if extra:
        expectation = next(
            row for key, row in expected_by_key.items() if key in extra
        )
        raise ValueError(
            f"{QA_SHEET} row {expectation.row_number}: expectation does not match a rule target"
        )

    results: list[QAResult] = []
    for expectation in expectations:
        target_key = (
            expectation.structure_file.casefold(),
            expectation.field_path.casefold(),
        )
        file_model, rule_field_path = target_files[target_key]
        entry = file_model.entries.item(expectation.entry_ordinal)
        instance = file_model._mass_modify_instance(entry, rule_field_path)
        if instance is None or not isinstance(instance.value, str) or instance.field.inferred:
            raise ValueError(
                f"{QA_SHEET} row {expectation.row_number}: target value is missing or not a declared scalar"
            )
        results.append(
            QAResult(
                expectation.row_number,
                expectation.structure_file,
                expectation.entry_ordinal,
                entry.name,
                expectation.field_path,
                expectation.formula,
                expectation.expected,
                instance.value,
                _qa_values_match(instance.value, expectation.expected),
            )
        )
    return tuple(results)


def _execute_rules(
    document: LoadedProject,
    rules: tuple[TransformRule, ...],
    expectations: tuple[QAExpectation, ...] | None = None,
) -> TransformRun:
    """Execute ordered rules on the request's disposable project model.

    Require: every rule passed workbook validation and document is freshly loaded.
    Guarantee: return changed-entry samples and changed bytes without disk writes.
    Maintain: rules are sequential; each formula is internally source-snapshotted.
    Assert: each changed File serializes before it can be published.
    """
    results: list[RuleResult] = []
    for rule in rules:
        file_model = _rule_file(document, rule)
        before = _samples_before(file_model, rule.field_path)
        ordinals: tuple[int, ...] | None = None
        if rule.entry_name is not None:
            matches = tuple(
                ordinal
                for ordinal, entry in enumerate(file_model.entries, start=1)
                if entry.name.casefold() == rule.entry_name.casefold()
            )
            if len(matches) != 1:
                condition = "missing" if not matches else "ambiguous"
                raise ValueError(
                    f"Rules row {rule.row_number}: EntryName {rule.entry_name!r} is {condition}"
                )
            ordinals = matches
            assert rule.input_value is not None
            file_model.mass_modify(
                rule.field_path, "set", rule.input_value, entry_ordinals=ordinals
            )
        progress_total = len(ordinals) if ordinals is not None else file_model.entries.count
        reference = lambda structure_file, entry_name, field_path: (
            resolve_project_formula_reference(
                document, structure_file, entry_name, field_path
            )
        )
        with tqdm(
            total=progress_total,
            desc=f"{rule.structure_file}:{rule.field_path}",
            unit="entry",
            leave=False,
        ) as progress:
            def update_progress(completed: int, total: int) -> None:
                """Update the terminal bar from one completed model traversal.

                Require: ``completed`` is within the supplied batch total.
                Guarantee: advance the bar to the completed Entry count.
                Maintain: progress affects only terminal output.
                Assert: model and tqdm totals agree.
                """
                if total != progress.total:
                    raise AssertionError("progress total differs from the File Entry count")
                progress.update(completed - progress.n)

            changed_count = file_model.mass_modify(
                rule.field_path,
                rule.operation,
                rule.operand,
                entry_ordinals=ordinals,
                reference_resolver=reference if rule.operation == "formula" else None,
                progress_callback=update_progress,
            )
        after = _samples_before(file_model, rule.field_path)
        after_by_ordinal = {ordinal: (name, value) for ordinal, name, value in after}
        samples = tuple(
            {
                "ordinal": ordinal,
                "entry": after_by_ordinal[ordinal][0],
                "before": old_value,
                "after": after_by_ordinal[ordinal][1],
            }
            for ordinal, _name, old_value in before
            if ordinal in after_by_ordinal and old_value != after_by_ordinal[ordinal][1]
            and (ordinals is None or ordinal in ordinals)
        )[:10]
        if ordinals is not None:
            changed_count = len(samples)
        results.append(
            RuleResult(
                rule.row_number,
                rule.structure_file,
                rule.field_path,
                rule.operation,
                changed_count,
                samples,
            )
        )

    qa_results = _compare_qa(document, rules, expectations) if expectations is not None else ()
    changed_files: list[tuple[Path, bytes]] = []
    data_root = document.data_root.resolve()
    for file_model in document.project.files:
        source = Path(file_model.source).resolve()
        try:
            relative = source.relative_to(data_root)
        except ValueError as error:
            if file_model.to_bytes() != file_model.original_bytes:
                raise ValueError(
                    f"changed File {source} is outside the project's data root"
                ) from error
            continue
        serialized = file_model.to_bytes()
        if serialized != file_model.original_bytes:
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError(f"changed File path escapes the project data root: {source}")
            changed_files.append((relative, serialized))
    qa_passed = all(result.matched for result in qa_results) if expectations is not None else None
    return TransformRun(
        tuple(results), tuple(changed_files), data_root, qa_results, qa_passed
    )


def _run_upload(
    workbook_data: bytes,
    gamefile_path: str,
    template_path: str,
    structure_root: str,
    language: str | None,
    qa_workbook_data: bytes | None = None,
) -> TransformRun:
    """Parse and execute one preview/apply request without file writes.

    Require: workbook bytes and explicit project paths are supplied.
    Guarantee: return a completed in-memory transformation run.
    Maintain: each request reloads the source project from disk.
    Assert: source Files remain byte-identical after simulation.
    """
    rules = parse_rules_workbook(workbook_data)
    expectations = (
        parse_qa_workbook(qa_workbook_data) if qa_workbook_data is not None else None
    )
    document = _load_document(gamefile_path, template_path, structure_root, language)
    return _execute_rules(document, rules, expectations)


def _response_payload(run: TransformRun) -> dict[str, Any]:
    """Convert an in-memory result to the stable JSON contract.

    Require: run contains validated relative Paths and JSON-safe samples.
    Guarantee: return ordered rules and POSIX relative file names.
    Maintain: do not disclose local source paths.
    Assert: changed paths are nonabsolute.
    """
    return {
        "rules": [asdict(result) for result in run.results],
        "changed_files": [path.as_posix() for path, _data in run.changed_files],
        "qa_passed": run.qa_passed,
        "qa_checked": len(run.qa_results),
        "qa_mismatches": [
            asdict(result) for result in run.qa_results if not result.matched
        ],
    }


def _publish_overlay(
    run: TransformRun, output_directory: str
) -> Path:
    """Publish a complete changed-file overlay to a new destination.

    Require: output parent exists; output does not exist; changed paths are safe.
    Guarantee: destination contains all changed files or no destination at all.
    Maintain: source data root is never a destination or ancestor of output.
    Assert: each file is staged beneath a temporary sibling before rename.
    """
    if run.qa_passed is False:
        raise ValueError(
            f"QA failed: {sum(not result.matched for result in run.qa_results)} value mismatch(es)"
        )
    destination = Path(output_directory).resolve()
    source_root = run.data_root.resolve()
    if destination.exists():
        raise ValueError("output_directory must not already exist")
    if destination == source_root or destination.is_relative_to(source_root):
        raise ValueError("output_directory must be outside the source data root")
    if not destination.parent.is_dir():
        raise ValueError("output_directory parent must already exist")

    temporary = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}.staging-", dir=destination.parent)
    )
    try:
        for relative, data in run.changed_files:
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError(f"output path escapes overlay: {relative}")
            target = temporary.joinpath(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        os.rename(temporary, destination)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    return destination


app = FastAPI(title="CTPEd transformation API", version="1.0.0")


@app.get("/health")
def health() -> dict[str, str]:
    """Report local readiness without touching project files.

    Require: FastAPI has dispatched GET /health.
    Guarantee: return the stable ``status=ok`` response.
    Maintain: do not inspect local paths or project state.
    Assert: response values are JSON strings.
    """
    return {"status": "ok"}


@app.get("/v1/transforms/template")
def workbook_template() -> Response:
    """Return the blank workbook with the supported rule headers.

    Require: openpyxl is installed through the optional API dependencies.
    Guarantee: return XLSX bytes with a download filename and content type.
    Maintain: generate the workbook in memory only.
    Assert: workbook rows are not run as transformations.
    """
    return Response(
        create_rules_workbook(),
        media_type=WORKBOOK_MEDIA_TYPE,
        headers={"Content-Disposition": 'attachment; filename="ctpedit-transform-rules.xlsx"'},
    )


@app.get("/v1/transforms/qa-template")
def qa_workbook_template() -> Response:
    """Return the blank workbook for cached Excel expectations.

    Require: openpyxl is installed through the optional API dependencies.
    Guarantee: return one CTPEdQA sheet with the exact expectation headers.
    Maintain: generate workbook bytes in memory only.
    Assert: the Expected column is documented as an Excel formula column.
    """
    return Response(
        create_qa_workbook(),
        media_type=WORKBOOK_MEDIA_TYPE,
        headers={"Content-Disposition": 'attachment; filename="ctpedit-qa.xlsx"'},
    )


def _read_upload(workbook: UploadFile) -> bytes:
    """Read one bounded XLSX upload.

    Require: ``workbook`` is the UploadFile received by a route.
    Guarantee: return at most 10 MiB plus one detection byte.
    Maintain: do not persist uploads beyond FastAPI's request spool.
    Assert: the filename has the supported .xlsx suffix.
    """
    if not workbook.filename or Path(workbook.filename).suffix.casefold() != ".xlsx":
        raise ValueError("workbook upload must use the .xlsx extension")
    data = workbook.file.read(MAX_WORKBOOK_BYTES + 1)
    if len(data) > MAX_WORKBOOK_BYTES:
        raise ValueError("workbook upload exceeds the 10 MiB limit")
    return data


def _http_error(error: Exception) -> HTTPException:
    """Map caller-controlled input and model failures to HTTP 422.

    Require: ``error`` describes invalid request data or an unusable project.
    Guarantee: preserve its actionable message in response detail.
    Maintain: do not expose a traceback or server environment.
    Assert: the returned exception uses the client-error status.
    """
    return HTTPException(status_code=422, detail=str(error))


@app.post("/v1/transforms/preview")
def preview_transform(
    workbook: UploadFile = UploadField(...),
    gamefile_path: str = Form(...),
    template_path: str = Form(...),
    structure_root: str = Form(...),
    language: str | None = Form(default=None),
    qa_workbook: UploadFile | None = UploadField(default=None),
) -> dict[str, Any]:
    """Preview rules and optionally compare their output with Excel expectations.

    Require: workbook and project paths are supplied as multipart data.
    Guarantee: return ordered counts, samples, and optional QA results or HTTP 422.
    Maintain: only freshly loaded in-memory models are changed.
    Assert: source data bytes remain untouched.
    """
    try:
        run = _run_upload(
            _read_upload(workbook),
            gamefile_path,
            template_path,
            structure_root,
            language,
            _read_upload(qa_workbook) if qa_workbook is not None else None,
        )
    except (OSError, ValueError, TypeError, IndexError, ArithmeticError, NotImplementedError) as error:
        raise _http_error(error) from error
    finally:
        workbook.file.close()
        if qa_workbook is not None:
            qa_workbook.file.close()
    return _response_payload(run)


@app.post("/v1/transforms/apply")
def apply_transform(
    workbook: UploadFile = UploadField(...),
    gamefile_path: str = Form(...),
    template_path: str = Form(...),
    structure_root: str = Form(...),
    output_directory: str = Form(...),
    language: str | None = Form(default=None),
    qa_workbook: UploadFile | None = UploadField(default=None),
) -> dict[str, Any]:
    """Apply rules, enforce optional QA, and publish a new overlay.

    Require: multipart fields include a new output directory outside data_root.
    Guarantee: return rule results and overlay path or HTTP 422.
    Maintain: never write to source Gamefile, descriptor, or data paths.
    Assert: QA mismatch or another error leaves no published overlay.
    """
    try:
        workbook_data = _read_upload(workbook)
        run = _run_upload(
            workbook_data,
            gamefile_path,
            template_path,
            structure_root,
            language,
            _read_upload(qa_workbook) if qa_workbook is not None else None,
        )
        if run.qa_passed is False:
            raise HTTPException(
                status_code=422,
                detail={
                    "message": "QA mismatch; no output was published",
                    "qa_mismatches": [
                        asdict(result) for result in run.qa_results if not result.matched
                    ],
                },
            )
        destination = _publish_overlay(run, output_directory)
    except HTTPException:
        raise
    except (OSError, ValueError, TypeError, IndexError, ArithmeticError, NotImplementedError) as error:
        raise _http_error(error) from error
    finally:
        workbook.file.close()
        if qa_workbook is not None:
            qa_workbook.file.close()
    result = _response_payload(run)
    result["output_directory"] = str(destination)
    return result


def _cli_parser() -> argparse.ArgumentParser:
    """Build the explicit apply command line contract.

    Require: argparse is available in the Python standard library.
    Guarantee: require all inputs needed for rules, QA, and overlay publication.
    Maintain: the CLI has no hidden project or workbook defaults.
    Assert: output directory is always caller-selected.
    """
    parser = argparse.ArgumentParser(
        prog="transform_api.py apply",
        description="Apply CTPEd workbook rules, compare Excel QA values, and stage an overlay.",
    )
    parser.add_argument("--rules-workbook", required=True, type=Path)
    parser.add_argument("--qa-workbook", required=True, type=Path)
    parser.add_argument("--gamefile", required=True)
    parser.add_argument("--template", required=True)
    parser.add_argument("--structure-root", required=True)
    parser.add_argument("--output-directory", required=True)
    parser.add_argument("--language", default=None)
    return parser


def _read_local_workbook(path: Path, label: str) -> bytes:
    """Read a bounded local XLSX for the CLI entry point.

    Require: path is a caller-supplied readable .xlsx file.
    Guarantee: return at most MAX_WORKBOOK_BYTES of workbook bytes.
    Maintain: never change the caller's workbook.
    Assert: file type and size are checked before parsing.
    """
    if path.suffix.casefold() != ".xlsx":
        raise ValueError(f"{label} must use the .xlsx extension")
    if path.stat().st_size > MAX_WORKBOOK_BYTES:
        raise ValueError(f"{label} must be no larger than 10 MiB")
    data = path.read_bytes()
    if not data or len(data) > MAX_WORKBOOK_BYTES:
        raise ValueError(f"{label} must be nonempty and no larger than 10 MiB")
    return data


def _run_cli(argv: list[str] | None = None) -> int:
    """Apply one QA-gated transformation run from local workbook paths.

    Require: caller supplies all paths accepted by _cli_parser.
    Guarantee: print one JSON result and return 0 only after successful publication.
    Maintain: use the same parser, transform, comparison, and publisher as API calls.
    Assert: QA mismatch returns nonzero before creating an output directory.
    """
    arguments = _cli_parser().parse_args(argv)
    try:
        run = _run_upload(
            _read_local_workbook(arguments.rules_workbook, "Rules workbook"),
            arguments.gamefile,
            arguments.template,
            arguments.structure_root,
            arguments.language,
            _read_local_workbook(arguments.qa_workbook, "QA workbook"),
        )
        payload = _response_payload(run)
        if run.qa_passed is not True:
            print(json.dumps(payload, indent=2), file=sys.stderr)
            print("QA failed; no output was published", file=sys.stderr)
            return 2
        destination = _publish_overlay(run, str(arguments.output_directory))
        payload["output_directory"] = str(destination)
        print(json.dumps(payload, indent=2))
        return 0
    except (OSError, ValueError, TypeError, IndexError, ArithmeticError, NotImplementedError) as error:
        print(json.dumps({"error": str(error)}, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "apply":
        raise SystemExit(_run_cli(sys.argv[2:]))
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8765)
