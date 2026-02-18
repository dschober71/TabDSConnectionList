#!/usr/bin/env python3
"""
tableau_connection_inventory.py
================================
Inventories database connections across all published data sources and workbooks
on a Tableau Server or Tableau Cloud site, then produces an HTML (and optional CSV)
report.

Phase 2 (update) functionality is included via the --update-connections flag and
a connections_update.yaml manifest file.

Usage examples
--------------
# Dry-run – verify connectivity only
python tableau_connection_inventory.py --config config.yaml --dry-run

# Full inventory with verbose logging
python tableau_connection_inventory.py --config config.yaml --verbose

# Inventory + CSV export
python tableau_connection_inventory.py --config config.yaml

# Phase 2 – update connections defined in an update manifest
python tableau_connection_inventory.py --config config.yaml --update-connections connections_update.yaml
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import requests
import yaml

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class ConnectionRecord:
    """A single database connection discovered on the Tableau site."""
    connection_id: str
    connection_type: str
    server_address: str
    server_port: str
    database_name: str
    db_username: str
    password_embedded: bool

    # Parent asset info
    asset_type: str          # "datasource" | "workbook_embedded"
    asset_id: str
    asset_name: str
    project_name: str
    owner_name: str
    last_updated: str

    # Only set for workbook-embedded connections
    workbook_id: str = ""
    workbook_name: str = ""


@dataclass
class Config:
    """Typed configuration loaded from config.yaml."""
    server_url: str
    site_id: str
    auth_method: str
    token_name: str
    token_secret: str
    username: str
    password: str
    api_version: str
    request_timeout: int
    max_retries: int
    retry_backoff_seconds: int
    connection_type_filter: str
    html_file: str
    csv_file: str
    log_file: str
    log_level: str


# ---------------------------------------------------------------------------
# Configuration loading
# ---------------------------------------------------------------------------

def load_config(config_path: str) -> Config:
    """Load and validate configuration from a YAML file.

    Args:
        config_path: Path to the YAML configuration file.

    Returns:
        A populated Config dataclass.

    Raises:
        SystemExit: If required keys are missing or the file cannot be read.
    """
    path = Path(config_path)
    if not path.exists():
        sys.exit(f"[ERROR] Configuration file not found: {config_path}")

    with path.open("r", encoding="utf-8") as fh:
        raw: Dict[str, Any] = yaml.safe_load(fh)

    tab = raw.get("tableau", {})
    filt = raw.get("filter", {})
    out = raw.get("output", {})

    server_url = tab.get("server_url", "").rstrip("/")
    if not server_url:
        sys.exit("[ERROR] tableau.server_url must be set in config.yaml")

    return Config(
        server_url=server_url,
        site_id=tab.get("site_id", ""),
        auth_method=tab.get("auth_method", "token"),
        token_name=tab.get("token_name", ""),
        token_secret=tab.get("token_secret", ""),
        username=tab.get("username", ""),
        password=tab.get("password", ""),
        api_version=str(tab.get("api_version", "3.23")),
        request_timeout=int(tab.get("request_timeout", 30)),
        max_retries=int(tab.get("max_retries", 3)),
        retry_backoff_seconds=int(tab.get("retry_backoff_seconds", 2)),
        connection_type_filter=filt.get("connection_type", "").lower(),
        html_file=out.get("html_file", "tableau_connections_report.html"),
        csv_file=out.get("csv_file", "tableau_connections_report.csv"),
        log_file=out.get("log_file", "connection_inventory.log"),
        log_level=out.get("log_level", "INFO").upper(),
    )


# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

def setup_logging(log_level: str, log_file: str, verbose: bool) -> logging.Logger:
    """Configure root logger with console and (optionally) file handlers.

    Args:
        log_level: Logging level string (DEBUG/INFO/WARNING/ERROR).
        log_file:  Path to log file; empty string disables file logging.
        verbose:   If True, force DEBUG level on the console handler.

    Returns:
        Configured logger instance.
    """
    logger = logging.getLogger("tableau_inventory")
    level = logging.DEBUG if verbose else getattr(logging, log_level, logging.INFO)
    logger.setLevel(logging.DEBUG)  # capture everything; handlers filter

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(level)
    console.setFormatter(fmt)
    logger.addHandler(console)

    if log_file:
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(fmt)
        logger.addHandler(fh)

    return logger


# ---------------------------------------------------------------------------
# Tableau REST API client
# ---------------------------------------------------------------------------

class TableauClient:
    """Thin wrapper around the Tableau REST API.

    Handles authentication, pagination, retries, and rate-limit back-off.

    Args:
        config:  Loaded configuration.
        logger:  Logger instance.
    """

    PAGE_SIZE = 100  # items per paginated request

    def __init__(self, config: Config, logger: logging.Logger) -> None:
        self.config = config
        self.logger = logger
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json", "Content-Type": "application/json"})
        self.auth_token: Optional[str] = None
        self.site_id_internal: str = ""  # LUID returned by sign-in
        self._base = f"{config.server_url}/api/{config.api_version}"

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    def sign_in(self) -> None:
        """Authenticate against the Tableau server and store the auth token.

        Raises:
            SystemExit: On authentication failure.
        """
        cfg = self.config
        self.logger.info("Signing in to %s (site: '%s') …", cfg.server_url, cfg.site_id)

        if cfg.auth_method == "token":
            credentials = {
                "personalAccessTokenName": cfg.token_name,
                "personalAccessTokenSecret": cfg.token_secret,
            }
        else:
            credentials = {"name": cfg.username, "password": cfg.password}

        body = {
            "credentials": {
                **credentials,
                "site": {"contentUrl": cfg.site_id},
            }
        }

        resp = self._request("POST", f"{self._base}/auth/signin", json=body, authenticated=False)
        data = resp.get("credentials", {})
        self.auth_token = data.get("token")
        self.site_id_internal = data.get("site", {}).get("id", "")
        self.session.headers["X-Tableau-Auth"] = self.auth_token
        self.logger.info("Authenticated – site LUID: %s", self.site_id_internal)

    def sign_out(self) -> None:
        """Invalidate the current auth token."""
        try:
            self._request("POST", f"{self._base}/auth/signout")
            self.logger.info("Signed out successfully.")
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("Sign-out failed (non-critical): %s", exc)

    # ------------------------------------------------------------------
    # Generic HTTP helper
    # ------------------------------------------------------------------

    def _request(
        self,
        method: str,
        url: str,
        authenticated: bool = True,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Send an HTTP request with retry / back-off logic.

        Args:
            method:        HTTP verb (GET, POST, PUT, …).
            url:           Full URL to request.
            authenticated: Whether the auth token header is expected.
            **kwargs:      Extra arguments forwarded to requests.request().

        Returns:
            Parsed JSON response body as a dict.

        Raises:
            requests.HTTPError: On unrecoverable HTTP errors.
            SystemExit:         On authentication errors.
        """
        cfg = self.config
        for attempt in range(1, cfg.max_retries + 1):
            try:
                resp = self.session.request(
                    method,
                    url,
                    timeout=cfg.request_timeout,
                    **kwargs,
                )

                # Rate-limit: 429
                if resp.status_code == 429:
                    wait = cfg.retry_backoff_seconds * attempt
                    self.logger.warning("Rate-limited (429). Waiting %ds before retry %d/%d …", wait, attempt, cfg.max_retries)
                    time.sleep(wait)
                    continue

                # Auth errors are unrecoverable
                if resp.status_code == 401:
                    sys.exit(f"[ERROR] Authentication failed (401). Check credentials. URL: {url}")

                resp.raise_for_status()

                # 204 No Content – return empty dict
                if resp.status_code == 204 or not resp.content:
                    return {}

                return resp.json()

            except requests.exceptions.ConnectionError as exc:
                wait = cfg.retry_backoff_seconds * attempt
                self.logger.warning("Connection error (attempt %d/%d): %s. Retrying in %ds …", attempt, cfg.max_retries, exc, wait)
                time.sleep(wait)

            except requests.exceptions.Timeout:
                self.logger.warning("Request timed out (attempt %d/%d). Retrying …", attempt, cfg.max_retries)
                time.sleep(cfg.retry_backoff_seconds)

        sys.exit(f"[ERROR] All {cfg.max_retries} attempts failed for {method} {url}")

    # ------------------------------------------------------------------
    # Pagination helper
    # ------------------------------------------------------------------

    def _paginate(self, endpoint: str, collection_key: str) -> Iterator[Dict[str, Any]]:
        """Yield items from a paginated Tableau REST endpoint.

        Args:
            endpoint:       API path relative to the base URL (starts with /).
            collection_key: Top-level JSON key holding the list of items.

        Yields:
            Individual item dicts.
        """
        page = 1
        while True:
            url = f"{self._base}{endpoint}"
            params = {"pageSize": self.PAGE_SIZE, "pageNumber": page}
            self.logger.debug("GET %s (page %d)", url, page)
            data = self._request("GET", url, params=params)

            items = data.get(collection_key, {})
            # The REST API wraps list responses; drill into the inner list
            # e.g. {"datasources": {"datasource": [...]}}
            inner_key = list(items.keys())[0] if items else None
            if not inner_key:
                break
            batch = items[inner_key]
            if isinstance(batch, dict):
                batch = [batch]  # single-item response is not a list
            if not batch:
                break

            yield from batch

            pagination = data.get("pagination", {})
            total = int(pagination.get("totalAvailable", 0))
            page_number = int(pagination.get("pageNumber", page))
            page_size = int(pagination.get("pageSize", self.PAGE_SIZE))
            if page_number * page_size >= total:
                break
            page += 1

    # ------------------------------------------------------------------
    # Datasource queries
    # ------------------------------------------------------------------

    def get_all_datasources(self) -> List[Dict[str, Any]]:
        """Return all published datasources on the site.

        Returns:
            List of datasource dicts from the REST API.
        """
        self.logger.info("Fetching all published datasources …")
        endpoint = f"/sites/{self.site_id_internal}/datasources"
        items = list(self._paginate(endpoint, "datasources"))
        self.logger.info("Found %d published datasource(s).", len(items))
        return items

    def get_datasource_connections(self, datasource_id: str) -> List[Dict[str, Any]]:
        """Return connection details for a single published datasource.

        Args:
            datasource_id: LUID of the datasource.

        Returns:
            List of connection dicts.
        """
        url = f"{self._base}/sites/{self.site_id_internal}/datasources/{datasource_id}/connections"
        self.logger.debug("Fetching connections for datasource %s", datasource_id)
        data = self._request("GET", url)
        conns = data.get("connections", {}).get("connection", [])
        if isinstance(conns, dict):
            conns = [conns]
        return conns

    # ------------------------------------------------------------------
    # Workbook queries
    # ------------------------------------------------------------------

    def get_all_workbooks(self) -> List[Dict[str, Any]]:
        """Return all workbooks on the site.

        Returns:
            List of workbook dicts from the REST API.
        """
        self.logger.info("Fetching all workbooks …")
        endpoint = f"/sites/{self.site_id_internal}/workbooks"
        items = list(self._paginate(endpoint, "workbooks"))
        self.logger.info("Found %d workbook(s).", len(items))
        return items

    def get_workbook_connections(self, workbook_id: str) -> List[Dict[str, Any]]:
        """Return connection details for a single workbook.

        Args:
            workbook_id: LUID of the workbook.

        Returns:
            List of connection dicts.
        """
        url = f"{self._base}/sites/{self.site_id_internal}/workbooks/{workbook_id}/connections"
        self.logger.debug("Fetching connections for workbook %s", workbook_id)
        data = self._request("GET", url)
        conns = data.get("connections", {}).get("connection", [])
        if isinstance(conns, dict):
            conns = [conns]
        return conns

    # ------------------------------------------------------------------
    # Phase 2 – update connections
    # ------------------------------------------------------------------

    def update_datasource_connection(
        self,
        datasource_id: str,
        connection_id: str,
        server_address: Optional[str] = None,
        server_port: Optional[str] = None,
        database_name: Optional[str] = None,
        db_username: Optional[str] = None,
        db_password: Optional[str] = None,
        embed_password: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Update a single connection on a published datasource (Phase 2).

        Only the fields that are not None are included in the request body,
        so callers only need to pass what they want changed.

        Args:
            datasource_id:  LUID of the datasource.
            connection_id:  LUID of the connection to update.
            server_address: New server hostname/IP (optional).
            server_port:    New server port as string (optional).
            database_name:  New database name (optional).
            db_username:    New database username (optional).
            db_password:    New database password (optional).
            embed_password: Whether to embed the password (optional).

        Returns:
            Updated connection dict returned by the API.
        """
        url = f"{self._base}/sites/{self.site_id_internal}/datasources/{datasource_id}/connections/{connection_id}"

        connection_body: Dict[str, Any] = {}
        if server_address is not None:
            connection_body["serverAddress"] = server_address
        if server_port is not None:
            connection_body["serverPort"] = server_port
        if database_name is not None:
            connection_body["dbName"] = database_name
        if db_username is not None:
            connection_body["userName"] = db_username
        if db_password is not None:
            connection_body["password"] = db_password
        if embed_password is not None:
            connection_body["embedPassword"] = embed_password

        body = {"connection": connection_body}
        self.logger.debug("PUT %s  body=%s", url, json.dumps(body))
        return self._request("PUT", url, json=body)


# ---------------------------------------------------------------------------
# Inventory logic
# ---------------------------------------------------------------------------

def _extract_owner(asset: Dict[str, Any]) -> str:
    """Extract owner display name from an asset dict."""
    owner = asset.get("owner", {})
    return owner.get("name", "") or owner.get("id", "unknown")


def _extract_project(asset: Dict[str, Any]) -> str:
    """Extract project name from an asset dict."""
    return asset.get("project", {}).get("name", "")


def _extract_updated(asset: Dict[str, Any]) -> str:
    """Extract last-updated timestamp from an asset dict."""
    return asset.get("updatedAt", asset.get("createdAt", ""))


def collect_connections(
    client: TableauClient,
    type_filter: str,
    logger: logging.Logger,
) -> List[ConnectionRecord]:
    """Query all datasources and workbooks and collect matching connections.

    Args:
        client:      Authenticated TableauClient.
        type_filter: Lowercase connection type string; empty = no filter.
        logger:      Logger instance.

    Returns:
        List of ConnectionRecord objects matching the filter.
    """
    records: List[ConnectionRecord] = []

    # ---- Published datasources ----
    datasources = client.get_all_datasources()
    for ds in datasources:
        ds_id = ds.get("id", "")
        ds_name = ds.get("name", "")
        project = _extract_project(ds)
        owner = _extract_owner(ds)
        updated = _extract_updated(ds)

        try:
            connections = client.get_datasource_connections(ds_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not fetch connections for datasource '%s' (%s): %s", ds_name, ds_id, exc)
            continue

        for conn in connections:
            conn_type = (conn.get("type") or conn.get("connectionType") or "").lower()
            if type_filter and conn_type != type_filter:
                continue

            records.append(ConnectionRecord(
                connection_id=conn.get("id", ""),
                connection_type=conn_type,
                server_address=conn.get("serverAddress", ""),
                server_port=str(conn.get("serverPort", "")),
                database_name=conn.get("dbName", ""),
                db_username=conn.get("userName", ""),
                password_embedded=conn.get("embedPassword", False),
                asset_type="datasource",
                asset_id=ds_id,
                asset_name=ds_name,
                project_name=project,
                owner_name=owner,
                last_updated=updated,
            ))

    # ---- Workbook embedded connections ----
    workbooks = client.get_all_workbooks()
    for wb in workbooks:
        wb_id = wb.get("id", "")
        wb_name = wb.get("name", "")
        project = _extract_project(wb)
        owner = _extract_owner(wb)
        updated = _extract_updated(wb)

        try:
            connections = client.get_workbook_connections(wb_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not fetch connections for workbook '%s' (%s): %s", wb_name, wb_id, exc)
            continue

        for conn in connections:
            conn_type = (conn.get("type") or conn.get("connectionType") or "").lower()
            if type_filter and conn_type != type_filter:
                continue

            # Workbook connections may reference a datasource inside
            ds_ref = conn.get("datasource", {})
            records.append(ConnectionRecord(
                connection_id=conn.get("id", ""),
                connection_type=conn_type,
                server_address=conn.get("serverAddress", ""),
                server_port=str(conn.get("serverPort", "")),
                database_name=conn.get("dbName", ""),
                db_username=conn.get("userName", ""),
                password_embedded=conn.get("embedPassword", False),
                asset_type="workbook_embedded",
                asset_id=ds_ref.get("id", wb_id),
                asset_name=ds_ref.get("name", wb_name),
                project_name=project,
                owner_name=owner,
                last_updated=updated,
                workbook_id=wb_id,
                workbook_name=wb_name,
            ))

    logger.info("Total matching connections found: %d", len(records))
    return records


# ---------------------------------------------------------------------------
# Phase 2 – update connections from manifest
# ---------------------------------------------------------------------------

def run_update(client: TableauClient, manifest_path: str, logger: logging.Logger) -> None:
    """Apply connection changes defined in a YAML manifest file.

    Manifest format (connections_update.yaml):
    ::

        updates:
          - datasource_id: "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
            connection_id:  "yyyyyyyy-yyyy-yyyy-yyyy-yyyyyyyyyyyy"
            # Fields to change (omit fields you do not want to change):
            server_address: "new-db-host.company.com"
            server_port: "5432"
            database_name: "new_db"
            db_username: "svc_tableau"
            db_password: "s3cr3t"        # optional
            embed_password: true

    Args:
        client:        Authenticated TableauClient.
        manifest_path: Path to the update manifest YAML.
        logger:        Logger instance.
    """
    path = Path(manifest_path)
    if not path.exists():
        sys.exit(f"[ERROR] Update manifest not found: {manifest_path}")

    with path.open("r", encoding="utf-8") as fh:
        manifest = yaml.safe_load(fh)

    updates: List[Dict[str, Any]] = manifest.get("updates", [])
    if not updates:
        logger.warning("No updates defined in manifest. Nothing to do.")
        return

    logger.info("Processing %d connection update(s) …", len(updates))
    success = 0
    failed = 0

    for i, entry in enumerate(updates, start=1):
        ds_id = entry.get("datasource_id", "")
        conn_id = entry.get("connection_id", "")
        if not ds_id or not conn_id:
            logger.error("Entry %d is missing datasource_id or connection_id – skipping.", i)
            failed += 1
            continue

        logger.info(
            "Updating connection %d/%d  datasource=%s  connection=%s",
            i, len(updates), ds_id, conn_id,
        )
        try:
            client.update_datasource_connection(
                datasource_id=ds_id,
                connection_id=conn_id,
                server_address=entry.get("server_address"),
                server_port=str(entry["server_port"]) if "server_port" in entry else None,
                database_name=entry.get("database_name"),
                db_username=entry.get("db_username"),
                db_password=entry.get("db_password"),
                embed_password=entry.get("embed_password"),
            )
            logger.info("  -> Success")
            success += 1
        except Exception as exc:  # noqa: BLE001
            logger.error("  -> Failed: %s", exc)
            failed += 1

    logger.info("Update summary: %d succeeded, %d failed.", success, failed)


# ---------------------------------------------------------------------------
# CSV export
# ---------------------------------------------------------------------------

def export_csv(records: List[ConnectionRecord], csv_path: str, logger: logging.Logger) -> None:
    """Write connection records to a CSV file.

    Args:
        records:  List of ConnectionRecord objects.
        csv_path: Output file path.
        logger:   Logger instance.
    """
    if not csv_path:
        return

    path = Path(csv_path)
    with path.open("w", newline="", encoding="utf-8") as fh:
        if not records:
            fh.write("No records found.\n")
            return

        writer = csv.DictWriter(fh, fieldnames=list(asdict(records[0]).keys()))
        writer.writeheader()
        writer.writerows(asdict(r) for r in records)

    logger.info("CSV report written to: %s", csv_path)


# ---------------------------------------------------------------------------
# HTML report
# ---------------------------------------------------------------------------

_HTML_TEMPLATE = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Tableau Connection Inventory</title>
<style>
  /* ---- Base ---- */
  *, *::before, *::after {{ box-sizing: border-box; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif;
         margin: 0; padding: 0; background: #f5f6fa; color: #2d3436; font-size: 14px; }}
  h1 {{ margin: 0; font-size: 1.6rem; font-weight: 700; }}
  h2 {{ font-size: 1.1rem; font-weight: 600; margin: 0 0 .75rem; }}

  /* ---- Header ---- */
  .header {{ background: linear-gradient(135deg, #005f99 0%, #0093d0 100%);
             color: #fff; padding: 1.5rem 2rem; display: flex;
             align-items: center; gap: 1rem; }}
  .header svg {{ flex-shrink: 0; }}
  .header-meta {{ margin-top: .25rem; font-size: .82rem; opacity: .85; }}

  /* ---- Layout ---- */
  .content {{ padding: 1.5rem 2rem; max-width: 1600px; margin: 0 auto; }}

  /* ---- Summary cards ---- */
  .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
            gap: 1rem; margin-bottom: 1.5rem; }}
  .card {{ background: #fff; border-radius: 8px; padding: 1rem 1.25rem;
           box-shadow: 0 1px 4px rgba(0,0,0,.1); border-left: 4px solid #0093d0; }}
  .card-value {{ font-size: 2rem; font-weight: 700; color: #005f99; line-height: 1; }}
  .card-label {{ font-size: .8rem; color: #636e72; margin-top: .25rem; }}

  /* ---- Breakdown section ---- */
  .breakdown {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
                gap: 1rem; margin-bottom: 1.5rem; }}
  .breakdown-box {{ background: #fff; border-radius: 8px; padding: 1rem 1.25rem;
                    box-shadow: 0 1px 4px rgba(0,0,0,.1); }}
  .breakdown-table {{ width: 100%; border-collapse: collapse; font-size: .82rem; }}
  .breakdown-table th {{ background: #f0f3f8; text-align: left; padding: .4rem .6rem;
                         border-bottom: 2px solid #dfe6e9; color: #636e72; }}
  .breakdown-table td {{ padding: .35rem .6rem; border-bottom: 1px solid #f0f3f8; }}
  .breakdown-table tr:last-child td {{ border-bottom: none; }}
  .badge {{ display: inline-block; padding: .15rem .5rem; border-radius: 12px;
            font-size: .75rem; font-weight: 600; background: #e8f4fd; color: #005f99; }}

  /* ---- Controls ---- */
  .controls {{ display: flex; gap: .75rem; flex-wrap: wrap; align-items: center;
               margin-bottom: .75rem; }}
  .controls input {{ padding: .45rem .75rem; border: 1px solid #b2bec3; border-radius: 6px;
                     font-size: .85rem; width: 260px; outline: none; }}
  .controls input:focus {{ border-color: #0093d0; box-shadow: 0 0 0 2px rgba(0,147,208,.15); }}
  .controls select {{ padding: .45rem .6rem; border: 1px solid #b2bec3; border-radius: 6px;
                      font-size: .85rem; background: #fff; cursor: pointer; }}
  .controls label {{ font-size: .82rem; color: #636e72; }}
  .btn {{ padding: .45rem 1rem; border: 1px solid #b2bec3; border-radius: 6px;
          font-size: .82rem; background: #fff; cursor: pointer; color: #2d3436; }}
  .btn:hover {{ background: #f0f3f8; }}

  /* ---- Main table ---- */
  .table-wrap {{ background: #fff; border-radius: 8px; box-shadow: 0 1px 4px rgba(0,0,0,.1);
                 overflow-x: auto; }}
  table {{ width: 100%; border-collapse: collapse; font-size: .82rem; }}
  thead th {{ background: #f0f3f8; padding: .55rem .75rem; text-align: left;
              border-bottom: 2px solid #dfe6e9; white-space: nowrap;
              cursor: pointer; user-select: none; color: #636e72; font-weight: 600; }}
  thead th::after {{ content: " ⇅"; opacity: .4; font-size: .7rem; }}
  thead th.asc::after {{ content: " ↑"; opacity: 1; }}
  thead th.desc::after {{ content: " ↓"; opacity: 1; }}
  tbody tr {{ border-bottom: 1px solid #f0f3f8; }}
  tbody tr:hover {{ background: #f7fbff; }}
  tbody td {{ padding: .5rem .75rem; vertical-align: top; }}
  .tag {{ display: inline-block; padding: .1rem .4rem; border-radius: 4px;
          font-size: .7rem; font-weight: 600; text-transform: uppercase; letter-spacing: .03em; }}
  .tag-ds {{ background: #d5f5e3; color: #1e8449; }}
  .tag-wb {{ background: #fdebd0; color: #935116; }}
  .pw-yes {{ color: #27ae60; font-weight: 600; }}
  .pw-no  {{ color: #e74c3c; font-weight: 600; }}
  .no-data {{ text-align: center; padding: 2rem; color: #b2bec3; font-size: .9rem; }}

  /* ---- Footer ---- */
  .footer {{ text-align: center; font-size: .78rem; color: #b2bec3; padding: 1.5rem; }}

  @media print {{
    .controls, .btn {{ display: none; }}
    body {{ background: #fff; }}
    .table-wrap {{ box-shadow: none; }}
  }}
</style>
</head>
<body>

<!-- ===== Header ===== -->
<div class="header">
  <svg width="40" height="40" viewBox="0 0 40 40" fill="none" xmlns="http://www.w3.org/2000/svg">
    <rect width="40" height="40" rx="8" fill="rgba(255,255,255,.15)"/>
    <rect x="18" y="6" width="4" height="28" rx="2" fill="#fff"/>
    <rect x="6" y="14" width="28" height="4" rx="2" fill="#fff"/>
    <rect x="12" y="10" width="4" height="20" rx="2" fill="rgba(255,255,255,.6)"/>
    <rect x="24" y="10" width="4" height="20" rx="2" fill="rgba(255,255,255,.6)"/>
    <rect x="6" y="22" width="28" height="4" rx="2" fill="rgba(255,255,255,.6)"/>
  </svg>
  <div>
    <h1>Tableau Connection Inventory</h1>
    <div class="header-meta">
      Server: <strong>{server_url}</strong> &nbsp;|&nbsp;
      Site: <strong>{site_id}</strong> &nbsp;|&nbsp;
      Filter: <strong>{connection_type}</strong> &nbsp;|&nbsp;
      Generated: <strong>{generated_at}</strong>
    </div>
  </div>
</div>

<!-- ===== Content ===== -->
<div class="content">

  <!-- Summary cards -->
  <div class="cards">
    <div class="card">
      <div class="card-value">{total_connections}</div>
      <div class="card-label">Total Connections</div>
    </div>
    <div class="card">
      <div class="card-value">{unique_servers}</div>
      <div class="card-label">Unique Servers</div>
    </div>
    <div class="card">
      <div class="card-value">{unique_databases}</div>
      <div class="card-label">Unique Databases</div>
    </div>
    <div class="card">
      <div class="card-value">{ds_count}</div>
      <div class="card-label">Published Datasources</div>
    </div>
    <div class="card">
      <div class="card-value">{wb_count}</div>
      <div class="card-label">Workbook Connections</div>
    </div>
    <div class="card">
      <div class="card-value">{pw_embedded}</div>
      <div class="card-label">Passwords Embedded</div>
    </div>
  </div>

  <!-- Breakdown tables -->
  <div class="breakdown">
    <div class="breakdown-box">
      <h2>By Server Address</h2>
      <table class="breakdown-table">
        <thead><tr><th>Server</th><th>Count</th></tr></thead>
        <tbody>{server_breakdown_rows}</tbody>
      </table>
    </div>
    <div class="breakdown-box">
      <h2>By Database</h2>
      <table class="breakdown-table">
        <thead><tr><th>Database</th><th>Count</th></tr></thead>
        <tbody>{db_breakdown_rows}</tbody>
      </table>
    </div>
    <div class="breakdown-box">
      <h2>By Project</h2>
      <table class="breakdown-table">
        <thead><tr><th>Project</th><th>Count</th></tr></thead>
        <tbody>{project_breakdown_rows}</tbody>
      </table>
    </div>
  </div>

  <!-- Controls -->
  <div class="controls">
    <label>Search:</label>
    <input type="text" id="searchInput" placeholder="Filter any column …" oninput="filterTable()">
    <label>Group by:</label>
    <select id="groupBy" onchange="applyGrouping()">
      <option value="">— None —</option>
      <option value="server_address">Server</option>
      <option value="database_name">Database</option>
      <option value="project_name">Project</option>
      <option value="asset_type">Type</option>
    </select>
    <button class="btn" onclick="exportCSV()">Export CSV</button>
    <button class="btn" onclick="window.print()">Print</button>
    <span id="rowCount" style="font-size:.8rem;color:#636e72;margin-left:auto;"></span>
  </div>

  <!-- Main table -->
  <div class="table-wrap">
    <table id="mainTable">
      <thead>
        <tr>
          <th onclick="sortTable(0)">Type</th>
          <th onclick="sortTable(1)">Asset Name</th>
          <th onclick="sortTable(2)">Workbook</th>
          <th onclick="sortTable(3)">Project</th>
          <th onclick="sortTable(4)">Owner</th>
          <th onclick="sortTable(5)">Conn Type</th>
          <th onclick="sortTable(6)">Server Address</th>
          <th onclick="sortTable(7)">Port</th>
          <th onclick="sortTable(8)">Database</th>
          <th onclick="sortTable(9)">DB User</th>
          <th onclick="sortTable(10)">PW Embedded</th>
          <th onclick="sortTable(11)">Last Updated</th>
          <th>Connection ID</th>
        </tr>
      </thead>
      <tbody id="tableBody">
        {table_rows}
      </tbody>
    </table>
  </div>

</div><!-- /.content -->

<div class="footer">
  Tableau Connection Inventory &bull; Generated {generated_at}
</div>

<script>
/* ---- Raw data for CSV export ---- */
const RAW_DATA = {raw_json};

/* ---- Sort ---- */
let sortCol = -1, sortAsc = true;
function sortTable(col) {{
  const ths = document.querySelectorAll('#mainTable thead th');
  ths.forEach((th, i) => th.classList.remove('asc','desc'));
  if (sortCol === col) sortAsc = !sortAsc; else {{ sortCol = col; sortAsc = true; }}
  ths[col].classList.add(sortAsc ? 'asc' : 'desc');

  const tbody = document.getElementById('tableBody');
  const rows = Array.from(tbody.querySelectorAll('tr[data-row]'));
  rows.sort((a, b) => {{
    const av = a.cells[col]?.textContent.trim() ?? '';
    const bv = b.cells[col]?.textContent.trim() ?? '';
    return sortAsc ? av.localeCompare(bv) : bv.localeCompare(av);
  }});
  rows.forEach(r => tbody.appendChild(r));
  updateCount();
}}

/* ---- Search filter ---- */
function filterTable() {{
  const q = document.getElementById('searchInput').value.toLowerCase();
  const rows = document.querySelectorAll('#tableBody tr[data-row]');
  rows.forEach(r => {{
    r.style.display = r.textContent.toLowerCase().includes(q) ? '' : 'none';
  }});
  updateCount();
}}

/* ---- Group-by ---- */
function applyGrouping() {{
  const field = document.getElementById('groupBy').value;
  const tbody  = document.getElementById('tableBody');
  // Remove old group headers
  tbody.querySelectorAll('tr.group-header').forEach(r => r.remove());
  if (!field) return;

  const rows = Array.from(tbody.querySelectorAll('tr[data-row]'));
  const colMap = {{
    server_address: 6,
    database_name: 8,
    project_name: 3,
    asset_type: 0,
  }};
  const col = colMap[field];
  rows.sort((a,b) => {{
    const av = a.cells[col]?.textContent.trim() ?? '';
    const bv = b.cells[col]?.textContent.trim() ?? '';
    return av.localeCompare(bv);
  }});
  let lastVal = null;
  rows.forEach(r => {{
    const val = r.cells[col]?.textContent.trim() ?? '';
    if (val !== lastVal) {{
      const gh = document.createElement('tr');
      gh.className = 'group-header';
      gh.innerHTML = `<td colspan="13" style="background:#e8f4fd;font-weight:700;
        padding:.4rem .75rem;color:#005f99;font-size:.8rem;letter-spacing:.04em;">
        ${{field.replace('_',' ').toUpperCase()}}: ${{val}}</td>`;
      tbody.appendChild(gh);
      lastVal = val;
    }}
    tbody.appendChild(r);
  }});
  updateCount();
}}

/* ---- Row counter ---- */
function updateCount() {{
  const total   = document.querySelectorAll('#tableBody tr[data-row]').length;
  const visible = Array.from(document.querySelectorAll('#tableBody tr[data-row]'))
                       .filter(r => r.style.display !== 'none').length;
  document.getElementById('rowCount').textContent =
    total === visible ? `${{total}} connection(s)` : `Showing ${{visible}} of ${{total}}`;
}}

/* ---- CSV export ---- */
function exportCSV() {{
  const headers = Object.keys(RAW_DATA[0] || {{}});
  const lines = [headers.join(',')];
  RAW_DATA.forEach(row => {{
    lines.push(headers.map(h => JSON.stringify(String(row[h] ?? ''))).join(','));
  }});
  const blob = new Blob([lines.join('\\n')], {{type:'text/csv'}});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'tableau_connections.csv';
  a.click();
}}

/* ---- Init ---- */
updateCount();
</script>
</body>
</html>
"""


def _breakdown_rows(records: List[ConnectionRecord], key: str) -> str:
    """Build HTML table rows for a breakdown section.

    Args:
        records: List of ConnectionRecord objects.
        key:     Attribute name on ConnectionRecord to group by.

    Returns:
        HTML string of <tr> elements.
    """
    counts: Dict[str, int] = {}
    for r in records:
        val = getattr(r, key, "") or "(empty)"
        counts[val] = counts.get(val, 0) + 1

    rows = sorted(counts.items(), key=lambda x: -x[1])
    parts = []
    for val, cnt in rows:
        parts.append(
            f'<tr><td>{_esc(val)}</td>'
            f'<td><span class="badge">{cnt}</span></td></tr>'
        )
    return "".join(parts) or '<tr><td colspan="2" class="no-data">No data</td></tr>'


def _esc(text: str) -> str:
    """HTML-escape a string."""
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _table_rows(records: List[ConnectionRecord]) -> str:
    """Build HTML table rows for the main inventory table.

    Args:
        records: List of ConnectionRecord objects.

    Returns:
        HTML string of <tr> elements.
    """
    if not records:
        return '<tr><td colspan="13" class="no-data">No connections found matching the filter.</td></tr>'

    parts = []
    for i, r in enumerate(records):
        asset_tag = (
            '<span class="tag tag-ds">datasource</span>'
            if r.asset_type == "datasource"
            else '<span class="tag tag-wb">workbook</span>'
        )
        pw_cell = (
            '<span class="pw-yes">Yes</span>'
            if r.password_embedded
            else '<span class="pw-no">No</span>'
        )
        parts.append(
            f'<tr data-row="{i}">'
            f"<td>{asset_tag}</td>"
            f"<td>{_esc(r.asset_name)}</td>"
            f"<td>{_esc(r.workbook_name)}</td>"
            f"<td>{_esc(r.project_name)}</td>"
            f"<td>{_esc(r.owner_name)}</td>"
            f"<td>{_esc(r.connection_type)}</td>"
            f"<td>{_esc(r.server_address)}</td>"
            f"<td>{_esc(r.server_port)}</td>"
            f"<td>{_esc(r.database_name)}</td>"
            f"<td>{_esc(r.db_username)}</td>"
            f"<td>{pw_cell}</td>"
            f"<td>{_esc(r.last_updated)}</td>"
            f"<td><code style='font-size:.7rem'>{_esc(r.connection_id)}</code></td>"
            f"</tr>"
        )
    return "".join(parts)


def generate_html(
    records: List[ConnectionRecord],
    config: Config,
    logger: logging.Logger,
) -> None:
    """Render and write the HTML inventory report.

    Args:
        records: List of ConnectionRecord objects.
        config:  Loaded Config (for metadata in the report header).
        logger:  Logger instance.
    """
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    servers = {r.server_address for r in records if r.server_address}
    databases = {r.database_name for r in records if r.database_name}
    ds_count = sum(1 for r in records if r.asset_type == "datasource")
    wb_count = sum(1 for r in records if r.asset_type == "workbook_embedded")
    pw_embedded = sum(1 for r in records if r.password_embedded)

    raw_json = json.dumps([asdict(r) for r in records], ensure_ascii=False)

    html = _HTML_TEMPLATE.format(
        server_url=_esc(config.server_url),
        site_id=_esc(config.site_id or "(default)"),
        connection_type=_esc(config.connection_type_filter or "all"),
        generated_at=generated_at,
        total_connections=len(records),
        unique_servers=len(servers),
        unique_databases=len(databases),
        ds_count=ds_count,
        wb_count=wb_count,
        pw_embedded=pw_embedded,
        server_breakdown_rows=_breakdown_rows(records, "server_address"),
        db_breakdown_rows=_breakdown_rows(records, "database_name"),
        project_breakdown_rows=_breakdown_rows(records, "project_name"),
        table_rows=_table_rows(records),
        raw_json=raw_json,
    )

    path = Path(config.html_file)
    path.write_text(html, encoding="utf-8")
    logger.info("HTML report written to: %s", path.resolve())


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    """Parse command-line arguments.

    Returns:
        Parsed namespace.
    """
    parser = argparse.ArgumentParser(
        description="Tableau Connection Inventory – discover and report on database connections.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--config", "-c",
        default="config.yaml",
        metavar="PATH",
        help="Path to config.yaml (default: config.yaml)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Test API connectivity only; do not generate report.",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable DEBUG logging to console.",
    )
    parser.add_argument(
        "--update-connections",
        metavar="MANIFEST",
        help="Phase 2: Path to a YAML manifest of connection updates to apply.",
    )
    return parser.parse_args()


def main() -> None:
    """Entry point – orchestrate inventory or update run."""
    args = parse_args()
    config = load_config(args.config)
    logger = setup_logging(config.log_level, config.log_file, args.verbose)

    logger.info("=" * 60)
    logger.info("Tableau Connection Inventory starting")
    logger.info("Config: %s | Dry-run: %s | Verbose: %s", args.config, args.dry_run, args.verbose)
    logger.info("=" * 60)

    client = TableauClient(config, logger)

    try:
        client.sign_in()

        if args.dry_run:
            logger.info("[DRY-RUN] Authentication successful. Skipping data collection.")
            logger.info("[DRY-RUN] Done.")
            return

        if args.update_connections:
            run_update(client, args.update_connections, logger)
        else:
            records = collect_connections(client, config.connection_type_filter, logger)
            generate_html(records, config, logger)
            export_csv(records, config.csv_file, logger)
            logger.info("Inventory complete.")

    finally:
        client.sign_out()


if __name__ == "__main__":
    main()
