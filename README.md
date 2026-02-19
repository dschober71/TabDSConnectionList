# Tableau Connection Inventory – Developer Reference

> **For non-technical users and Tableau administrators:** see [README_CUSTOMER.md](README_CUSTOMER.md) for a plain-language guide with step-by-step instructions.

---

> ⚠️ **Disclaimer:** This tool is provided **as-is**. Testing was limited to a specific Tableau Cloud environment and a small number of datasource types. There is **no warranty** of any kind. Always have a verified backup of your datasources before running any replacement operation, and always test on a non-production environment first. **Use at your own risk. Know what you are doing.**

---

A Python tool that inventories all database connections across published data sources and workbooks on a Tableau Server or Tableau Cloud site, and generates an HTML + CSV report.

A **Phase 2** bulk-replace mode lets you safely update connection strings on published data sources via the Tableau REST API, with an automatic backup step and an interactive confirmation flow.

---

## Features

- Authenticates via Personal Access Token or username/password
- Paginates through all published datasources and workbooks
- Filters connections by type (e.g. `postgres`, `saphana`, `sqlserver`, …)
- Generates a self-contained, interactive **HTML report** with:
  - Summary cards and breakdown tables (by server, database, project)
  - Sortable, searchable connection table with **clickable asset links** (uses `webpageUrl` from the REST API for correct Tableau UI URLs)
  - Group-by selector
  - In-browser CSV export and print support
- Exports a plain **CSV** file
- Structured **log file** output
- `--dry-run` mode to verify connectivity without generating output
- `--verbose` flag for DEBUG-level logging
- Retry logic with exponential back-off for rate-limited requests
- **Phase 2**: safe bulk-replace flow with:
  - Automatic backup (JSON snapshot + optional `.tdsx` download, controlled by `--backup-mode`)
  - Bold safety warning banner
  - Interactive single-datasource test step
  - Two-step confirmation (`yes/NO` + exact `CONFIRM`)
  - Post-replace HTML report
- **Legacy manifest mode** (`--update-connections`) with full manifest validation

---

## Requirements

- Python 3.9+
- Tableau Server 2021.1+ or Tableau Cloud
- `requests>=2.31.0`, `PyYAML>=6.0.1`

---

## Setup

```bash
# 1. Clone / download the project files
cd tableau-connection-inventory

# 2. Create a virtual environment (recommended)
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Copy and edit the configuration file
cp config.yaml.template config.yaml
# Edit config.yaml with your server URL, credentials, and filter settings
```

---

## Configuration

All settings live in `config.yaml`. Key sections:

| Section | Key | Description |
|---|---|---|
| `tableau` | `server_url` | Full URL of your Tableau instance |
| `tableau` | `site_id` | Content URL of the site; `""` for the Default site |
| `tableau` | `auth_method` | `token` (PAT) or `password` |
| `tableau` | `token_name` / `token_secret` | Personal Access Token credentials |
| `tableau` | `username` / `password` | Username/password credentials |
| `tableau` | `api_version` | REST API version (e.g. `3.23`) |
| `filter` | `connection_type` | Type to include; `""` for all types |
| `output` | `html_file` | Path for the HTML report |
| `output` | `csv_file` | Path for the CSV export; `""` to skip |
| `output` | `log_file` | Path for log file; `""` for console only |
| `replace` | `enabled` | Safety gate – must be `true` before `--replace` does anything |
| `replace` | `saphana` / `postgres` | Per-type replacement values |
| `backup` | `enabled` | Enable automatic backup before replacing |
| `backup` | `backup_dir` | Local folder for backup output |
| `backup` | `download_tdsx` | Download `.tdsx` per datasource (overridden by `--backup-mode`) |

**Do not commit credentials.** `config.yaml` is in `.gitignore`. Use environment variable substitution or a secrets manager in CI/CD pipelines.

---

## Usage

### Phase 1 – Inventory

```bash
# Verify connectivity (no report generated)
python tableau_connection_inventory.py --dry-run

# Run full inventory with default config
python tableau_connection_inventory.py

# Use a custom config file
python tableau_connection_inventory.py --config my_config.yaml

# Enable verbose/debug output
python tableau_connection_inventory.py --verbose
```

Output files (paths configurable in `config.yaml`):
- `tableau_connections_report.html` – interactive HTML report
- `tableau_connections_report.csv` – flat CSV for spreadsheet use
- `connection_inventory.log` – timestamped log file

### Phase 2 – Bulk Replace

Set `replace.enabled: true` and the appropriate `replace.<type>` block in `config.yaml`, then:

```bash
# Run replacement (backup defaults taken from config.yaml)
python tableau_connection_inventory.py --replace

# JSON-only backup (no .tdsx download – faster, less disk space)
python tableau_connection_inventory.py --replace --backup-mode json

# Full backup: JSON snapshot + .tdsx file per datasource
python tableau_connection_inventory.py --replace --backup-mode full
```

`--backup-mode` overrides `backup.download_tdsx` from `config.yaml` at runtime.

### Legacy Manifest Mode

For targeted, connection-by-connection updates (requires datasource/connection IDs from the inventory report):

```bash
python tableau_connection_inventory.py --update-connections connections_update.yaml
```

Manifest format (`connections_update.yaml`):

```yaml
updates:
  - datasource_id: "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
    connection_id:  "yyyyyyyy-yyyy-yyyy-yyyy-yyyyyyyyyyyy"
    server_address: "new-db-host.company.com"
    server_port: "5432"
    database_name: "production_db"
    db_username: "svc_tableau"
    # db_password: "s3cr3t"    # optional; only include if changing password
    embed_password: true
```

The manifest is validated before any changes are made (UUID format checks, required fields, known keys, type checks).

---

## Known Limitations of the Tableau REST API

These limitations were discovered through live API testing and affect the bulk-replace feature. They are **not bugs in this tool** — they reflect constraints of the Tableau REST API itself.

### `dbName` is not updatable via the connection endpoint

**Symptom:** Sending `new_database_name` in the replace config causes a `400 Bad Request – Payload is either malformed or incomplete` error.

**Cause:** The Tableau REST API `PUT .../datasources/{id}/connections/{conn_id}` endpoint does not accept `dbName` as an updatable field for connection types where the database name is stored at the datasource level (inside the `.tdsx` file) rather than the connection level. This was confirmed by live testing across all connection types present (postgres, snowflake, and others) — `dbName` never appears in `GET /connections` responses and always returns `400` when included in a PUT body.

**Affected connection types:** Confirmed for **PostgreSQL**. Almost certainly the same for **SAP HANA** and other types, though not directly tested (no HANA datasources were available in the test environment).

**Workaround:** Leave `new_database_name: ""` in `config.yaml` for all connection types. Only `serverAddress` and `serverPort` are reliably updatable. The config template defaults reflect this.

---

### `webpageUrl` is omitted from datasource responses at large page sizes

**Symptom:** Clickable links in the HTML report are broken for datasources (workbook links work).

**Cause:** Tableau Cloud silently omits the `webpageUrl` field from datasource responses when `pageSize` is approximately 35 or above, even with `fields=_all_`. This is a server-side behaviour with no documented explanation.

**Workaround (already implemented):** The tool uses `pageSize=25` when fetching datasources with `fields=_all_`, which keeps the response below the threshold. Datasources where the API still doesn't return `webpageUrl` (e.g. certain system datasources) fall back to a LUID-based URL.

---

### Workbook-embedded connections cannot be updated via the REST API

The `PUT .../datasources/{id}/connections/{conn_id}` endpoint only works for **published datasources**. Connections embedded inside workbooks cannot be changed through the API — they must be edited in Tableau Desktop and republished.

---

## Experimental: Document API `dbName` Update

Because the REST API cannot update `dbName`, this project includes an optional second pass that uses the unofficial [`tableaudocumentapi`](https://github.com/tableau/document-api-python) library to modify the database name directly inside the `.tdsx` file.

### How it works

1. Download the `.tdsx` file via `GET /datasources/{id}/content`
2. Parse the embedded XML using `tableaudocumentapi.Datasource.from_file()`
3. Set `connection.dbname` on every connection found in the file
4. Save the modified file locally
5. Re-publish to Tableau via `PUT /datasources/{id}?overwrite=true` (multipart upload)

### Important caveats

| Concern | Details |
|---|---|
| Unsupported library | `tableaudocumentapi` is unofficial and not actively maintained (last release: v0.11, November 2022). Use at your own risk. |
| Republish disruption | Re-publishing a datasource is more invasive than a REST API connection update. The datasource may briefly be unavailable and subscriptions or permissions may be reset in some Tableau configurations. |
| Opt-in only | The Document API pass is **disabled by default**. Set `replace.use_document_api: true` in `config.yaml` to enable it. |
| Separate dependency | Requires `pip install -r requirements-docapi.txt` (not included in `requirements.txt`). |

### Setup

```bash
# 1. Install the optional dependency
pip install -r requirements-docapi.txt

# 2. Enable in config.yaml
replace:
  use_document_api: true
  postgres:
    new_database_name: "new_db_name"   # must be non-empty for the pass to run
    ...

# 3. Run as normal
python tableau_connection_inventory.py --replace
```

The Document API pass runs **after** the REST API replacement step, as an additional interactive confirmation step.

### Branch note

This feature lives on the `feature/document-api-dbname` branch. It is not merged to `main` because the underlying library is unsupported and the republish approach has side effects that must be validated per environment.

---

## HTML Report – Asset Links

Datasource and workbook names in the HTML report are clickable links to the Tableau UI. The links use the `webpageUrl` field returned by the Tableau REST API (which contains the correct numeric `vizportalId`). A LUID-based fallback is used only if `webpageUrl` is not present in the API response.

---

## Finding API Version and Site ID

- **API version**: See [Tableau REST API version compatibility](https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_concepts_versions.htm). Use `3.23` for Tableau Cloud or Server 2023.3+.
- **Site ID**: In Tableau Cloud, sign in and look at your URL: `https://10ax.online.tableau.com/#/site/**mysite**/home`. The bold part is your `site_id`. Use `""` for the Default site on Tableau Server.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `401 Unauthorized` | Check `token_name`, `token_secret`, or username/password |
| `403 Forbidden` on datasources | Your account needs at least Viewer access; Site Admin for all datasources |
| Empty report, 0 connections | Connection type filter may not match; try `connection_type: ""` to see all |
| `SSLError` | Export `REQUESTS_CA_BUNDLE` pointing to your CA bundle |
| Rate limit (429) | Increase `retry_backoff_seconds` and `max_retries` in config |
| Links in HTML report open wrong page | Ensure your Tableau API returns `webpageUrl`; check Tableau Server version |

---

## Project Structure

```
.
├── tableau_connection_inventory.py   # Main script
├── config.yaml.template              # Configuration template (commit this)
├── config.yaml                       # Your local config (gitignored – never commit)
├── requirements.txt                  # Python dependencies (core)
├── requirements-docapi.txt           # Optional: Document API dependency (tableaudocumentapi)
├── README.md                         # This file (developer reference)
└── README_CUSTOMER.md                # Non-technical user guide
```

---

## REST API References

- [Sign In](https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_concepts_auth.htm)
- [Query Datasources](https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_ref_data_sources.htm#query_data_sources)
- [Query Datasource Connections](https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_ref_data_sources.htm#query_data_source_connections)
- [Update Datasource Connection](https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_ref_data_sources.htm#update_data_source_connection)
- [Query Workbooks](https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_ref_workbooks_and_views.htm#query_workbooks_for_site)
- [Query Workbook Connections](https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_ref_workbooks_and_views.htm#query_workbook_connections)
