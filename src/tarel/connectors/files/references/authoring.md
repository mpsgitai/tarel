# Files Connector Authoring Notes

Read-only stdlib connector for local/SMB CSV, TSV, and `.xlsx` folders.
Stage 1 (`observe_metadata`) inspects `os.stat()` and `.xlsx` workbook sheet names with zero cell reads.
Stage 2 (`observe_window`) enforces `max_file_bytes` and reports `header_drift` and Excel `error_cell_rate`.
