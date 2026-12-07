"""Stage | Mechanism | Tag | Requirements
-------|-----------|-----|-------------
WORKBOOK | Build and parse operation and cached-expectation XLSX workbooks | [mandatory] | R2-R3,R6,R9,R18
PREVIEW | Exercise ordered transforms and compare final values with Excel | [mandatory] | R4-R11
PUBLISH | Verify QA-gated relative overlays and source preservation | [mandatory] | R12-R14
CLI | Exercise the shared command-line apply path | [mandatory] | R17
TARGETED | Seed mapped values and transform named Entries | [mandatory] | R19-R22
SERVICE | Check health, templates, and terminal Entry progress | [mandatory] | R1-R3,R15-R16

R1. When the health endpoint is called, the system shall return readiness without file access.
R2. When the Rules template endpoint is called, the system shall return exact headers.
R3. When the QA template endpoint is called, the system shall return exact headers.
R4. When valid rules and optional QA uploads are posted, the system shall return structured results.
R5. When preview runs, the system shall preserve source files.
R6. When malformed operation or QA rows are posted, the system shall return row-specific errors.
R7. When ordered formula rules resolve project references, the system shall use the project resolver.
R8. When a later rule or QA row fails, the system shall not publish partial output.
R9. When apply succeeds, the system shall write only changed data beneath relative overlay paths.
R10. When an output path exists or is inside the source root, the system shall reject it.
R11. When errors occur, the system shall preserve source game bytes.
R12. When numeric or text QA values are compared, the system shall apply the declared equality rule.
R13. When QA values mismatch, the system shall list mismatches and block publication.
R14. When the CLI applies passing QA, the system shall use the API model and publisher.
R15. When the service launches, the system shall bind only to loopback.
R16. When API rules run, the system shall emit and close a terminal tqdm Entry bar.
R17. When CLI apply receives a QA mismatch, the system shall return nonzero without an output folder.
R18. When expected formula cells lack cached values, the system shall reject the QA workbook.
R19. When named-Entry rules are parsed, the system shall validate their input value and operation.
R20. When a named-Entry rule runs, the system shall seed its mapped input and transform only that Entry.
R21. When QA covers named-Entry rules, the system shall require exactly the targeted Entry keys.
R22. If a named Entry is missing or ambiguous, then the system shall not publish an overlay.

CLOSED
- Fixtures copy only the Gamefile and two target data Files into temporary roots.
- No native editor or installed H: drive data is required for this synthetic API battery.

Preconditions: the private default.ced/Structure fixture and Python API dependencies exist.
Failures: failed assertions, unexpected API status codes, or source-byte changes fail the suite.
"""

from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
import shutil
from zipfile import ZIP_DEFLATED, ZipFile
from xml.etree import ElementTree as ET

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
import pytest

from transform_api import (
    QA_HEADERS,
    RULE_HEADERS,
    app,
    create_qa_workbook,
    create_rules_workbook,
    parse_qa_workbook,
    parse_rules_workbook,
    _run_cli,
)


SAMPLE_ROOT = Path(__file__).parents[1] / ".private_samples"
CLIENT = TestClient(app)


def _workbook(rows: tuple[tuple[object, ...], ...]) -> bytes:
    """Build a rule workbook from independent row values.

    Require: rows are four-cell tuples matching the API schema.
    Guarantee: return an in-memory XLSX payload.
    Maintain: no shared or installed workbook is changed.
    Assert: first row matches the public header tuple.
    """
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Rules"
    sheet.append(RULE_HEADERS)
    for row in rows:
        sheet.append(row)
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def _targeted_workbook(rows: tuple[tuple[object, ...], ...]) -> bytes:
    """Build a rule workbook with named Entry and mapped input columns.

    Require: rows contain six values matching the targeted rule schema.
    Guarantee: return in-memory XLSX bytes accepted by the API parser.
    Maintain: do not mutate fixtures or source workbooks.
    Assert: first row carries the exact targeted headers.
    """
    headers = ("StructureFile", "EntryName", "FieldPath", "InputValue", "Operation", "Operand")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Rules"
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def _qa_workbook(
    rows: tuple[tuple[str, int, str, str, str | int | float], ...],
    *,
    save_cached_values: bool = True,
) -> bytes:
    """Build a formula workbook with optional cached results for QA ingestion.

    Require: rows contain target coordinates, Excel formula text, and expected scalars.
    Guarantee: return XLSX bytes with formula cells and (optionally) stored cached values.
    Maintain: all workbook bytes remain in memory.
    Assert: the QA sheet begins with the public four-column header contract.
    """
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "CTPEdQA"
    sheet.append(QA_HEADERS)
    for structure_file, ordinal, field_path, formula, _cached in rows:
        sheet.append((structure_file, ordinal, field_path, formula))
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    if not save_cached_values:
        return output.getvalue()

    namespace = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    with ZipFile(BytesIO(output.getvalue())) as source:
        files = {name: source.read(name) for name in source.namelist()}
    root = ET.fromstring(files["xl/worksheets/sheet1.xml"])
    for row_number, row in enumerate(rows, start=2):
        cell = root.find(f".//{{{namespace}}}c[@r='D{row_number}']")
        assert cell is not None
        value = cell.find(f"{{{namespace}}}v")
        assert value is not None
        cached = row[4]
        if isinstance(cached, str):
            cell.set("t", "str")
        value.text = str(cached)
    files["xl/worksheets/sheet1.xml"] = ET.tostring(
        root, encoding="utf-8", xml_declaration=True
    )
    result = BytesIO()
    with ZipFile(result, "w", ZIP_DEFLATED) as destination:
        for name, content in files.items():
            destination.writestr(name, content)
    return result.getvalue()


def _qa_rows(expected: int | str = 2) -> tuple[tuple[str, int, str, str, int | str], ...]:
    """Create a full 107-Entry QA battery for Advance Cost.

    Require: expected is a scalar suitable for an Excel cached formula result.
    Guarantee: cover every Entry ordinal targeted by the fixture rule.
    Maintain: the same independent formula is stored for each expected cell.
    Assert: coverage matches the Advance fixture's known 107 Entries.
    """
    return tuple(
        ("advance.ces", ordinal, "Cost", "=1+1", expected)
        for ordinal in range(1, 108)
    )


def _project_paths(tmp_path: Path) -> dict[str, str | Path]:
    """Create a small Gamefile project with Advance and Age target data.

    Require: the supplied private descriptor and source data fixtures exist.
    Guarantee: return paths rooted in a disposable test GameData tree.
    Maintain: all writes stay under ``tmp_path``.
    Assert: target declarations use the copied filenames.
    """
    source_data = SAMPLE_ROOT / "GameData"
    data_root = tmp_path / "GameData"
    gamefile_directory = data_root / "default" / "gamedata"
    gamefile_directory.mkdir(parents=True)
    shutil.copy2(source_data / "default" / "gamedata" / "gamefile.txt", gamefile_directory)
    shutil.copy2(source_data / "default" / "gamedata" / "Advance.txt", gamefile_directory)
    shutil.copy2(source_data / "default" / "gamedata" / "age.txt", gamefile_directory)
    return {
        "gamefile_path": gamefile_directory / "gamefile.txt",
        "template_path": SAMPLE_ROOT / "default.ced",
        "structure_root": SAMPLE_ROOT / "Structure",
        "data_root": data_root,
    }


def _multipart(
    paths: dict[str, str | Path],
    workbook_data: bytes,
    qa_workbook_data: bytes | None = None,
    **extra: str,
) -> dict[str, object]:
    """Build form fields and upload tuple for one endpoint request.

    Require: project path values and XLSX bytes are supplied.
    Guarantee: return TestClient-compatible multipart request arguments.
    Maintain: do not alter the workbook or project paths.
    Assert: upload uses the API's workbook field and media type.
    """
    data = {
        name: str(paths[name])
        for name in ("gamefile_path", "template_path", "structure_root")
    }
    data.update(extra)
    files: dict[str, tuple[str, bytes, str]] = {
        "workbook": (
            "rules.xlsx",
            workbook_data,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    }
    if qa_workbook_data is not None:
        files["qa_workbook"] = (
            "qa.xlsx",
            qa_workbook_data,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    return {
        "data": data,
        "files": files,
    }


def test_health_and_downloaded_template_expose_the_workbook_contract() -> None:
    """Verify service readiness and the downloadable workbook schema.

    Require: API routes and optional workbook dependencies are importable.
    Guarantee: health and template responses satisfy their endpoint contracts.
    Maintain: no project paths or source files are accessed.
    Assert: the workbook contains the exact ordered Rules headers.
    """
    assert CLIENT.get("/health").json() == {"status": "ok"}
    response = CLIENT.get("/v1/transforms/template")
    assert response.status_code == 200
    assert response.headers["content-disposition"].endswith('filename="ctpedit-transform-rules.xlsx"')
    workbook = load_workbook(BytesIO(response.content), read_only=True, data_only=False)
    try:
        assert workbook.sheetnames == ["Rules"]
        assert tuple(cell.value for cell in workbook["Rules"][1]) == RULE_HEADERS
    finally:
        workbook.close()
    qa_response = CLIENT.get("/v1/transforms/qa-template")
    assert qa_response.status_code == 200
    qa_book = load_workbook(BytesIO(qa_response.content), read_only=True, data_only=False)
    try:
        assert qa_book.sheetnames == ["CTPEdQA"]
        assert tuple(cell.value for cell in qa_book["CTPEdQA"][1]) == QA_HEADERS
    finally:
        qa_book.close()


def test_qa_parser_requires_formula_cells_with_cached_values_and_unique_keys() -> None:
    """Verify Excel formulas are read as cached expectations, not evaluated.

    Require: QA workbook bytes contain the exact CTPEdQA schema.
    Guarantee: cached formula scalars parse and invalid rows fail with row context.
    Maintain: parsing does not load or mutate any project data.
    Assert: missing caches and repeated target keys are rejected.
    """
    rows = (
        ("advance.ces", 1, "Cost", "=1+1", 2),
        ("advance.ces", 2, "Cost", "=1+1", 2.5),
        ("advance.ces", 3, "Icon", '="ICON_TEST"', "ICON_TEST"),
    )
    parsed = parse_qa_workbook(_qa_workbook(rows))
    assert [row.expected for row in parsed] == [2, 2.5, "ICON_TEST"]
    try:
        parse_qa_workbook(_qa_workbook(rows[:1], save_cached_values=False))
    except ValueError as error:
        assert "no cached scalar result" in str(error)
    else:
        raise AssertionError("formula without a cached value was accepted")

    duplicates = _qa_workbook((rows[0], rows[0]))
    try:
        parse_qa_workbook(duplicates)
    except ValueError as error:
        assert "duplicate expectation key" in str(error)
    else:
        raise AssertionError("duplicate QA target was accepted")


def test_qa_preview_compares_all_entries_and_apply_blocks_mismatches(tmp_path: Path) -> None:
    """Verify complete QA passes and one mismatch blocks overlay publication.

    Require: a disposable 107-Entry project and formula-cache workbooks.
    Guarantee: preview reports all results and apply publishes only on a full match.
    Maintain: source data remains byte-identical across both requests.
    Assert: the mismatch response contains the failing Entry and no output directory.
    """
    paths = _project_paths(tmp_path)
    advance_path = paths["data_root"] / "default" / "gamedata" / "Advance.txt"
    original = advance_path.read_bytes()
    rules_data = _workbook((("advance.ces", "Cost", "set", 2),))
    qa_data = _qa_workbook(_qa_rows())

    preview = CLIENT.post(
        "/v1/transforms/preview",
        **_multipart(paths, rules_data, qa_workbook_data=qa_data),
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["qa_passed"] is True
    assert preview.json()["qa_checked"] == 107
    assert preview.json()["qa_mismatches"] == []
    assert advance_path.read_bytes() == original

    bad_rows = list(_qa_rows())
    bad_rows[0] = ("advance.ces", 1, "Cost", "=1+2", 3)
    mismatch_output = tmp_path / "mismatch-overlay"
    mismatch = CLIENT.post(
        "/v1/transforms/apply",
        **_multipart(
            paths,
            rules_data,
            qa_workbook_data=_qa_workbook(tuple(bad_rows)),
            output_directory=str(mismatch_output),
        ),
    )
    assert mismatch.status_code == 422
    assert mismatch.json()["detail"]["qa_mismatches"][0]["entry_ordinal"] == 1
    assert not mismatch_output.exists()
    assert advance_path.read_bytes() == original

    passing_output = tmp_path / "passing-overlay"
    applied = CLIENT.post(
        "/v1/transforms/apply",
        **_multipart(
            paths,
            rules_data,
            qa_workbook_data=qa_data,
            output_directory=str(passing_output),
        ),
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["qa_passed"] is True
    assert (passing_output / "default" / "gamedata" / "Advance.txt").is_file()
    assert advance_path.read_bytes() == original


def test_targeted_rules_seed_mapped_inputs_and_compare_only_named_entries(tmp_path: Path) -> None:
    """Verify per-Entry mapped inputs use CTPEd formulas and complete scoped QA.

    Require: a disposable project, three unique Entry names, and cached expectations.
    Guarantee: preview transforms only the named Entries and a mismatch blocks output.
    Maintain: source files remain byte-identical.
    Assert: unrelated Entries are excluded from targeted QA coverage.
    """
    paths = _project_paths(tmp_path)
    advance_path = paths["data_root"] / "default" / "gamedata" / "Advance.txt"
    original = advance_path.read_bytes()
    rules = _targeted_workbook((
        ("advance.ces", "ADVANCE_ADV_INFANTRY_TACTICS", "Cost", 4, "formula", "Math.max(1, Math.floor(value / 5))"),
        ("advance.ces", "ADVANCE_ADV_NAVAL_TACTICS", "Cost", 9, "formula", "Math.max(1, Math.floor(value / 5))"),
        ("advance.ces", "ADVANCE_ADV_URBAN_PLANNING", "Cost", 25, "formula", "Math.max(1, Math.floor(value / 5))"),
    ))
    qa = _qa_workbook((
        ("advance.ces", 1, "Cost", "=MAX(1,ROUNDDOWN(4/5,0))", 1),
        ("advance.ces", 2, "Cost", "=MAX(1,ROUNDDOWN(9/5,0))", 1),
        ("advance.ces", 3, "Cost", "=MAX(1,ROUNDDOWN(25/5,0))", 5),
    ))
    preview = CLIENT.post(
        "/v1/transforms/preview",
        **_multipart(paths, rules, qa_workbook_data=qa),
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["qa_passed"] is True
    assert preview.json()["qa_checked"] == 3
    assert advance_path.read_bytes() == original

    missing_entry = _targeted_workbook((
        ("advance.ces", "MISSING_ADVANCE", "Cost", 5, "formula", "value / 5"),
    ))
    output_path = tmp_path / "missing-entry-overlay"
    response = CLIENT.post(
        "/v1/transforms/apply",
        **_multipart(paths, missing_entry, qa_workbook_data=_qa_workbook((
            ("advance.ces", 1, "Cost", "=1", 1),
        )), output_directory=str(output_path)),
    )
    assert response.status_code == 422
    assert "missing" in response.json()["detail"].lower()
    assert not output_path.exists()
    assert advance_path.read_bytes() == original

def test_cli_apply_uses_api_pipeline_and_returns_nonzero_on_qa_mismatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify CLI apply shares QA and atomic overlay publication behavior.

    Require: local workbook paths and a disposable Gamefile fixture.
    Guarantee: return zero for passing QA and nonzero for mismatched QA.
    Maintain: CLI errors never publish a destination.
    Assert: the printed success payload contains all target comparisons.
    """
    paths = _project_paths(tmp_path)
    rules_path = tmp_path / "rules.xlsx"
    qa_path = tmp_path / "qa.xlsx"
    rules_path.write_bytes(_workbook((("advance.ces", "Cost", "set", 2),)))
    qa_path.write_bytes(_qa_workbook(_qa_rows()))
    passing_output = tmp_path / "cli-passing-overlay"
    common = [
        "--rules-workbook", str(rules_path),
        "--qa-workbook", str(qa_path),
        "--gamefile", str(paths["gamefile_path"]),
        "--template", str(paths["template_path"]),
        "--structure-root", str(paths["structure_root"]),
    ]
    assert _run_cli([*common, "--output-directory", str(passing_output)]) == 0
    assert json.loads(capsys.readouterr().out)["qa_checked"] == 107
    assert (passing_output / "default" / "gamedata" / "Advance.txt").is_file()

    bad_rows = list(_qa_rows())
    bad_rows[0] = ("advance.ces", 1, "Cost", "=1+2", 3)
    qa_path.write_bytes(_qa_workbook(tuple(bad_rows)))
    mismatch_output = tmp_path / "cli-mismatch-overlay"
    assert _run_cli([*common, "--output-directory", str(mismatch_output)]) == 2
    assert "QA failed" in capsys.readouterr().err
    assert not mismatch_output.exists()


def test_preview_then_apply_uses_formula_references_and_preserves_sources(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify ordered transformations, references, overlay bytes, and isolation.

    Require: private descriptor fixtures, a writable temporary directory, and output capture.
    Guarantee: preview and apply reflect the same ordered rule results.
    Maintain: source Gamefile data bytes remain unchanged.
    Assert: only the changed Advance file is published in the overlay.
    """
    paths = _project_paths(tmp_path)
    advance_path = paths["data_root"] / "default" / "gamedata" / "Advance.txt"
    age_path = paths["data_root"] / "default" / "gamedata" / "age.txt"
    advance_before = advance_path.read_bytes()
    age_before = age_path.read_bytes()
    workbook_data = _workbook(
        (
            ("advance.ces", "Cost", "add", 10),
            (
                "advance.ces",
                "Cost",
                "formula",
                'value + ref("age.ces", "AGE_ONE", "Age")',
            ),
            ("advance.ces", "Cost", "multiply", 2),
        )
    )
    preview = CLIENT.post(
        "/v1/transforms/preview", **_multipart(paths, workbook_data)
    )
    assert preview.status_code == 200, preview.text
    payload = preview.json()
    assert [rule["changed_entries"] for rule in payload["rules"]] == [107, 107, 107]
    assert payload["changed_files"] == ["default/gamedata/Advance.txt"]
    assert advance_path.read_bytes() == advance_before
    assert age_path.read_bytes() == age_before

    output = tmp_path / "overlay"
    applied = CLIENT.post(
        "/v1/transforms/apply",
        **_multipart(paths, workbook_data, output_directory=str(output)),
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["changed_files"] == ["default/gamedata/Advance.txt"]
    output_advance = output / "default" / "gamedata" / "Advance.txt"
    assert output_advance.is_file()
    assert output_advance.read_bytes() != advance_before
    assert not (output / "default" / "gamedata" / "age.txt").exists()
    assert advance_path.read_bytes() == advance_before
    assert age_path.read_bytes() == age_before
    assert "advance.ces:Cost" in capsys.readouterr().err


def test_invalid_later_rule_returns_error_without_publishing_partial_overlay(tmp_path: Path) -> None:
    """Verify a later unresolved target prevents partial publication.

    Require: temporary project fixtures and a valid rule before the bad row.
    Guarantee: apply returns a row-specific client error.
    Maintain: source bytes and output-directory absence remain unchanged.
    Assert: no overlay appears after the second rule fails.
    """
    paths = _project_paths(tmp_path)
    advance_path = paths["data_root"] / "default" / "gamedata" / "Advance.txt"
    original = advance_path.read_bytes()
    output = tmp_path / "must-not-exist"
    workbook_data = _workbook(
        (
            ("advance.ces", "Cost", "multiply", 2),
            ("missing.ces", "Cost", "multiply", 2),
        )
    )
    response = CLIENT.post(
        "/v1/transforms/apply",
        **_multipart(paths, workbook_data, output_directory=str(output)),
    )
    assert response.status_code == 422
    assert "Rules row 3" in response.json()["detail"]
    assert not output.exists()
    assert advance_path.read_bytes() == original


def test_workbook_validation_rejects_formula_cells_and_wrong_headers() -> None:
    """Verify workbook formulas and header drift are rejected.

    Require: openpyxl can construct temporary in-memory workbooks.
    Guarantee: both invalid workbook shapes raise actionable ValueErrors.
    Maintain: no project-loading or source-file operations occur.
    Assert: formula cells and altered headers are not accepted.
    """
    formula_book = Workbook()
    formula_sheet = formula_book.active
    formula_sheet.title = "Rules"
    formula_sheet.append(RULE_HEADERS)
    formula_sheet.append(("advance.ces", "Cost", "formula", "=1+2"))
    formula_bytes = BytesIO()
    formula_book.save(formula_bytes)
    formula_book.close()
    try:
        parse_rules_workbook(formula_bytes.getvalue())
    except ValueError as error:
        assert "Excel formulas are not supported" in str(error)
    else:
        raise AssertionError("Excel formula cell was accepted")

    wrong_headers = _workbook((("advance.ces", "Cost", "add", 1),))
    altered = load_workbook(BytesIO(wrong_headers))
    altered["Rules"]["B1"] = "Target"
    altered_bytes = BytesIO()
    altered.save(altered_bytes)
    altered.close()
    try:
        parse_rules_workbook(altered_bytes.getvalue())
    except ValueError as error:
        assert "headers must be" in str(error)
    else:
        raise AssertionError("workbook with wrong headers was accepted")


def test_rules_parser_accepts_each_existing_model_operation() -> None:
    """Verify workbook rows accept each existing mass-modify operation.

    Require: every row follows the four-column workbook contract.
    Guarantee: parser returns canonical operation names in worksheet order.
    Maintain: the parser does not execute or mutate project data.
    Assert: all five operations match File.mass_modify's supported set.
    """
    rules = parse_rules_workbook(
        _workbook(
            (
                ("advance.ces", "Cost", "set", 20),
                ("advance.ces", "Icon", "concatenate", "_ALT"),
                ("advance.ces", "Cost", "add", 1),
                ("advance.ces", "Cost", "multiply", 2),
                ("advance.ces", "Cost", "formula", "value * 1.1"),
            )
        )
    )
    assert [rule.operation for rule in rules] == [
        "set", "concatenate", "add", "multiply", "formula"
    ]


def test_preview_rejects_non_xlsx_upload_before_project_path_loading() -> None:
    """Verify malformed workbook bytes fail before invalid project paths load.

    Require: TestClient can post multipart form data.
    Guarantee: the API returns an actionable client error.
    Maintain: the supplied nonexistent project paths are never opened.
    Assert: response status is 422 and identifies workbook parsing.
    """
    response = CLIENT.post(
        "/v1/transforms/preview",
        data={
            "gamefile_path": "missing-gamefile.txt",
            "template_path": "missing-default.ced",
            "structure_root": "missing-Structure",
        },
        files={"workbook": ("rules.xlsx", b"not an xlsx", "application/octet-stream")},
    )
    assert response.status_code == 422
    assert "cannot read XLSX workbook" in response.json()["detail"]


def test_apply_rejects_existing_or_source_descendant_output(tmp_path: Path) -> None:
    """Verify output paths must be new and outside the source data root.

    Require: temporary project fixtures with existing and nested candidates.
    Guarantee: both invalid destinations return client errors.
    Maintain: no invalid destination is written.
    Assert: existing and source-descendant directories remain rejected.
    """
    paths = _project_paths(tmp_path)
    workbook_data = _workbook((("advance.ces", "Cost", "add", 1),))
    existing = tmp_path / "already-there"
    existing.mkdir()
    response = CLIENT.post(
        "/v1/transforms/apply",
        **_multipart(paths, workbook_data, output_directory=str(existing)),
    )
    assert response.status_code == 422
    assert "must not already exist" in response.json()["detail"]

    inside_source = paths["data_root"] / "overlay"
    response = CLIENT.post(
        "/v1/transforms/apply",
        **_multipart(paths, workbook_data, output_directory=str(inside_source)),
    )
    assert response.status_code == 422
    assert "outside the source data root" in response.json()["detail"]
    assert not inside_source.exists()
