# Schemas

`result-v1.schema.json` describes the JSON result every script writes. `schema_version` is
the literal `1.0.0`. `run` identifies the execution: `suite` and `run_id` (safe tokens),
`region` and `endpoint_hostname` (both nullable, hostname only), `started_at` and
`finished_at` (RFC 3339), `completed` and `interrupted` flags, and `tool_versions` (name to
version string). `summary` counts checks per state (`passed`, `failed`, `error`, `skipped`,
`not_tested`). `cleanup` records whether cleanup was `attempted` and its `state`. `checks`
holds one entry per operation with `id`, `state`, `duration_ms` (nullable integer), and
`code` (nullable short token such as an S3 error code). Bucket names, object keys, request
bodies, and free-text errors are never written. A sample lives at
`tests/fixtures/results/example_report.json`.

`integration-catalog-v1.schema.json` is the contract for `integrations/catalog.yaml`, an
internal validation input; customer-facing output comes from
`tools/build_integration_matrix.py`.
