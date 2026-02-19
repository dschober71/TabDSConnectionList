# Tableau Connection Manager – Customer Guide

**Version 2.0 | For non-technical users and Tableau administrators**

---

> ⚠️ **Disclaimer:** This tool is provided **as-is**, with no warranty of any kind. Testing was limited and may not cover every Tableau environment or configuration. **Always create and verify a backup of your datasources before running any replacement operation.** Always test on a non-production environment first. **Know what you are doing before you proceed.**

---

## What does this tool do?

This tool connects to your Tableau Server or Tableau Cloud environment and does two things:

1. **Creates an inventory report** – a clear, clickable HTML overview of every database connection used by your published data sources and workbooks.

2. **Updates connection strings in bulk** – if your database server has moved (new hostname, new port, new database name), the tool can update all affected Tableau data sources automatically, safely, and with a full backup.

---

## Before you start – Prerequisites

You will need:

- **Python 3.9 or newer** installed on your computer
  → Download from [python.org](https://www.python.org/downloads/)
- **A Tableau Personal Access Token (PAT)**
  → In Tableau: click your profile picture → **My Account Settings** → **Personal Access Tokens** → **Create new token**
  → Write down the token name and secret – the secret is only shown once
- **Site Administrator** role on the Tableau site (required to read and update all data sources)

---

## Installation (one-time setup)

Open a terminal / command prompt and run these commands:

```
# 1. Go to the folder where you saved the tool files
cd path/to/tableau-connection-manager

# 2. Create an isolated Python environment (recommended)
python -m venv .venv

# 3. Activate it
#    On Mac/Linux:
source .venv/bin/activate
#    On Windows:
.venv\Scripts\activate

# 4. Install required packages
pip install -r requirements.txt
```

You only need to do this once.

---

## Configuration

The tool reads all settings from a file called **`config.yaml`**.

**Step 1:** Copy the template:

```
cp config.yaml.template config.yaml
```

**Step 2:** Open `config.yaml` in any text editor and fill in your values.

The most important settings:

| Setting | Where to find it | Example |
|---|---|---|
| `server_url` | Your Tableau login page URL | `https://eu-west-1a.online.tableau.com` |
| `site_id` | The part of the URL after `/site/` | `mycompany` |
| `token_name` | Name you gave your PAT | `my-inventory-token` |
| `token_secret` | The secret shown when you created the PAT | `abc123…` |
| `connection_type` | Type of database to report on | `saphana` or `postgres` |

> ⚠️ **Never share `config.yaml` with others or upload it to the internet.** It contains your access token.

---

## Step 1 – Create an Inventory Report

This step reads all data sources and workbooks and creates an HTML report. **No changes are made to Tableau.**

```
python tableau_connection_inventory.py
```

When it finishes, open the file `tableau_connections_report.html` in your browser.

**What the report shows:**

- A summary at the top: total number of connections, unique servers, databases, projects
- A table with every matching connection – click on any **data source name** or **workbook name** to open it directly in Tableau
- Use the **Search box** to filter by any value (server name, project, owner, …)
- Use **Group by** to group the table by server, database, or project
- Use **Export CSV** to save the data as a spreadsheet

**To verify connectivity only (no report):**

```
python tableau_connection_inventory.py --dry-run
```

---

## Step 2 – Bulk Update Connection Strings

> **Only use this step when you need to change database server addresses, ports, or database names across multiple Tableau data sources.**

### Background

When a database server is migrated to a new host or a new port, every Tableau data source that connects to it needs to be updated. This tool automates that process.

> ⚠️ **Important:** Only **published data sources** can be updated through the API. Data sources **embedded inside workbooks** (shown in orange in the report) must be updated manually in **Tableau Desktop**.

---

### Before you run the update

1. **Run on a test environment first** – never run on production without testing
2. **Verify your backup folder** after the backup step (see below)
3. **Check that the new server/port/database is reachable** from your Tableau server
4. **Inform Tableau users** that data sources may briefly show connection errors during the update

---

### What can — and cannot — be changed via this tool

> ⚠️ **Important: Read this before configuring the replace section.**

The tool updates Tableau data source connections by calling the **Tableau REST API**. The API does **not** support changing every field you might expect. The table below shows what was confirmed through testing:

| Field | Can it be updated? | Notes |
|---|---|---|
| Server address (hostname) | ✅ Yes | Reliably works for all tested types |
| Server port | ✅ Yes | Reliably works for all tested types |
| Database name (`dbName`) | ❌ No | Returns a `400 Bad Request` error for all tested connection types (postgres, snowflake, …). The database name is stored inside the Tableau datasource file itself, not in the connection record the API can edit. Leave `new_database_name: ""` in config. |
| Database username | ✅ Yes | Works when `embed_password` is also set |
| Database password | ✅ Yes | Works when `embed_password` is also set |
| Embed password flag | ✅ Yes | Set to `~` (null) in config to leave it unchanged |

**What to do if `dbName` needs to change:** The database name inside the datasource file cannot be changed via the REST API. There are two options:

- **Manual approach (recommended for most users):** Open the datasource in Tableau Desktop, edit the connection, update the database name, and republish. This is the safest method.
- **Experimental automated approach:** The `feature/document-api-dbname` branch of this tool includes an optional second pass that can update the database name by downloading the datasource file, modifying it, and re-publishing it. This uses an unofficial Tableau library and has additional risks — see [README.md](README.md) for details. Only use this if you are comfortable with the technical caveats.

---

### Configure the replacement values

Open `config.yaml` and fill in the `replace` section:

```yaml
replace:
  enabled: true        # ← Must be true to allow replacements

  saphana:             # ← Use the same value as filter.connection_type
    new_server_address: "new-hana-server.company.com"
    new_server_port: "30015"
    new_database_name: ""      # Leave empty – cannot be changed via the API
    new_db_username: ""        # Leave empty to keep the existing username
    new_db_password: ""        # Leave empty to keep the existing password
    embed_password: ~          # Leave as ~ to keep the existing setting
```

**SAP HANA port numbering:**
The default SAP HANA port is `3<instance number>15`. For instance 00, that is `30015`. For instance 01, it is `30115`. Ask your SAP Basis team for the correct port.

---

### Run the update

```
python tableau_connection_inventory.py --replace
```

The tool will walk you through a **safe, step-by-step process**:

---

#### What happens, step by step

**1. Inventory**
The tool first reads all connections and saves a pre-change HTML report.

**2. Automatic backup**
Before making any change, the tool:
- Saves a **JSON file** with all connection details (server, port, database, username) as they are *right now*
- Downloads a **.tdsx backup file** for each affected data source

The backup is saved in a timestamped folder, for example:
`./tableau_backup/20240315_143022/`

> Keep this folder safe – you will need it if you want to roll back.

**3. Warning banner**
The tool prints a clear warning showing exactly what will be changed and how many data sources are affected. Read it carefully.

**4. Test on one data source (mandatory)**
The tool prints a list of all affected data sources with their IDs, for example:

```
abc12345-...  |  Sales HANA  |  project: Finance
def67890-...  |  HR Data     |  project: HR
```

You must enter the ID of **one** data source to test the change on first. Type it and press Enter.

- The tool applies the new connection settings to that one data source only.
- **Go to Tableau** and verify that the data source connects successfully with the new settings.
- Come back to the terminal and answer: `yes` to proceed, or anything else to stop.

> If you press Enter without typing an ID, the process is cancelled and **no changes are made**.

**5. Final confirmation**
After the test succeeds, the tool asks you to type the word `CONFIRM` (in capital letters) to apply the change to all remaining data sources.

- Typing anything else cancels the batch update.
- Only the exact word `CONFIRM` proceeds.

**6. Batch update**
The tool updates each data source one by one and prints the result:

```
  ✓  Sales HANA  (abc12345…)
  ✓  HR Data     (def67890…)
  ✗  Old Report  (fff00001…)  ERROR: Forbidden
```

**7. Post-update report**
A new HTML report is generated with the updated connection details.

---

### Rolling back after an update

The backup folder contains:

1. **`connections_snapshot.json`** – a JSON file with all connection details *before* the change. You can use this as reference to restore the original values manually.

2. **`*.tdsx` files** – the original data source files. To restore a data source:
   - Open Tableau Desktop
   - Connect to Tableau Server/Cloud
   - Delete the current (updated) version of the data source
   - Publish the `.tdsx` file from the backup folder

---

## Command Reference

| Command | What it does |
|---|---|
| `python tableau_connection_inventory.py` | Create inventory report (read-only) |
| `python tableau_connection_inventory.py --dry-run` | Test connectivity only, no report |
| `python tableau_connection_inventory.py --verbose` | Show detailed debug output |
| `python tableau_connection_inventory.py --replace` | Run bulk connection replacement |
| `python tableau_connection_inventory.py --replace --backup-mode json` | Replace – save JSON backup only (no file download) |
| `python tableau_connection_inventory.py --replace --backup-mode full` | Replace – save JSON backup and download each datasource file |
| `python tableau_connection_inventory.py --config other.yaml` | Use a different config file |

---

## Output files

| File | Description |
|---|---|
| `tableau_connections_report.html` | Main inventory report (open in browser) |
| `tableau_connections_report.csv` | Same data as a spreadsheet |
| `connection_inventory.log` | Full log of all operations |
| `tableau_backup/<timestamp>/connections_snapshot.json` | Pre-change backup (JSON) |
| `tableau_backup/<timestamp>/*.tdsx` | Pre-change backup (data source files) |
| `tableau_connections_report_post-replacement_<timestamp>.html` | Report after replacement |

---

## Frequently Asked Questions

**Q: The tool says "No connections found". What's wrong?**
A: Check that `filter.connection_type` in `config.yaml` matches exactly what Tableau reports. Common values: `saphana`, `postgres`, `sqlserver`, `oracle`. Try setting it to `""` (empty) to see all connection types.

**Q: Some data sources failed to update. What do I do?**
A: Check the log file for the specific error. Common reasons:
- `400 Bad Request` — The config contains a field the API does not support (most likely `new_database_name` is not empty — see the table above). Set it to `""` and retry.
- The Tableau account does not have Write permission on that data source
- The data source is locked (someone has it open in Desktop)
- The data source is embedded in a workbook (cannot be updated via API)

**Q: Can I update workbook-embedded connections?**
A: No. Workbook-embedded connections (shown in orange in the report) cannot be updated through the REST API. You need to open the workbook in Tableau Desktop, edit the connection there, and republish.

**Q: Is it safe to run the inventory report on production?**
A: Yes. The inventory (`python tableau_connection_inventory.py` without `--replace`) is completely read-only. It does not change anything on the Tableau server.

**Q: Can I run the update multiple times?**
A: Yes. If a connection has already been updated to the new values, updating it again with the same values is harmless.

**Q: The tool stopped halfway through the update. Are my data sources in a broken state?**
A: The data sources that were already updated will have the new connection settings. The ones not yet reached are unchanged. Re-run with `--replace`, use the same test data source, type `CONFIRM`, and the remaining ones will be processed. Check the log file to see which ones were already done.

---

## Support

For technical issues, provide the following to your support contact:
- The `connection_inventory.log` file
- The `connections_snapshot.json` from the backup folder
- The exact error message shown in the terminal
- The Tableau Server version and API version in `config.yaml`
