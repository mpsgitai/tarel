"""Zero-dependency read-only connector for CSV/TSV files and Excel (.xlsx) workbooks.

Stage 1 (`observe_metadata`) inspects only `os.stat()` (mtime_ns, size) plus lightweight
`.xlsx` ZIP `xl/workbook.xml` sheet headers — zero data-cell parsing!
Stage 2 (`observe_window`) streams cells read-only inside `max_file_bytes`, computes aggregate
sketches, header fingerprint drift, and Excel formula error cell rate (`#REF!`, `#N/A`, `#DIV/0!`).
Stage 3 (`observe_check`) supports `measure_sum` for Workbook -> DWH Measure Conservation.
"""

from __future__ import annotations

import csv
import hashlib
import posixpath
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

from tarel.connectors.contracts import (
    CatalogField,
    CatalogObject,
    CatalogRequest,
    CatalogResult,
    ConnectorFailure,
    ConnectorManifest,
    ProbeRequest,
    ProbeResult,
    SampleRequest,
    SampleResult,
)
from tarel.connectors.observe_contracts import (
    MONTH_ENCODINGS,
    CheckBucketValue,
    ObjectMetadataSnapshot,
    ObserveCheckRequest,
    ObserveCheckResult,
    ObserveMetadataRequest,
    ObserveMetadataResult,
    ObserveWindowRequest,
    ObserveWindowResult,
    WindowObservationPoint,
)

_EXCEL_ERRORS = frozenset({"#REF!", "#N/A", "#DIV/0!", "#VALUE!", "#NAME?", "#NUM!", "#NULL!"})
_XLSX_NS = {"main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_CELL_COL_RE = re.compile(r"^([A-Z]+)")


class FilesConnector:
    def __init__(self, manifest: ConnectorManifest) -> None:
        self.manifest = manifest

    def probe(self, request: ProbeRequest) -> ProbeResult:
        directory = _resolve_dir(request.url)
        return ProbeResult(
            connector=self.manifest.name,
            source_type=self.manifest.source_type,
            server_name=None,
            database_name=request.database or directory.name,
            product_version="1.0",
            product_level="csv+tsv+xlsx",
            edition="Python stdlib files",
            capabilities=self.manifest.capabilities,
        )

    def discover_catalog(self, request: CatalogRequest) -> CatalogResult:
        directory = _resolve_dir(request.url)
        objects: list[CatalogObject] = []
        for path in sorted(directory.iterdir()):
            if not path.is_file():
                continue
            suffix = path.suffix.lower()
            if suffix in {".csv", ".tsv"}:
                headers, rows = _peek_delimited(path, delimiter="\t" if suffix == ".tsv" else ",")
                if headers:
                    objects.append(_catalog_object(path.name, headers, rows))
            elif suffix == ".xlsx":
                for sheet_name in _xlsx_sheet_names(path):
                    headers, rows = _peek_xlsx_sheet(path, sheet_name)
                    if headers:
                        objects.append(
                            _catalog_object(f"{path.name}#{sheet_name}", headers, rows)
                        )
        return CatalogResult(
            connector=self.manifest.name,
            source_type=self.manifest.source_type,
            catalog=request.database or directory.name,
            dialect=self.manifest.dialect,
            objects=tuple(objects),
            relationships=(),
        )

    def sample_rows(self, request: SampleRequest) -> SampleResult:
        raise ConnectorFailure(
            "unsupported_capability",
            "The files connector does not expose sample_rows.",
        )

    def observe_metadata(self, request: ObserveMetadataRequest) -> ObserveMetadataResult:
        """Stage 1 zero-cell-read metadata pulse (`os.stat` + `.xlsx` workbook XML peek)."""
        started = time.perf_counter()
        directory = _resolve_dir(request.url)
        snapshots: list[ObjectMetadataSnapshot] = []
        for ref in request.objects:
            file_path, sheet = _split_object_name(directory, ref.object_name)
            if not file_path.is_file():
                snapshots.append(
                    ObjectMetadataSnapshot(
                        namespace=ref.namespace,
                        object_name=ref.object_name,
                        kind="table",
                        row_count=None,
                        byte_size=None,
                        version_token=None,
                        last_modified_at=None,
                        origin="file_metadata",
                        is_estimate=True,
                        note="object_not_found",
                    )
                )
                continue
            st = file_path.stat()
            last_mod = datetime.fromtimestamp(st.st_mtime, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            token = f"{st.st_mtime_ns}:{st.st_size}"
            note: str | None = None
            sheet_fp: str | None = None
            if sheet is not None:
                sheets = _xlsx_sheet_names(file_path)
                sheet_fp = _sha(",".join(sheets))
                if sheet not in sheets:
                    note = "sheet_missing"
            snapshots.append(
                ObjectMetadataSnapshot(
                    namespace=ref.namespace,
                    object_name=ref.object_name,
                    kind="table",
                    row_count=None,
                    byte_size=st.st_size,
                    version_token=token,
                    last_modified_at=last_mod,
                    origin="file_metadata",
                    is_estimate=True,
                    note=note,
                    schema_fingerprint=sheet_fp,
                )
            )
        return ObserveMetadataResult(
            connector=self.manifest.name,
            catalog=request.database or directory.name,
            snapshots=tuple(snapshots),
            duration_ms=(time.perf_counter() - started) * 1000.0,
        )

    def observe_window(self, request: ObserveWindowRequest) -> ObserveWindowResult:
        """Stage 2 change-gated, size-capped streaming read with header & Excel error detection."""
        started = time.perf_counter()
        directory = _resolve_dir(request.url)
        file_path, sheet = _split_object_name(directory, request.object_name)
        if not file_path.is_file():
            raise ConnectorFailure("object_not_found", f"File not found: {request.object_name}")

        size_bytes = file_path.stat().st_size
        if request.max_file_bytes is not None and size_bytes > request.max_file_bytes:
            return ObserveWindowResult(
                connector=self.manifest.name,
                catalog=request.database or directory.name,
                namespace=request.namespace,
                object_name=request.object_name,
                points=(),
                origin="file_metadata",
                is_estimate=True,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                bytes_scanned=0,
                columns_sampled=0,
                columns_total=len(request.columns),
                note="file_too_large_for_stream",
            )

        if sheet is not None:
            headers, row_iter = _stream_xlsx_sheet(file_path, sheet)
        else:
            delim = "\t" if file_path.suffix.lower() == ".tsv" else ","
            headers, row_iter = _stream_delimited(file_path, delimiter=delim)

        header_fp = _sha("|".join(headers))
        expected_headers = list(request.expected_headers)
        header_drift = 1.0 if expected_headers and set(expected_headers) != set(headers) else 0.0

        col_specs = {c.name: c for c in request.columns[: max(1, request.max_columns)]}
        col_indices = {name: idx for idx, name in enumerate(headers) if name in col_specs}

        row_count = 0
        total_cells = 0
        error_cells = 0
        null_counts: dict[str, int] = dict.fromkeys(col_indices, 0)
        distinct_vals: dict[str, set[str]] = {name: set() for name in col_indices}
        num_vals: dict[str, list[float]] = {
            name: [] for name, spec in col_specs.items() if spec.is_measure and name in col_indices
        }

        for row in row_iter:
            row_count += 1
            for cell in row:
                total_cells += 1
                if cell in _EXCEL_ERRORS:
                    error_cells += 1
            for name, idx in col_indices.items():
                val = row[idx] if idx < len(row) else ""
                if val == "" or val is None:
                    null_counts[name] += 1
                else:
                    if len(distinct_vals[name]) < 50_000:
                        distinct_vals[name].add(val)
                    if name in num_vals and val not in _EXCEL_ERRORS:
                        parsed = _parse_number(val)
                        if parsed is not None:
                            num_vals[name].append(parsed)

        error_rate = round(error_cells / total_cells, 6) if total_cells > 0 else 0.0
        min_k = max(1, request.min_cohort_size)
        small_cohort = 0 < row_count < min_k

        points: list[WindowObservationPoint] = [
            WindowObservationPoint(
                bucket_date=None,
                field_name=None,
                metric="rows",
                value=float(row_count),
                origin="file_stream",
            ),
            WindowObservationPoint(
                bucket_date=request.as_of,
                field_name=None,
                metric="rows",
                value=float(row_count),
                origin="file_stream",
            ),
            WindowObservationPoint(
                bucket_date=None,
                field_name=None,
                metric="error_cell_rate",
                value=error_rate,
                origin="file_stream",
            ),
            WindowObservationPoint(
                bucket_date=None,
                field_name=None,
                metric="header_drift",
                value=header_drift,
                origin="file_stream",
            ),
            WindowObservationPoint(
                bucket_date=None,
                field_name=None,
                metric="header_fingerprint_hash",
                value=float(int(header_fp[:8], 16)),
                origin="file_stream",
            ),
        ]

        if row_count > 0:
            for name in col_indices:
                points.append(
                    WindowObservationPoint(
                        bucket_date=request.as_of,
                        field_name=name,
                        metric="null_rate",
                        value=round(null_counts[name] / row_count, 6),
                        origin="file_stream",
                    )
                )
                points.append(
                    WindowObservationPoint(
                        bucket_date=request.as_of,
                        field_name=name,
                        metric="distinct",
                        value=float(len(distinct_vals[name])),
                        origin="file_stream",
                    )
                )
                if name in num_vals:
                    if small_cohort:
                        points.append(
                            WindowObservationPoint(
                                bucket_date=request.as_of,
                                field_name=name,
                                metric="sum",
                                value=None,
                                origin="file_stream",
                                suppressed_reason="small_cohort",
                            )
                        )
                    else:
                        vals = sorted(num_vals[name])
                        points.append(
                            WindowObservationPoint(
                                bucket_date=request.as_of,
                                field_name=name,
                                metric="sum",
                                value=round(sum(vals), 4),
                                origin="file_stream",
                            )
                        )
                        if request.include_quantiles and vals:
                            for m_name, q in (("p10", 0.1), ("p50", 0.5), ("p90", 0.9)):
                                q_idx = min(len(vals) - 1, max(0, int((len(vals) - 1) * q)))
                                points.append(
                                    WindowObservationPoint(
                                        bucket_date=request.as_of,
                                        field_name=name,
                                        metric=m_name,
                                        value=round(vals[q_idx], 4),
                                        origin="file_stream",
                                    )
                                )

        return ObserveWindowResult(
            connector=self.manifest.name,
            catalog=request.database or directory.name,
            namespace=request.namespace,
            object_name=request.object_name,
            points=tuple(points),
            origin="file_stream",
            is_estimate=False,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            bytes_scanned=size_bytes,
            columns_sampled=len(col_indices),
            columns_total=len(headers),
        )

    def observe_check(self, request: ObserveCheckRequest) -> ObserveCheckResult:
        """Stage 3 measure_sum check for Workbook/CSV -> DWH conservation."""
        started = time.perf_counter()
        if request.check_kind != "measure_sum" or not request.measure_field:
            raise ConnectorFailure(
                "unsupported_capability",
                "Files connector observe_check supports only measure_sum.",
            )
        directory = _resolve_dir(request.url)
        file_path, sheet = _split_object_name(directory, request.object_name)
        if not file_path.is_file():
            raise ConnectorFailure("object_not_found", f"File not found: {request.object_name}")
        if sheet is not None:
            headers, row_iter = _stream_xlsx_sheet(file_path, sheet)
        else:
            delim = "\t" if file_path.suffix.lower() == ".tsv" else ","
            headers, row_iter = _stream_delimited(file_path, delimiter=delim)
        if request.measure_field not in headers:
            raise ConnectorFailure(
                "invalid_request",
                f"Measure field {request.measure_field!r} not found in {request.object_name}.",
            )
        m_idx = headers.index(request.measure_field)
        grain = request.grain or "total"
        if grain not in {"total", "day", "month"}:
            raise ConnectorFailure(
                "invalid_request",
                f"Unsupported conservation grain {grain!r} for files connector.",
            )
        t_idx: int | None = None
        start_d: date | None = None
        end_d: date | None = None
        t_enc: str | None = None
        if grain != "total":
            if request.time_axis is None or request.time_axis.field not in headers:
                raise ConnectorFailure(
                    "invalid_request",
                    f"Grain {grain!r} requires time_axis present in {request.object_name} headers.",
                )
            t_idx = headers.index(request.time_axis.field)
            t_enc = request.time_axis.encoding
            start_d = date.fromisoformat(request.time_axis.start_date)
            end_d = date.fromisoformat(request.time_axis.end_date)
            if t_enc in MONTH_ENCODINGS:
                start_d = start_d.replace(day=1)  # month rows cover the whole start month

        sums_by_bucket: dict[str, float] = {}
        rows_by_bucket: dict[str, int] = {}
        for row in row_iter:
            bucket_key = "total"
            if t_idx is not None and t_enc is not None:
                raw_t = row[t_idx] if t_idx < len(row) else ""
                parsed_d = _parse_row_date(raw_t, t_enc)
                if parsed_d is None:
                    continue
                if start_d is not None and parsed_d < start_d:
                    continue
                if end_d is not None and parsed_d > end_d:
                    continue
                bucket_key = (
                    parsed_d.isoformat()
                    if grain == "day"
                    else f"{parsed_d.year:04d}-{parsed_d.month:02d}-01"
                )
            rows_by_bucket[bucket_key] = rows_by_bucket.get(bucket_key, 0) + 1
            if m_idx < len(row):
                num = _parse_number(row[m_idx])
                if num is not None:
                    sums_by_bucket[bucket_key] = sums_by_bucket.get(bucket_key, 0.0) + num
                else:
                    sums_by_bucket.setdefault(bucket_key, 0.0)
            else:
                sums_by_bucket.setdefault(bucket_key, 0.0)

        buckets = tuple(
            CheckBucketValue(
                bucket=b,
                row_count=rows_by_bucket[b],
                sum_value=round(sums_by_bucket.get(b, 0.0), 4),
            )
            for b in sorted(rows_by_bucket)
        )
        if grain == "total" and not buckets:
            buckets = (CheckBucketValue(bucket="total", row_count=0, sum_value=0.0),)
        return ObserveCheckResult(
            connector=self.manifest.name,
            catalog=request.database or directory.name,
            check_kind="measure_sum",
            namespace=request.namespace,
            object_name=request.object_name,
            buckets=buckets,
            origin="file_stream",
            is_estimate=False,
            duration_ms=(time.perf_counter() - started) * 1000.0,
        )


def create_connector(manifest: ConnectorManifest) -> FilesConnector:
    return FilesConnector(manifest)


def _resolve_dir(url: str) -> Path:
    parts = urlsplit(url)
    if parts.scheme not in {"file", "files"}:
        raise ConnectorFailure(
            "unsupported_url", "Files connector requires file:/// or files:/// URL."
        )
    path = Path(unquote(parts.path)).expanduser().resolve()
    if not path.is_dir():
        raise ConnectorFailure("connection_failed", f"Files directory does not exist: {path.name}")
    return path


def _split_object_name(directory: Path, object_name: str) -> tuple[Path, str | None]:
    if "#" in object_name:
        fname, sheet = object_name.split("#", 1)
    else:
        fname, sheet = object_name, None
    candidate = (directory / fname).resolve()
    if directory not in candidate.parents and candidate != directory:
        raise ConnectorFailure("unsafe_path", "File object name escapes source directory.")
    return candidate, sheet


def _catalog_object(name: str, headers: list[str], sample_rows: list[list[str]]) -> CatalogObject:
    fields: list[CatalogField] = []
    for idx, col in enumerate(headers, 1):
        vals = [r[idx - 1] for r in sample_rows if idx - 1 < len(r) and r[idx - 1] != ""]
        dtype = _infer_type(vals)
        fields.append(CatalogField(name=col, position=idx, data_type=dtype, nullable=True))
    return CatalogObject(namespace="files", name=name, kind="table", fields=tuple(fields))


def _infer_type(values: list[str]) -> str:
    if not values:
        return "TEXT"
    if all(_parse_int(v) is not None for v in values):
        return "INTEGER"
    if all(_parse_number(v) is not None for v in values):
        return "REAL"
    return "TEXT"


def _peek_delimited(
    path: Path, *, delimiter: str, limit: int = 20
) -> tuple[list[str], list[list[str]]]:
    headers, it = _stream_delimited(path, delimiter=delimiter)
    rows: list[list[str]] = []
    for row in it:
        rows.append(row)
        if len(rows) >= limit:
            break
    return headers, rows


def _stream_delimited(path: Path, *, delimiter: str) -> tuple[list[str], Iterator[list[str]]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle, delimiter=delimiter)
        headers = [h.strip() for h in next(reader, []) if h.strip()]

    def _gen() -> Iterator[list[str]]:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle, delimiter=delimiter)
            next(reader, None)
            for row in reader:
                if any(cell.strip() for cell in row):
                    yield [cell.strip() for cell in row]

    return headers, _gen()


def _xlsx_sheet_names(path: Path) -> list[str]:
    try:
        with zipfile.ZipFile(path, "r") as zf:
            wb_xml = zf.read("xl/workbook.xml")
    except (OSError, KeyError, zipfile.BadZipFile) as exc:
        raise ConnectorFailure(
            "observe_failed", f"Invalid xlsx workbook ({type(exc).__name__})."
        ) from exc
    root = ET.fromstring(wb_xml)
    return [
        str(el.attrib["name"])
        for el in root.findall(".//main:sheets/main:sheet", _XLSX_NS)
        if "name" in el.attrib
    ]


def _peek_xlsx_sheet(
    path: Path, sheet_name: str, *, limit: int = 20
) -> tuple[list[str], list[list[str]]]:
    headers, it = _stream_xlsx_sheet(path, sheet_name)
    rows: list[list[str]] = []
    for row in it:
        rows.append(row)
        if len(rows) >= limit:
            break
    return headers, rows


def _stream_xlsx_sheet(path: Path, sheet_name: str) -> tuple[list[str], Iterator[list[str]]]:
    rows = _read_xlsx_rows(path, sheet_name)
    if not rows:
        return [], iter(())
    headers = [h.strip() for h in rows[0]]
    return headers, iter(rows[1:])


def _read_xlsx_rows(path: Path, sheet_name: str) -> list[list[str]]:
    """Minimal stdlib OOXML sheet reader (sharedStrings + inlineStr + formula error `t="e"`)."""
    try:
        with zipfile.ZipFile(path, "r") as zf:
            wb = ET.fromstring(zf.read("xl/workbook.xml"))
            sheets = wb.findall(".//main:sheets/main:sheet", _XLSX_NS)
            rel_id: str | None = None
            sheet_idx: int | None = None
            r_attr = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
            for idx, el in enumerate(sheets, 1):
                if el.attrib.get("name") == sheet_name:
                    sheet_idx = idx
                    rel_id = el.attrib.get(r_attr)
                    break
            if sheet_idx is None:
                raise ConnectorFailure("object_not_found", f"Sheet {sheet_name!r} not found.")
            sheet_path = _resolve_xlsx_sheet_path(zf, rel_id, sheet_idx)
            shared: list[str] = []
            if "xl/sharedStrings.xml" in zf.namelist():
                ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in ss_root.findall("main:si", _XLSX_NS):
                    shared.append("".join(t.text or "" for t in si.findall(".//main:t", _XLSX_NS)))
            sheet_root = ET.fromstring(zf.read(sheet_path))
    except ConnectorFailure:
        raise
    except (OSError, KeyError, zipfile.BadZipFile, ET.ParseError) as exc:
        raise ConnectorFailure(
            "observe_failed", f"Could not read xlsx sheet ({type(exc).__name__})."
        ) from exc

    parsed_rows: list[list[str]] = []
    for row_el in sheet_root.findall(".//main:sheetData/main:row", _XLSX_NS):
        row_cells: dict[int, str] = {}
        max_col = -1
        for c_el in row_el.findall("main:c", _XLSX_NS):
            ref = c_el.attrib.get("r", "")
            col_idx = _col_ref_to_index(ref) if ref else (max_col + 1)
            max_col = max(max_col, col_idx)
            cell_type = c_el.attrib.get("t", "")
            val = ""
            if cell_type == "s":
                v_el = c_el.find("main:v", _XLSX_NS)
                if v_el is not None and v_el.text and v_el.text.isdigit():
                    s_idx = int(v_el.text)
                    val = shared[s_idx] if s_idx < len(shared) else ""
            elif cell_type == "inlineStr":
                val = "".join(t.text or "" for t in c_el.findall(".//main:t", _XLSX_NS))
            else:
                v_el = c_el.find("main:v", _XLSX_NS)
                val = (v_el.text or "") if v_el is not None else ""
            row_cells[col_idx] = val.strip()
        if max_col >= 0:
            row_list = [row_cells.get(i, "") for i in range(max_col + 1)]
            if any(row_list):
                parsed_rows.append(row_list)
    return parsed_rows


def _resolve_xlsx_sheet_path(
    zf: zipfile.ZipFile, rel_id: str | None, fallback_idx: int
) -> str:
    """Resolve an OOXML worksheet XML path via xl/_rels/workbook.xml.rels."""
    if rel_id and "xl/_rels/workbook.xml.rels" in zf.namelist():
        rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        for rel in rels_root:
            if rel.tag.endswith("Relationship") and rel.attrib.get("Id") == rel_id:
                target = rel.attrib.get("Target", "").strip()
                if target:
                    if target.startswith("/"):
                        return target.lstrip("/")
                    return posixpath.normpath(posixpath.join("xl", target))
    return f"xl/worksheets/sheet{fallback_idx}.xml"


def _parse_row_date(value: str, encoding: str) -> date | None:
    """Parse a CSV/Excel date cell according to ObserveTimeAxis.encoding."""
    raw = value.strip()
    if not raw:
        return None
    if encoding == "yyyy_mm_text":
        try:
            return date(int(raw[0:4]), int(raw[5:7]), 1) if raw[4:5] == "-" else None
        except ValueError:
            return None
    if encoding == "yyyymm_int":
        num = _parse_int(raw)
        if num is None or num < 100001 or num > 999912:
            return None
        try:
            return date(num // 100, num % 100, 1)
        except ValueError:
            return None
    if encoding == "yyyymmdd_int":
        num = _parse_int(raw)
        if num is None or num < 10000101 or num > 99991231:
            return None
        try:
            return date(num // 10_000, (num // 100) % 100, num % 100)
        except ValueError:
            return None
    if encoding in {"epoch_s", "epoch_ms"}:
        num_f = _parse_number(raw)
        if num_f is None:
            return None
        secs = num_f / 1000.0 if encoding == "epoch_ms" else num_f
        try:
            return datetime.fromtimestamp(secs, tz=UTC).date()
        except (OSError, OverflowError, ValueError):
            return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _col_ref_to_index(cell_ref: str) -> int:
    match = _CELL_COL_RE.match(cell_ref)
    if not match:
        return 0
    idx = 0
    for ch in match.group(1):
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _parse_int(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None


def _parse_number(value: str) -> float | None:
    try:
        return float(value)
    except ValueError:
        return None


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
