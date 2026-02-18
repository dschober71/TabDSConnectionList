# Tableau Connection Inventory

A Python tool that inventories all database connections across published data sources and workbooks on a Tableau Server or Tableau Cloud site, and generates an HTML + CSV report.

A **Phase 2** update mode lets you bulk-update connection strings on published data sources via the same REST API.

---

## Features

- Authenticates via Personal Access Token or username/password
- Paginates through all published datasources and workbooks
- Filters connections by type (e.g. `postgres`, `saphana`, `sqlserver`, …)
- Generates a self-contained, interactive **HTML report** with:
  - Summary cards and breakdown tables (by server, database, project)
  - Sortable, searchable connection table
  - Group-by selector
  - In-browser CSV export and print support
- Exports a plain **CSV** file
- Structured **log file** output
- `--dry-run` mode to verify connectivity without generating output
- `--verbose` flag for DEBUG-level logging
- Retry logic with exponential back-off for rate-limited requests
- **Phase 2**: bulk-update connections from a YAML manifest

---

## Requirements

- Python 3.9+
- Tableau Server 2021.1+ or Tableau Cloud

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
cp config.yaml my_config.yaml
# Edit my_config.yaml with your server URL, credentials, and filter settings
```

---

## Configuration

All settings live in `config.yaml`.  Key sections:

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

**Do not commit credentials.**  Use environment variable substitution or a secrets manager in CI/CD pipelines.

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

# All flags combined
python tableau_connection_inventory.py --config my_config.yaml --verbose
```

Output files (paths set in config):
- `tableau_connections_report.html` – interactive HTML report
- `tableau_connections_report.csv` – flat CSV for spreadsheet use
- `connection_inventory.log` – timestamped log file

### Phase 2 – Update Connections

Create a `connections_update.yaml` manifest listing the changes to apply:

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

  - datasource_id: "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    connection_id:  "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    server_address: "another-host.company.com"
```

Only include the fields you want to change.  Then run:

```bash
python tableau_connection_inventory.py --update-connections connections_update.yaml
```

> **Tip:** Run the Phase 1 inventory first to get the `datasource_id` and `connection_id` values from the HTML report or CSV export.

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
| `SSLError` | Add `verify: false` in code or export `REQUESTS_CA_BUNDLE` pointing to your CA bundle |
| Rate limit (429) | Increase `retry_backoff_seconds` and `max_retries` in config |

---

## Project Structure

```
.
├── tableau_connection_inventory.py   # Main script
├── config.yaml                       # Configuration (edit before running)
├── connections_update.yaml           # Phase 2 update manifest (create as needed)
├── requirements.txt                  # Python dependencies
└── README.md                         # This file
```

---

## REST API References

- [Sign In](https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_concepts_auth.htm)
- [Query Datasources](https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_ref_data_sources.htm#query_data_sources)
- [Query Datasource Connections](https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_ref_data_sources.htm#query_data_source_connections)
- [Update Datasource Connection](https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_ref_data_sources.htm#update_data_source_connection)
- [Query Workbooks](https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_ref_workbooks_and_views.htm#query_workbooks_for_site)
- [Query Workbook Connections](https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_ref_workbooks_and_views.htm#query_workbook_connections)
