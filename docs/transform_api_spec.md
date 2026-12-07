# CTPEd transformation and QA spec

## Usage

Use workbooks to preview transformations or publish an overlay of changed game files. For the desktop workflow and a complete CLI example, see the [README](../README.md#automate-with-excel-and-cli).

### Start the HTTP service

From the repository folder, create an environment and install its automation dependencies:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-api.txt
```

Start the service in that environment:

```powershell
.venv\Scripts\python.exe src/transform_api.py
```

It listens on `http://127.0.0.1:8765`. The desktop editor runs independently.

### Workbooks

Download blank workbooks while the service is running:

| Workbook | Download | Worksheet and columns, in order |
| --- | --- | --- |
| Rules | `GET /v1/transforms/template` | `Rules`: `StructureFile`, `FieldPath`, `Operation`, `Operand` |
| QA expectations | `GET /v1/transforms/qa-template` | `CTPEdQA`: `StructureFile`, `EntryOrdinal`, `FieldPath`, `Expected` |

In the Rules sheet, `StructureFile` identifies a declared `.ces` file and `FieldPath` names an exact field path. `Operation` is `set`, `concatenate`, `add`, `multiply`, or `formula`; `Operand` contains a literal value or CTPEd formula expression stored as text. These rules apply to all Entries in the target file, in worksheet order. CTPEd does not evaluate Excel formula cells as rules.

A targeted Rules sheet instead uses `StructureFile`, `EntryName`, `FieldPath`, `InputValue`, `Operation`, `Operand`. Each row resolves one unique Entry by name, supplies its mapped input, and applies its operation to that Entry.

The QA sheet identifies each target by structure file, one-based Entry ordinal, and field path. Each `Expected` cell must be an Excel formula with a saved cached result. Recalculate and save the workbook in Excel before submitting it; CTPEd reads those cached values and compares them with its final transformed values. Preview reports mismatches, and apply with QA refuses to publish when a value differs.

### HTTP requests

| Method and endpoint | Result |
| --- | --- |
| `GET /health` | Service readiness without loading project files. |
| `GET /v1/transforms/template` | Blank Rules workbook. |
| `GET /v1/transforms/qa-template` | Blank QA workbook. |
| `POST /v1/transforms/preview` | Per-rule counts, samples, changed paths, and QA results; writes no files. |
| `POST /v1/transforms/apply` | Writes changed files into a new relative-path overlay after validation and any supplied QA pass. |

For preview or apply, send these multipart form fields:

| Field | Required | Value |
| --- | --- | --- |
| `workbook` | Yes | Uploaded Rules `.xlsx` file. |
| `qa_workbook` | No | Uploaded QA `.xlsx` file. |
| `gamefile_path` | Yes | Local path to the project's gamefile. |
| `template_path` | Yes | Local path to the matching `.ced` template. |
| `structure_root` | Yes | Local path to the `Structure` descriptor folder. |
| `language` | No | Language override; inferred when omitted. |
| `output_directory` | Apply only | A new output folder outside the source data root, with an existing parent folder. |

Apply preserves the source files and writes only changed files to the overlay. Validation, QA, or serialization failures produce an actionable error and no partial output. Each rule shows an Entry-count `tqdm` progress bar in the service terminal; progress is not streamed to the browser.

The CLI requires both Rules and QA workbooks. It uses the same transformation and comparison logic, exits nonzero on a QA mismatch, and creates no output folder on that failure.

## Contract

The optional loopback service and command line apply ordered CTPEd rules to a freshly loaded project using the existing File model. An optional QA workbook supplies Excel-calculated expectations; the command line requires QA, and apply publishes an overlay only after QA passes. The Tk editor retains its current behavior.

### Requirements

- When `GET /health` is called, the system shall return readiness without reading project files. (R1)
- When `GET /v1/transforms/template` is called, the system shall return an `.xlsx` workbook with the declared `Rules` headers. (R2)
- When `GET /v1/transforms/qa-template` is called, the system shall return a `CTPEdQA` sheet with the declared four headers. (R3)
- When preview or apply receives a request, the system shall accept multipart `workbook`, optional `qa_workbook`, `gamefile_path`, `template_path`, `structure_root`, and optional `language` fields; apply shall also require `output_directory`. (R4)
- When a Gamefile is loaded, the system shall use `app.load_gamefile` with the supplied template and Structure root and infer language when omitted. (R5)
- When a rules workbook is parsed, the system shall accept either the legacy `StructureFile`, `FieldPath`, `Operation`, `Operand` headers or targeted `StructureFile`, `EntryName`, `FieldPath`, `InputValue`, `Operation`, `Operand` headers, with 1-500 populated rows and at most 10 MiB; reject formula cells, blanks, extra columns, and unsupported operations with row-specific errors. (R6)
- When a legacy rule is executed, the system shall apply it to all Entries in worksheet order. (R7)
- When a target or formula reference is resolved, the system shall use the existing project resolver. (R8)
- When QA is supplied, the system shall require exactly one `CTPEdQA` sheet with ordered `StructureFile`, `EntryOrdinal`, `FieldPath`, `Expected` headers, unique keys, positive one-based ordinals, and at most 100,000 rows and 10 MiB. (R9)
- When QA runs, the system shall require each `Expected` cell to be a formula with a nonempty cached scalar, compare numeric values numerically and text exactly against final in-memory values, require complete target coverage, and return every mismatch. (R10)
- When preview runs, the system shall return rule summaries, QA results, and changed relative paths without writing files. (R11)
- When apply runs, the system shall stage changed files relative to the data root, with formula rules reading values at their start after prior rules. (R12)
- When QA is supplied to apply, the system shall create an overlay only after every expected value matches and serialization succeeds; reject existing destinations and paths equal to or inside the source data root. (R13)
- If validation, execution, QA comparison, serialization, or publication fails, then the system shall return an actionable HTTP 422 and leave no partial output. (R14)
- When the service is launched, the system shall bind only to `127.0.0.1` and leave `python src/app.py` unchanged. (R15)
- When an API rule runs, the system shall show an Entry-count terminal progress bar and close it on success or error. (R16)
- When CLI `apply` runs, the system shall require rules and QA workbooks, Gamefile, template, Structure root, and output directory and use the API execution logic. (R17)
- When Excel expectations are read, the system shall use cached formula results and reject missing caches. (R18)
- When a targeted Rules worksheet is parsed, the system shall accept exact `StructureFile`, `EntryName`, `FieldPath`, `InputValue`, `Operation`, `Operand` headers. (R19)
- When a targeted rule is executed, the system shall resolve one unique Entry by name, set its mapped input, then apply the operation only to that Entry. (R20)
- When QA runs for targeted rules, the system shall require exactly one expectation for each targeted Entry and field and reject extras. (R21)
- If a targeted Entry is missing or ambiguous, then the system shall stop before publishing an overlay. (R22)

### Closed decisions

- The API is a separate FastAPI service, not a network/LAN listener or a replacement for the Tk app.
- Each supplied workbook is uploaded with preview/apply; workbooks are not read from arbitrary server-side paths.
- Legacy rules apply to all Entries in each target File; targeted rules use one-based Entry names and a mapped input value.
- Apply creates a changed-file overlay, not a full copy of the game/mod tree and not in-place writes. The generator owns publication into its scenario directory.
- The endpoint set is health, rules-template download, QA-template download, transform preview, and transform apply.
- Formula operations use the existing restricted ECMAScript subset. They do not evaluate Excel formula cells.
- QA reads cached Excel formula results as its independent oracle; CTPEd neither calculates Excel formulas nor guarantees cache freshness.
- Progress is terminal-only and reports per-rule Entry traversal; browser-side streaming and aggregate multi-rule progress are out of scope.

### Preconditions and failure modes

The caller supplies an accessible Gamefile, matching `default.ced`, and Structure directory; the referenced project data files and descriptors must exist. A target descriptor must be unique and editable as a format-1/3 File. Formula references must resolve uniquely to declared scalar values. QA workbooks must contain cached formula results and complete, unique keys for targeted Entries and fields. Invalid workbook data, absent caches, path escapes, missing inputs, QA mismatches, serialization errors, or output publication failures return an error and leave source files untouched; apply must not leave a partial destination.

The CLI invocation is `python src/transform_api.py apply --rules-workbook RULES.xlsx --qa-workbook EXPECTED.xlsx --gamefile GAMEFILE.txt --template default.ced --structure-root Structure --output-directory OUTPUT`. The caller must choose a new output directory outside the source data root. `CTPEdQA` contains one row per targeted Entry and field; `Expected` cells are formulas that Excel must calculate and save before the command runs.

### Acceptance checks

- Workbook template downloads and parses with the exact headers.
- QA template downloads with its exact headers; parsing rejects absent caches, duplicate keys, and incomplete target coverage.
- Three varied transformation rows preview expected counts/samples without changing source bytes.
- Numeric and text QA values compare correctly; a deliberate mismatch prevents apply publication.
- Apply writes only changed files at their relative overlay locations and preserves every source byte.
- Invalid later rules and serialization failures produce no output directory or partial files.
- Same-File and project-File formula references follow worksheet order and do not recursively reevaluate prior formulas.
- CLI apply uses the same transform and QA results as API apply and returns nonzero without a destination on mismatch.
- API binds only to loopback and the existing Tk/manual save-copy tests remain unchanged.
- A varied model battery confirms progress callbacks advance to the Entry total for simple, formula, and targeted operations; API rule execution creates and closes a `tqdm` bar.

### Spec validation

The behavior layer is governed by R1-R22; the structural layer is one service module with explicit rule/result types, CLI dispatch, and endpoint functions; the sequence and publication transaction are specified in R9-R13 and R17-R22; the rendered module front matter and this document are the governing artifacts. Each R requirement has an API, CLI, or model-level acceptance check above.
