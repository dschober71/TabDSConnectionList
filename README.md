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
├── requirements.txt                  # Python dependencies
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
