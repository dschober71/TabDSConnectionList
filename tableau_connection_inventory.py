#!/usr/bin/env python3
"""
tableau_connection_inventory.py
================================
Inventories database connections across all published data sources and workbooks
on a Tableau Server or Tableau Cloud site, then produces an HTML (and optional CSV)
report.

Phase 2 (bulk replace) replaces connection strings on all matching published
datasources using a safe, interactive flow:
  1. Backup (JSON snapshot + .tdsx download)
  2. Bold warning with safety checklist
  3. Test replacement on ONE user-specified datasource
  4. Two-step confirmation before applying to all

Usage examples
--------------
# Dry-run – verify connectivity only
python tableau_connection_inventory.py --config config.yaml --dry-run

# Full inventory report
python tableau_connection_inventory.py --config config.yaml

# Full inventory with verbose/debug logging
python tableau_connection_inventory.py --config config.yaml --verbose

# Phase 2 – bulk replace connection strings (replace.enabled must be true in config)
python tableau_connection_inventory.py --config config.yaml --replace

# Phase 2 with backup-mode override: JSON only (no .tdsx download)
python tableau_connection_inventory.py --config config.yaml --replace --backup-mode json

# Phase 2 with backup-mode override: JSON + .tdsx file download
python tableau_connection_inventory.py --config config.yaml --replace --backup-mode full

# Phase 2 legacy manifest-based update
python tableau_connection_inventory.py --config config.yaml --update-connections connections_update.yaml

# Phase 2 with Document API dbName update (experimental – requires tableaudocumentapi)
# Set replace.use_document_api: true in config.yaml and install requirements-docapi.txt first.
# This is an additional pass that runs after the REST API replacement.
python tableau_connection_inventory.py --config config.yaml --replace
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
import time
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import requests
import yaml

# ---------------------------------------------------------------------------
# Optional dependency: Tableau Document API
# ---------------------------------------------------------------------------
# tableaudocumentapi is an unofficial, unsupported library.
# It is only imported when replace.use_document_api is true in config.yaml.
# Install via:  pip install -r requirements-docapi.txt
# ---------------------------------------------------------------------------
try:
    import tableaudocumentapi  # noqa: F401  (availability check only)
    _DOCAPI_AVAILABLE = True
except ImportError:
    _DOCAPI_AVAILABLE = False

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

    # Direct Tableau UI URLs from the REST API (webpageUrl field)
    # These use the numeric vizportalId and are ready-to-use – do not reconstruct from LUID.
    webpage_url: str = ""           # URL for the datasource page
    workbook_webpage_url: str = ""  # URL for the parent workbook page (workbook_embedded only)


@dataclass
class ReplaceRule:
    """New connection values to apply during a bulk replace."""
    new_server_address: str = ""
    new_server_port: str = ""
    new_database_name: str = ""
    new_db_username: str = ""
    new_db_password: str = ""   # empty = do not change password
    embed_password: Optional[bool] = None


@dataclass
class Config:
    """Typed configuration loaded from config.yaml."""
    # --- Tableau connection ---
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
    # --- Filter ---
    connection_type_filter: str
    # --- Output ---
    html_file: str
    csv_file: str
    log_file: str
    log_level: str
    # --- Replace ---
    replace_enabled: bool
    replace_rules: Dict[str, ReplaceRule]   # keyed by connection_type, e.g. "saphana"
    # --- Document API (experimental, opt-in) ---
    use_document_api: bool   # If True, update dbName via Document API after REST API replace
    # --- Backup ---
    backup_enabled: bool
    backup_dir: str
    backup_download_tdsx: bool
    backup_json_snapshot: bool


# ---------------------------------------------------------------------------
# Configuration loading
# ---------------------------------------------------------------------------

def _parse_replace_rule(raw_rule: Dict[str, Any]) -> ReplaceRule:
    """Parse a single replace rule dict into a ReplaceRule dataclass."""
    embed = raw_rule.get("embed_password")
    return ReplaceRule(
        new_server_address=str(raw_rule.get("new_server_address", "")),
        new_server_port=str(raw_rule.get("new_server_port", "")),
        new_database_name=str(raw_rule.get("new_database_name", "")),
        new_db_username=str(raw_rule.get("new_db_username", "")),
        new_db_password=str(raw_rule.get("new_db_password", "")),
        embed_password=bool(embed) if embed is not None else None,
    )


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

    tab  = raw.get("tableau", {})
    filt = raw.get("filter", {})
    out  = raw.get("output", {})
    rep  = raw.get("replace", {})
    bak  = raw.get("backup", {})

    server_url = tab.get("server_url", "").rstrip("/")
    if not server_url:
        sys.exit("[ERROR] tableau.server_url must be set in config.yaml")

    # Parse per-connection-type replace rules (any key that is a dict)
    replace_rules: Dict[str, ReplaceRule] = {}
    for key, val in rep.items():
        if isinstance(val, dict):
            replace_rules[key.lower()] = _parse_replace_rule(val)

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
        replace_enabled=bool(rep.get("enabled", False)),
        replace_rules=replace_rules,
        use_document_api=bool(rep.get("use_document_api", False)),
        backup_enabled=bool(bak.get("enabled", True)),
        backup_dir=str(bak.get("backup_dir", "./tableau_backup")),
        backup_download_tdsx=bool(bak.get("download_tdsx", True)),
        backup_json_snapshot=bool(bak.get("json_snapshot", True)),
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
        stream: bool = False,
        **kwargs: Any,
    ) -> Any:
        """Send an HTTP request with retry / back-off logic.

        Args:
            method:        HTTP verb (GET, POST, PUT, …).
            url:           Full URL to request.
            authenticated: Whether the auth token header is expected.
            stream:        If True, return the raw Response object (for downloads).
            **kwargs:      Extra arguments forwarded to requests.request().

        Returns:
            Parsed JSON dict, or raw Response when stream=True.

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
                    stream=stream,
                    **kwargs,
                )

                if resp.status_code == 429:
                    wait = cfg.retry_backoff_seconds * attempt
                    self.logger.warning(
                        "Rate-limited (429). Waiting %ds before retry %d/%d …",
                        wait, attempt, cfg.max_retries,
                    )
                    time.sleep(wait)
                    continue

                if resp.status_code == 401:
                    sys.exit(f"[ERROR] Authentication failed (401). Check credentials. URL: {url}")

                if not resp.ok:
                    # Log the full API error body before raising so failures are diagnosable
                    try:
                        err_body = resp.json()
                        err_detail = err_body.get("error", {}).get("detail", "")
                        err_code   = err_body.get("error", {}).get("code", "")
                        self.logger.debug(
                            "API error %d on %s %s – code=%s detail=%s",
                            resp.status_code, method, url, err_code, err_detail,
                        )
                    except Exception:  # noqa: BLE001
                        self.logger.debug("API error %d on %s %s (non-JSON body)", resp.status_code, method, url)

                resp.raise_for_status()

                if stream:
                    return resp

                if resp.status_code == 204 or not resp.content:
                    return {}

                return resp.json()

            except requests.exceptions.ConnectionError as exc:
                wait = cfg.retry_backoff_seconds * attempt
                self.logger.warning(
                    "Connection error (attempt %d/%d): %s. Retrying in %ds …",
                    attempt, cfg.max_retries, exc, wait,
                )
                time.sleep(wait)

            except requests.exceptions.Timeout:
                self.logger.warning(
                    "Request timed out (attempt %d/%d). Retrying …",
                    attempt, cfg.max_retries,
                )
                time.sleep(cfg.retry_backoff_seconds)

        sys.exit(f"[ERROR] All {cfg.max_retries} attempts failed for {method} {url}")

    # ------------------------------------------------------------------
    # Pagination helper
    # ------------------------------------------------------------------

    def _paginate(
        self,
        endpoint: str,
        collection_key: str,
        extra_params: Optional[Dict[str, str]] = None,
        page_size_override: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Yield items from a paginated Tableau REST endpoint.

        Args:
            endpoint:           API path relative to the base URL (starts with /).
            collection_key:     Top-level JSON key holding the list of items.
            extra_params:       Optional additional query parameters merged into every request.
            page_size_override: Override the default PAGE_SIZE for this request.
                                Useful when the server silently omits fields at larger page sizes.

        Yields:
            Individual item dicts.
        """
        page_size = page_size_override if page_size_override else self.PAGE_SIZE
        page = 1
        while True:
            url = f"{self._base}{endpoint}"
            params: Dict[str, Any] = {"pageSize": page_size, "pageNumber": page}
            if extra_params:
                params.update(extra_params)
            self.logger.debug("GET %s (page %d)", url, page)
            data = self._request("GET", url, params=params)

            items = data.get(collection_key, {})
            inner_key = list(items.keys())[0] if items else None
            if not inner_key:
                break
            batch = items[inner_key]
            if isinstance(batch, dict):
                batch = [batch]
            if not batch:
                break

            yield from batch

            pagination    = data.get("pagination", {})
            total         = int(pagination.get("totalAvailable", 0))
            page_number   = int(pagination.get("pageNumber", page))
            resp_page_size = int(pagination.get("pageSize", page_size))
            if page_number * resp_page_size >= total:
                break
            page += 1

    # ------------------------------------------------------------------
    # Datasource queries
    # ------------------------------------------------------------------

    # Tableau Cloud silently drops webpageUrl from datasource responses when pageSize >= ~35.
    # Using a smaller page size for the fields=_all_ request ensures webpageUrl is returned.
    _DS_FIELDS_PAGE_SIZE = 25

    def get_all_datasources(self) -> List[Dict[str, Any]]:
        """Return all published datasources on the site.

        Requests ``fields=_all_`` so that the ``webpageUrl`` field (which contains
        the correct Tableau UI URL with the numeric vizportalId) is included in the
        response. Without this parameter, ``webpageUrl`` is omitted by the API.

        Note: Tableau Cloud silently drops ``webpageUrl`` when ``pageSize`` is above ~30
        even with ``fields=_all_``. A reduced page size is used here to work around this.
        """
        self.logger.info("Fetching all published datasources …")
        endpoint = f"/sites/{self.site_id_internal}/datasources"
        items = list(self._paginate(
            endpoint,
            "datasources",
            extra_params={"fields": "_all_"},
            page_size_override=self._DS_FIELDS_PAGE_SIZE,
        ))
        self.logger.info("Found %d published datasource(s).", len(items))
        return items

    def get_datasource_metadata(self, datasource_id: str) -> Dict[str, Any]:
        """Return metadata for a single published datasource.

        Args:
            datasource_id: LUID of the datasource.

        Returns:
            Datasource dict (may include ``project``, ``name``, ``webpageUrl``, etc.).
        """
        url = f"{self._base}/sites/{self.site_id_internal}/datasources/{datasource_id}"
        self.logger.debug("Fetching metadata for datasource %s", datasource_id)
        data = self._request("GET", url)
        return data.get("datasource", {})

    def get_datasource_connections(self, datasource_id: str) -> List[Dict[str, Any]]:
        """Return connection details for a single published datasource."""
        url = f"{self._base}/sites/{self.site_id_internal}/datasources/{datasource_id}/connections"
        self.logger.debug("Fetching connections for datasource %s", datasource_id)
        data = self._request("GET", url)
        conns = data.get("connections", {}).get("connection", [])
        if isinstance(conns, dict):
            conns = [conns]
        return conns

    def download_datasource(self, datasource_id: str, dest_path: Path) -> int:
        """Download a published datasource as a .tdsx file.

        Args:
            datasource_id: LUID of the datasource to download.
            dest_path:     Local file path to save the download to.

        Returns:
            Number of bytes written.
        """
        url = f"{self._base}/sites/{self.site_id_internal}/datasources/{datasource_id}/content"
        self.logger.debug("Downloading datasource %s -> %s", datasource_id, dest_path)
        resp = self._request("GET", url, stream=True)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        bytes_written = 0
        with dest_path.open("wb") as fh:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    fh.write(chunk)
                    bytes_written += len(chunk)
        return bytes_written

    # ------------------------------------------------------------------
    # Document API – dbName update (experimental, opt-in)
    # ------------------------------------------------------------------

    def publish_datasource(
        self,
        datasource_id: str,
        tdsx_path: Path,
        project_id: str,
        datasource_name: str,
    ) -> Dict[str, Any]:
        """Re-publish a modified .tdsx file to overwrite an existing datasource.

        Uses the Tableau REST API ``PUT /datasources/{id}`` (overwrite mode)
        rather than creating a new datasource.

        Args:
            datasource_id:   LUID of the existing datasource to overwrite.
            tdsx_path:       Local path to the modified .tdsx file to upload.
            project_id:      LUID of the project the datasource lives in.
            datasource_name: Display name of the datasource.

        Returns:
            Parsed JSON response from the API.

        Raises:
            requests.HTTPError: On API errors.
        """
        url = (
            f"{self._base}/sites/{self.site_id_internal}"
            f"/datasources/{datasource_id}?overwrite=true"
        )

        xml_payload = (
            f'<tsRequest>'
            f'<datasource name="{datasource_name}">'
            f'<project id="{project_id}"/>'
            f'</datasource>'
            f'</tsRequest>'
        )

        with tdsx_path.open("rb") as tdsx_fh:
            files = {
                "request_payload": (None, xml_payload, "text/xml"),
                "file": (tdsx_path.name, tdsx_fh, "application/octet-stream"),
            }
            # Multipart upload – let requests set Content-Type with boundary.
            # Remove the JSON Content-Type header for this call only.
            old_ct = self.session.headers.pop("Content-Type", None)
            try:
                resp = self.session.put(
                    url,
                    files=files,
                    timeout=max(self.config.request_timeout * 4, 120),
                )
            finally:
                if old_ct is not None:
                    self.session.headers["Content-Type"] = old_ct

        if not resp.ok:
            try:
                err_body = resp.json()
                err_detail = err_body.get("error", {}).get("detail", "")
                err_code   = err_body.get("error", {}).get("code", "")
                self.logger.debug(
                    "Publish error %d – code=%s detail=%s", resp.status_code, err_code, err_detail
                )
            except Exception:  # noqa: BLE001
                pass
            resp.raise_for_status()

        if resp.status_code == 204 or not resp.content:
            return {}
        return resp.json()

    def update_database_name_via_document_api(
        self,
        datasource_id: str,
        datasource_name: str,
        project_id: str,
        new_database_name: str,
        work_dir: Path,
        logger: logging.Logger,
    ) -> bool:
        """Update the database name inside a datasource file using the Document API.

        This is an experimental workaround for the Tableau REST API limitation
        that prevents updating ``dbName`` via the connection endpoint. The flow is:

        1. Download the current ``.tdsx`` file from Tableau.
        2. Parse the XML inside the ``.tdsx`` using ``tableaudocumentapi``.
        3. Set the new database name on every connection found in the file.
        4. Save the modified ``.tdsx`` to a temporary path.
        5. Re-publish the modified ``.tdsx`` to Tableau (overwrite).

        .. warning::
            Re-publishing a datasource is more disruptive than a simple
            connection update. It may briefly make the datasource unavailable
            and could reset associated permissions or subscriptions in some
            Tableau configurations. Test on a non-production environment first.

        .. note::
            ``tableaudocumentapi`` is an unofficial, unsupported library.
            It must be installed separately via ``requirements-docapi.txt``.
            This method raises ``ImportError`` if it is not installed.

        Args:
            datasource_id:    LUID of the datasource to update.
            datasource_name:  Display name (used for the publish XML payload).
            project_id:       LUID of the project the datasource belongs to.
            new_database_name: The new database name to write into the file.
            work_dir:         Local directory used for temporary files.
            logger:           Logger instance.

        Returns:
            True if the operation succeeded; False on any error.
        """
        if not _DOCAPI_AVAILABLE:
            raise ImportError(
                "tableaudocumentapi is not installed. "
                "Run:  pip install -r requirements-docapi.txt"
            )

        # Import here (not at module level) so the rest of the tool works
        # even when the library is not installed.
        from tableaudocumentapi import Datasource as TDSDatasource  # noqa: PLC0415

        safe_name = "".join(c if c.isalnum() or c in "-_." else "_" for c in datasource_name)
        original_path = work_dir / f"{safe_name}_{datasource_id[:8]}_original.tdsx"
        modified_path = work_dir / f"{safe_name}_{datasource_id[:8]}_modified.tdsx"

        # --- Step 1: Download ---
        logger.debug("DocAPI: downloading datasource %s …", datasource_id)
        try:
            size = self.download_datasource(datasource_id, original_path)
            logger.debug("DocAPI: downloaded %.1f KB → %s", size / 1024, original_path)
        except Exception as exc:  # noqa: BLE001
            logger.error("DocAPI: failed to download datasource '%s': %s", datasource_name, exc)
            return False

        # --- Step 2 & 3: Parse and update dbName ---
        logger.debug("DocAPI: parsing %s …", original_path)
        try:
            tds = TDSDatasource.from_file(str(original_path))
            updated_count = 0
            for conn in tds.connections:
                old_db = getattr(conn, "dbname", "(none)")
                conn.dbname = new_database_name
                logger.debug(
                    "DocAPI:   connection dbname: '%s' → '%s'", old_db, new_database_name
                )
                updated_count += 1

            if updated_count == 0:
                logger.warning(
                    "DocAPI: no connections found in '%s' – nothing to update.", datasource_name
                )
                return False

        except Exception as exc:  # noqa: BLE001
            logger.error(
                "DocAPI: failed to parse/modify '%s': %s", datasource_name, exc
            )
            return False

        # --- Step 4: Save modified .tdsx ---
        logger.debug("DocAPI: saving modified file → %s", modified_path)
        try:
            tds.save_as(str(modified_path))
        except Exception as exc:  # noqa: BLE001
            logger.error("DocAPI: failed to save modified file: %s", exc)
            return False

        # --- Step 5: Re-publish ---
        logger.debug("DocAPI: re-publishing to Tableau …")
        try:
            self.publish_datasource(
                datasource_id=datasource_id,
                tdsx_path=modified_path,
                project_id=project_id,
                datasource_name=datasource_name,
            )
            logger.info(
                "DocAPI: successfully updated dbName to '%s' on '%s'",
                new_database_name, datasource_name,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "DocAPI: failed to re-publish '%s': %s", datasource_name, exc
            )
            return False

    # ------------------------------------------------------------------
    # Workbook queries
    # ------------------------------------------------------------------

    def get_all_workbooks(self) -> List[Dict[str, Any]]:
        """Return all workbooks on the site."""
        self.logger.info("Fetching all workbooks …")
        endpoint = f"/sites/{self.site_id_internal}/workbooks"
        items = list(self._paginate(endpoint, "workbooks"))
        self.logger.info("Found %d workbook(s).", len(items))
        return items

    def get_workbook_connections(self, workbook_id: str) -> List[Dict[str, Any]]:
        """Return connection details for a single workbook."""
        url = f"{self._base}/sites/{self.site_id_internal}/workbooks/{workbook_id}/connections"
        self.logger.debug("Fetching connections for workbook %s", workbook_id)
        data = self._request("GET", url)
        conns = data.get("connections", {}).get("connection", [])
        if isinstance(conns, dict):
            conns = [conns]
        return conns

    # ------------------------------------------------------------------
    # Connection update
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
        """Update a single connection on a published datasource.

        Only the fields that are not None are included in the request body.
        Works for all supported connection types (SAP HANA, PostgreSQL, etc.).

        Args:
            datasource_id:  LUID of the datasource.
            connection_id:  LUID of the connection to update.
            server_address: New server hostname/IP (optional).
            server_port:    New server port as string (optional).
            database_name:  New database/schema name (optional).
            db_username:    New database username (optional).
            db_password:    New database password (optional).
            embed_password: Whether to embed the password (optional).

        Returns:
            Updated connection dict returned by the API.
        """
        url = (
            f"{self._base}/sites/{self.site_id_internal}"
            f"/datasources/{datasource_id}/connections/{connection_id}"
        )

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
    owner = asset.get("owner", {})
    return owner.get("name", "") or owner.get("id", "unknown")


def _extract_project(asset: Dict[str, Any]) -> str:
    return asset.get("project", {}).get("name", "")


def _extract_updated(asset: Dict[str, Any]) -> str:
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
        ds_id          = ds.get("id", "")
        ds_name        = ds.get("name", "")
        ds_webpage_url = ds.get("webpageUrl", "")
        project        = _extract_project(ds)
        owner          = _extract_owner(ds)
        updated        = _extract_updated(ds)

        try:
            connections = client.get_datasource_connections(ds_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not fetch connections for datasource '%s' (%s): %s",
                ds_name, ds_id, exc,
            )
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
                webpage_url=ds_webpage_url,
            ))

    # ---- Workbook embedded connections ----
    workbooks = client.get_all_workbooks()
    for wb in workbooks:
        wb_id          = wb.get("id", "")
        wb_name        = wb.get("name", "")
        wb_webpage_url = wb.get("webpageUrl", "")
        project        = _extract_project(wb)
        owner          = _extract_owner(wb)
        updated        = _extract_updated(wb)

        try:
            connections = client.get_workbook_connections(wb_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not fetch connections for workbook '%s' (%s): %s",
                wb_name, wb_id, exc,
            )
            continue

        for conn in connections:
            conn_type = (conn.get("type") or conn.get("connectionType") or "").lower()
            if type_filter and conn_type != type_filter:
                continue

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
                workbook_webpage_url=wb_webpage_url,
            ))

    logger.info("Total matching connections found: %d", len(records))
    return records


# ---------------------------------------------------------------------------
# Legacy manifest-based update (--update-connections)
# ---------------------------------------------------------------------------

_UUID_RE = __import__("re").compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    __import__("re").IGNORECASE,
)

_MANIFEST_KNOWN_KEYS = frozenset({
    "datasource_id", "connection_id",
    "server_address", "server_port", "database_name",
    "db_username", "db_password", "embed_password",
})

_MANIFEST_UPDATABLE_KEYS = frozenset({
    "server_address", "server_port", "database_name",
    "db_username", "db_password", "embed_password",
})


def _validate_manifest(updates: List[Dict[str, Any]], logger: logging.Logger) -> bool:
    """Validate all entries in a connections_update.yaml manifest.

    Checks performed per entry:
    - ``datasource_id`` and ``connection_id`` are present and look like UUIDs.
    - At least one updatable field (server_address, server_port, …) is supplied.
    - No unknown keys are present (warns but does not abort).
    - ``server_port`` is numeric when supplied.
    - ``embed_password`` is boolean when supplied.

    Args:
        updates: List of update-entry dicts from the manifest.
        logger:  Logger instance.

    Returns:
        True if all entries pass validation; False if any hard error was found.
    """
    ok = True
    for i, entry in enumerate(updates, start=1):
        prefix = f"Manifest entry {i}"

        # --- Required ID fields ---
        ds_id   = str(entry.get("datasource_id", "")).strip()
        conn_id = str(entry.get("connection_id",  "")).strip()

        if not ds_id:
            logger.error("%s: 'datasource_id' is missing.", prefix)
            ok = False
        elif not _UUID_RE.match(ds_id):
            logger.error(
                "%s: 'datasource_id' does not look like a UUID: %s", prefix, ds_id
            )
            ok = False

        if not conn_id:
            logger.error("%s: 'connection_id' is missing.", prefix)
            ok = False
        elif not _UUID_RE.match(conn_id):
            logger.error(
                "%s: 'connection_id' does not look like a UUID: %s", prefix, conn_id
            )
            ok = False

        # --- At least one change field must be present ---
        present_updatable = _MANIFEST_UPDATABLE_KEYS.intersection(entry.keys())
        if not present_updatable:
            logger.error(
                "%s: No updatable fields found. "
                "Supply at least one of: %s",
                prefix, ", ".join(sorted(_MANIFEST_UPDATABLE_KEYS)),
            )
            ok = False

        # --- Unknown keys ---
        unknown = set(entry.keys()) - _MANIFEST_KNOWN_KEYS
        if unknown:
            logger.warning(
                "%s: Unknown key(s) will be ignored: %s",
                prefix, ", ".join(sorted(unknown)),
            )

        # --- Type checks ---
        if "server_port" in entry:
            try:
                int(entry["server_port"])
            except (TypeError, ValueError):
                logger.error(
                    "%s: 'server_port' must be a number, got: %r",
                    prefix, entry["server_port"],
                )
                ok = False

        if "embed_password" in entry and not isinstance(entry["embed_password"], bool):
            logger.error(
                "%s: 'embed_password' must be true or false, got: %r",
                prefix, entry["embed_password"],
            )
            ok = False

    return ok


def run_update(client: TableauClient, manifest_path: str, logger: logging.Logger) -> None:
    """Apply connection changes defined in a YAML manifest file (legacy mode).

    Manifest format (connections_update.yaml)::

        updates:
          - datasource_id: "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
            connection_id:  "yyyyyyyy-yyyy-yyyy-yyyy-yyyyyyyyyyyy"
            server_address: "new-db-host.company.com"
            server_port: "5432"
            database_name: "new_db"
            db_username: "svc_tableau"
            db_password: "s3cr3t"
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
        try:
            manifest = yaml.safe_load(fh)
        except yaml.YAMLError as exc:
            sys.exit(f"[ERROR] Failed to parse manifest YAML: {exc}")

    if not isinstance(manifest, dict):
        sys.exit("[ERROR] Manifest file must be a YAML mapping with an 'updates' key.")

    updates: List[Dict[str, Any]] = manifest.get("updates", [])
    if not updates:
        logger.warning("No updates defined in manifest. Nothing to do.")
        return

    if not isinstance(updates, list):
        sys.exit("[ERROR] 'updates' in manifest must be a list of entries.")

    logger.info("Validating manifest (%d entries) …", len(updates))
    if not _validate_manifest(updates, logger):
        sys.exit(
            "[ERROR] Manifest validation failed. "
            "Fix the errors listed above and re-run."
        )
    logger.info("Manifest validation passed.")

    logger.info("Processing %d connection update(s) …", len(updates))
    success = 0
    failed  = 0

    for i, entry in enumerate(updates, start=1):
        ds_id   = entry.get("datasource_id", "")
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
# Backup routine
# ---------------------------------------------------------------------------

def run_backup(
    client: TableauClient,
    records: List[ConnectionRecord],
    config: Config,
    logger: logging.Logger,
) -> Path:
    """Create a timestamped backup of all matching datasources before replacing.

    Saves:
    - A JSON snapshot of all connection metadata (pre-change state)
    - A .tdsx file for each unique published datasource (if enabled)

    Only published datasources (asset_type == "datasource") can be downloaded.
    Workbook-embedded connections are captured in the JSON snapshot only.

    Args:
        client:  Authenticated TableauClient.
        records: List of ConnectionRecord objects to back up.
        config:  Loaded Config.
        logger:  Logger instance.

    Returns:
        Path to the backup folder that was created.
    """
    timestamp  = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = Path(config.backup_dir) / timestamp
    backup_dir.mkdir(parents=True, exist_ok=True)
    logger.info("Backup folder: %s", backup_dir.resolve())

    # ---- JSON snapshot ----
    if config.backup_json_snapshot:
        snapshot_path = backup_dir / "connections_snapshot.json"
        snapshot = {
            "generated_at": datetime.now().isoformat(),
            "server_url": config.server_url,
            "site_id": config.site_id,
            "connection_type_filter": config.connection_type_filter,
            "records": [asdict(r) for r in records],
        }
        snapshot_path.write_text(
            json.dumps(snapshot, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        logger.info("JSON snapshot saved: %s (%d records)", snapshot_path, len(records))

    # ---- .tdsx downloads ----
    if config.backup_download_tdsx:
        # De-duplicate: only download each published datasource once
        seen: set = set()
        ds_records = [r for r in records if r.asset_type == "datasource" and r.asset_id not in seen and not seen.add(r.asset_id)]  # type: ignore[func-returns-value]

        logger.info("Downloading %d datasource file(s) …", len(ds_records))
        ok = 0
        fail = 0
        for r in ds_records:
            safe_name = "".join(c if c.isalnum() or c in "-_." else "_" for c in r.asset_name)
            dest = backup_dir / f"{safe_name}_{r.asset_id[:8]}.tdsx"
            try:
                size = client.download_datasource(r.asset_id, dest)
                logger.info(
                    "  Downloaded: %s  (%.1f KB)", dest.name, size / 1024
                )
                ok += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("  Failed to download '%s': %s", r.asset_name, exc)
                fail += 1

        logger.info(
            "Datasource downloads: %d succeeded, %d failed.", ok, fail
        )

    return backup_dir


# ---------------------------------------------------------------------------
# Phase 2 – safe bulk replace
# ---------------------------------------------------------------------------

def _apply_rule_to_record(
    client: TableauClient,
    record: ConnectionRecord,
    rule: ReplaceRule,
    logger: logging.Logger,
) -> Tuple[bool, str]:
    """Apply one replace rule to one ConnectionRecord.

    Args:
        client: Authenticated TableauClient.
        record: The connection to update.
        rule:   New values to apply.
        logger: Logger instance.

    Returns:
        Tuple of (success: bool, message: str).
    """
    try:
        client.update_datasource_connection(
            datasource_id=record.asset_id,
            connection_id=record.connection_id,
            server_address=rule.new_server_address or None,
            server_port=rule.new_server_port or None,
            database_name=rule.new_database_name or None,
            db_username=rule.new_db_username or None,
            db_password=rule.new_db_password or None,
            embed_password=rule.embed_password,
        )
        return True, "OK"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def _print_bold(text: str) -> None:
    """Print text with ANSI bold formatting (falls back gracefully on Windows)."""
    try:
        print(f"\033[1m{text}\033[0m", flush=True)
    except Exception:  # noqa: BLE001
        print(text, flush=True)


def _print_warning_banner(records: List[ConnectionRecord], backup_dir: Path, config: Config) -> None:
    """Print a prominent safety warning before any replacement."""
    ds_count   = sum(1 for r in records if r.asset_type == "datasource")
    conn_type  = config.connection_type_filter.upper() or "ALL"
    rule       = config.replace_rules.get(config.connection_type_filter, ReplaceRule())

    lines = [
        "",
        "╔══════════════════════════════════════════════════════════════════════╗",
        "║                                                                      ║",
        "║   ⚠️  WARNING  –  DESTRUCTIVE BULK OPERATION                        ║",
        "║                                                                      ║",
        f"║   Connection type : {conn_type:<50}║",
        f"║   Datasources     : {ds_count:<50}║",
        "║                                                                      ║",
        "║   NEW VALUES TO BE APPLIED:                                          ║",
        f"║     Server address: {rule.new_server_address or '(unchanged)':<50}║",
        f"║     Server port   : {rule.new_server_port or '(unchanged)':<50}║",
        f"║     Database name : {rule.new_database_name or '(unchanged)':<50}║",
        f"║     DB username   : {rule.new_db_username or '(unchanged)':<50}║",
        "║                                                                      ║",
        "║   BACKUP LOCATION:                                                   ║",
        f"║     {str(backup_dir)[:68]:<68}║",
        "║                                                                      ║",
        "║   RECOMMENDATIONS BEFORE PROCEEDING:                                 ║",
        "║   [ ] Run on a TEST / DEV environment first                          ║",
        "║   [ ] Verify the backup folder contains .tdsx files                  ║",
        "║   [ ] Confirm the new server/port/database are reachable             ║",
        "║   [ ] Inform affected Tableau users of possible reconnects           ║",
        "║   [ ] Have a rollback plan ready                                     ║",
        "║                                                                      ║",
        "╚══════════════════════════════════════════════════════════════════════╝",
        "",
    ]
    for line in lines:
        _print_bold(line)


def run_replace(
    client: TableauClient,
    records: List[ConnectionRecord],
    config: Config,
    logger: logging.Logger,
) -> None:
    """Safe bulk replace of connection strings on published datasources.

    Flow:
      1. Validate that a replace rule exists for the configured connection type.
      2. Run backup (JSON snapshot + .tdsx downloads).
      3. Print bold safety warning.
      4. Interactive test: apply replacement to ONE user-specified datasource.
      5. Two-step confirmation before applying to all remaining datasources.
      6. Batch replace; print final summary.
      7. Re-run inventory and regenerate HTML report with updated values.

    NOTE: Only *published* datasources (asset_type == "datasource") can be
    updated via the REST API. Workbook-embedded connections are reported but
    cannot be changed through this endpoint – the workbook must be edited
    in Tableau Desktop.

    Args:
        client:  Authenticated TableauClient.
        records: Connection inventory (from collect_connections).
        config:  Loaded Config.
        logger:  Logger instance.
    """
    conn_type = config.connection_type_filter
    if not conn_type:
        sys.exit(
            "[ERROR] filter.connection_type must be set when using --replace. "
            "Empty filter would attempt to update ALL connection types."
        )

    rule = config.replace_rules.get(conn_type)
    if rule is None:
        sys.exit(
            f"[ERROR] No replace rule found for connection type '{conn_type}'. "
            f"Add a 'replace.{conn_type}:' section to config.yaml."
        )

    # Only published datasources are updatable
    ds_records = [r for r in records if r.asset_type == "datasource"]
    wb_records = [r for r in records if r.asset_type == "workbook_embedded"]

    if not ds_records:
        logger.warning(
            "No published datasource connections found for type '%s'. Nothing to replace.",
            conn_type,
        )
        if wb_records:
            print(
                f"\nNote: {len(wb_records)} workbook-embedded connection(s) were found but "
                "cannot be updated via the REST API. Those workbooks must be updated in "
                "Tableau Desktop.\n"
            )
        return

    if wb_records:
        print(
            f"\nNote: {len(wb_records)} workbook-embedded connection(s) will NOT be updated "
            "(REST API limitation – update those workbooks manually in Tableau Desktop).\n"
        )

    # ---- 1. Backup ----
    if config.backup_enabled:
        logger.info("Starting backup …")
        backup_dir = run_backup(client, ds_records, config, logger)
    else:
        backup_dir = Path("(backup disabled)")
        logger.warning("Backup is disabled (backup.enabled = false). Proceeding without backup.")

    # ---- 2. Warning banner ----
    _print_warning_banner(ds_records, backup_dir, config)

    # ---- 3. Test on one datasource ----
    print("=" * 72)
    print("STEP 1 OF 2  –  TEST REPLACEMENT")
    print("=" * 72)
    print("\nAvailable datasource IDs in this inventory:")
    for r in ds_records:
        print(f"  {r.asset_id}  |  {r.asset_name}  |  project: {r.project_name}")

    print(
        "\nEnter the ID of ONE datasource to test the replacement on first.\n"
        "The change will be applied to that datasource only.\n"
        "(Press Enter without typing an ID to ABORT without making any changes.)\n"
    )
    test_id = input("Test datasource ID: ").strip()

    if not test_id:
        print("\nAborted. No changes were made.")
        logger.info("User aborted at test-datasource prompt. No changes made.")
        return

    # Find the matching record(s) for the test datasource
    test_records = [r for r in ds_records if r.asset_id == test_id]
    if not test_records:
        print(f"\n[ERROR] No datasource found with ID '{test_id}' in the current inventory.")
        print("Aborted. No changes were made.")
        logger.error("Test datasource ID '%s' not found in inventory.", test_id)
        return

    print(f"\nApplying replacement to: {test_records[0].asset_name} …")
    test_success = True
    for tr in test_records:
        ok, msg = _apply_rule_to_record(client, tr, rule, logger)
        if ok:
            print(f"  ✓  Connection {tr.connection_id[:8]}… updated successfully.")
            logger.info(
                "TEST: Updated connection %s on datasource '%s'",
                tr.connection_id, tr.asset_name,
            )
        else:
            print(f"  ✗  Connection {tr.connection_id[:8]}… FAILED: {msg}")
            logger.error(
                "TEST: Failed to update connection %s on '%s': %s",
                tr.connection_id, tr.asset_name, msg,
            )
            test_success = False

    if not test_success:
        print(
            "\n[WARNING] The test replacement had errors. "
            "Review the errors above before deciding how to proceed."
        )

    print("\nPlease verify the test datasource in Tableau now.")
    print("  - Open Tableau and check the datasource connection settings.")
    print("  - Confirm the new server/port/database are correct.")
    print()
    proceed = input(
        "Did the test succeed and do you want to proceed with ALL remaining "
        f"{len(ds_records) - 1} datasource(s)? [yes/NO]: "
    ).strip().lower()

    if proceed != "yes":
        print("\nAborted after test. The test datasource was already updated.")
        print(f"You can restore it from the backup at: {backup_dir}")
        logger.info("User declined to proceed after test replacement.")
        return

    # ---- 4. Final confirmation ----
    remaining = [r for r in ds_records if r.asset_id != test_id]
    if not remaining:
        print("\nAll datasources already processed (only one datasource was in scope).")
        logger.info("Replacement complete – only one datasource was in scope.")
        _regenerate_report(client, config, logger, label="post-replacement")
        return

    print()
    print("=" * 72)
    print("STEP 2 OF 2  –  FINAL CONFIRMATION")
    print("=" * 72)
    _print_bold(
        f"\nYou are about to update {len(remaining)} more datasource(s).\n"
        "This action CANNOT be automatically undone.\n"
    )
    confirm = input(
        f'Type  CONFIRM  to apply changes to all {len(remaining)} datasource(s), '
        'or anything else to abort: '
    ).strip()

    if confirm != "CONFIRM":
        print("\nAborted. No further changes were made.")
        print(f"The test datasource was already updated. Backup at: {backup_dir}")
        logger.info("User did not type CONFIRM. Batch replace aborted.")
        return

    # ---- 5. Batch replace ----
    print(f"\nApplying replacement to {len(remaining)} datasource(s) …\n")
    logger.info("Starting batch replacement for %d datasource(s) …", len(remaining))
    success = 0
    failed  = 0

    for r in remaining:
        ok, msg = _apply_rule_to_record(client, r, rule, logger)
        if ok:
            success += 1
            print(f"  ✓  {r.asset_name}  ({r.asset_id[:8]}…)")
            logger.info("Updated '%s' (%s)", r.asset_name, r.asset_id)
        else:
            failed += 1
            print(f"  ✗  {r.asset_name}  ({r.asset_id[:8]}…)  ERROR: {msg}")
            logger.error("Failed '%s' (%s): %s", r.asset_name, r.asset_id, msg)

    # ---- 6. Summary ----
    total = len(ds_records)
    print()
    _print_bold(
        f"Replacement complete: {success + 1}/{total} succeeded "
        f"(including test), {failed} failed."
    )
    if failed:
        print(f"\n[WARNING] {failed} datasource(s) failed. Check the log for details.")
    logger.info(
        "Batch replacement done: %d succeeded (incl. test), %d failed, %d total.",
        success + 1, failed, total,
    )

    # ---- 7. Document API second pass (optional, experimental) ----
    if config.use_document_api and rule.new_database_name:
        _run_docapi_dbname_pass(
            client=client,
            records=ds_records,        # full list including test datasource
            rule=rule,
            backup_dir=backup_dir,
            logger=logger,
        )
    elif config.use_document_api and not rule.new_database_name:
        logger.info(
            "Document API pass skipped: use_document_api is true but "
            "new_database_name is empty – nothing to update."
        )

    # ---- 8. Regenerate report ----
    _regenerate_report(client, config, logger, label="post-replacement")


def _run_docapi_dbname_pass(
    client: TableauClient,
    records: List[ConnectionRecord],
    rule: ReplaceRule,
    backup_dir: Path,
    logger: logging.Logger,
) -> None:
    """Experimental second pass: update dbName inside .tdsx files via Document API.

    This runs after the REST API replacement and handles the ``dbName`` field
    that the Tableau REST API connection endpoint cannot update.

    .. warning::
        Re-publishing a datasource is more disruptive than a REST API connection
        update. It may briefly take the datasource offline and can reset
        subscriptions or permissions in some Tableau configurations.
        Always test in a non-production environment first.

    Args:
        client:     Authenticated TableauClient.
        records:    Published datasource ConnectionRecord list (all, incl. test).
        rule:       Replace rule containing new_database_name.
        backup_dir: Backup folder to use as working directory for temp files.
        logger:     Logger instance.
    """
    if not _DOCAPI_AVAILABLE:
        print(
            "\n[WARNING] Document API pass requested but tableaudocumentapi is not installed.\n"
            "Run:  pip install -r requirements-docapi.txt  and re-run with --replace.\n"
        )
        logger.warning(
            "Document API pass skipped: tableaudocumentapi not installed."
        )
        return

    # De-duplicate to one record per datasource
    seen: set = set()
    unique_ds = [
        r for r in records
        if r.asset_type == "datasource" and r.asset_id not in seen and not seen.add(r.asset_id)  # type: ignore[func-returns-value]
    ]

    print()
    print("=" * 72)
    _print_bold("DOCUMENT API PASS  –  Updating dbName inside .tdsx files")
    print("=" * 72)
    print()
    _print_bold(
        "⚠️  WARNING: This step re-publishes each datasource.\n"
        "   Re-publishing may briefly take the datasource offline and\n"
        "   can reset subscriptions or permissions in some configurations.\n"
        "   Proceed only if you have tested this in a non-production environment.\n"
    )
    print(
        f"  New database name : {rule.new_database_name}\n"
        f"  Datasources       : {len(unique_ds)}\n"
        f"  Working directory : {backup_dir}\n"
    )

    proceed = input(
        f"Proceed with Document API dbName update for {len(unique_ds)} datasource(s)? [yes/NO]: "
    ).strip().lower()

    if proceed != "yes":
        print("\nDocument API pass aborted. No dbName changes were made.")
        logger.info("User declined Document API pass.")
        return

    work_dir = backup_dir / "docapi_workfiles"
    work_dir.mkdir(parents=True, exist_ok=True)

    success = 0
    failed  = 0

    for r in unique_ds:
        # Fetch the project ID for the republish call
        try:
            meta = client.get_datasource_metadata(r.asset_id)
            project_id = meta.get("project", {}).get("id", "")
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "DocAPI: Could not fetch metadata for '%s' (%s): %s – skipping.",
                r.asset_name, r.asset_id, exc,
            )
            print(f"  ✗  {r.asset_name}  ({r.asset_id[:8]}…)  ERROR (metadata): {exc}")
            failed += 1
            continue

        if not project_id:
            logger.warning(
                "DocAPI: Could not determine project ID for '%s' – skipping.", r.asset_name
            )
            print(f"  ✗  {r.asset_name}  ({r.asset_id[:8]}…)  ERROR: project ID unknown")
            failed += 1
            continue

        ok = client.update_database_name_via_document_api(
            datasource_id=r.asset_id,
            datasource_name=r.asset_name,
            project_id=project_id,
            new_database_name=rule.new_database_name,
            work_dir=work_dir,
            logger=logger,
        )
        if ok:
            success += 1
            print(f"  ✓  {r.asset_name}  ({r.asset_id[:8]}…)  dbName → '{rule.new_database_name}'")
        else:
            failed += 1
            print(f"  ✗  {r.asset_name}  ({r.asset_id[:8]}…)  FAILED – check log for details")

    print()
    _print_bold(
        f"Document API pass complete: {success} succeeded, {failed} failed."
    )
    if failed:
        print(f"[WARNING] {failed} datasource(s) failed. Check the log and the backup at: {backup_dir}")
    logger.info(
        "Document API pass done: %d succeeded, %d failed.", success, failed
    )


def _regenerate_report(
    client: TableauClient,
    config: Config,
    logger: logging.Logger,
    label: str = "",
) -> None:
    """Re-run inventory and write a fresh HTML/CSV report.

    Args:
        client: Authenticated TableauClient.
        config: Loaded Config.
        logger: Logger instance.
        label:  Optional label suffix for the report title.
    """
    logger.info("Regenerating inventory report …")
    records = collect_connections(client, config.connection_type_filter, logger)

    # Adjust output filenames to avoid overwriting the pre-change report
    if label:
        stem_html = Path(config.html_file).stem
        stem_csv  = Path(config.csv_file).stem if config.csv_file else ""
        ts         = datetime.now().strftime("%Y%m%d_%H%M%S")
        new_config = Config(
            **{**config.__dict__,
               "html_file": str(Path(config.html_file).parent / f"{stem_html}_{label}_{ts}.html"),
               "csv_file":  str(Path(config.csv_file).parent / f"{stem_csv}_{label}_{ts}.csv") if stem_csv else ""},
        )
    else:
        new_config = config

    generate_html(records, new_config, logger)
    export_csv(records, new_config.csv_file, logger)
    logger.info("Post-replacement report complete.")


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

def _asset_url(server_url: str, site_id: str, asset_type: str, asset_id: str, workbook_id: str = "") -> str:
    """Build a Tableau UI URL for a datasource or workbook.

    Args:
        server_url:  Base server URL (no trailing slash).
        site_id:     Site content URL (empty string for default site).
        asset_type:  "datasource" or "workbook_embedded".
        asset_id:    LUID of the datasource.
        workbook_id: LUID of the workbook (for workbook_embedded rows).

    Returns:
        Full Tableau UI URL string.
    """
    if site_id:
        prefix = f"{server_url}/#/site/{site_id}"
    else:
        prefix = f"{server_url}/#"

    if asset_type == "datasource":
        return f"{prefix}/datasources/{asset_id}"
    else:
        # For workbook-embedded, link to the workbook
        wid = workbook_id or asset_id
        return f"{prefix}/workbooks/{wid}"


_HTML_TEMPLATE = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Tableau Connection Inventory</title>
<style>
  *, *::before, *::after {{ box-sizing: border-box; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif;
         margin: 0; padding: 0; background: #f5f6fa; color: #2d3436; font-size: 14px; }}
  h1 {{ margin: 0; font-size: 1.6rem; font-weight: 700; }}
  h2 {{ font-size: 1.1rem; font-weight: 600; margin: 0 0 .75rem; }}

  .header {{ background: linear-gradient(135deg, #005f99 0%, #0093d0 100%);
             color: #fff; padding: 1.5rem 2rem; display: flex;
             align-items: center; gap: 1rem; }}
  .header svg {{ flex-shrink: 0; }}
  .header-meta {{ margin-top: .25rem; font-size: .82rem; opacity: .85; }}

  .content {{ padding: 1.5rem 2rem; max-width: 1600px; margin: 0 auto; }}

  .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
            gap: 1rem; margin-bottom: 1.5rem; }}
  .card {{ background: #fff; border-radius: 8px; padding: 1rem 1.25rem;
           box-shadow: 0 1px 4px rgba(0,0,0,.1); border-left: 4px solid #0093d0; }}
  .card-value {{ font-size: 2rem; font-weight: 700; color: #005f99; line-height: 1; }}
  .card-label {{ font-size: .8rem; color: #636e72; margin-top: .25rem; }}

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
  a.asset-link {{ color: #005f99; text-decoration: none; }}
  a.asset-link:hover {{ text-decoration: underline; }}

  .footer {{ text-align: center; font-size: .78rem; color: #b2bec3; padding: 1.5rem; }}

  @media print {{
    .controls, .btn {{ display: none; }}
    body {{ background: #fff; }}
    .table-wrap {{ box-shadow: none; }}
  }}
</style>
</head>
<body>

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

<div class="content">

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

</div>

<div class="footer">
  Tableau Connection Inventory &bull; Generated {generated_at}
</div>

<script>
const RAW_DATA = {raw_json};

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

function filterTable() {{
  const q = document.getElementById('searchInput').value.toLowerCase();
  const rows = document.querySelectorAll('#tableBody tr[data-row]');
  rows.forEach(r => {{
    r.style.display = r.textContent.toLowerCase().includes(q) ? '' : 'none';
  }});
  updateCount();
}}

function applyGrouping() {{
  const field = document.getElementById('groupBy').value;
  const tbody  = document.getElementById('tableBody');
  tbody.querySelectorAll('tr.group-header').forEach(r => r.remove());
  if (!field) return;
  const rows = Array.from(tbody.querySelectorAll('tr[data-row]'));
  const colMap = {{ server_address: 6, database_name: 8, project_name: 3, asset_type: 0 }};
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
        ${{field.replace(/_/g,' ').toUpperCase()}}: ${{val}}</td>`;
      tbody.appendChild(gh);
      lastVal = val;
    }}
    tbody.appendChild(r);
  }});
  updateCount();
}}

function updateCount() {{
  const total   = document.querySelectorAll('#tableBody tr[data-row]').length;
  const visible = Array.from(document.querySelectorAll('#tableBody tr[data-row]'))
                       .filter(r => r.style.display !== 'none').length;
  document.getElementById('rowCount').textContent =
    total === visible ? `${{total}} connection(s)` : `Showing ${{visible}} of ${{total}}`;
}}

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

updateCount();
</script>
</body>
</html>
"""


def _breakdown_rows(records: List[ConnectionRecord], key: str) -> str:
    counts: Dict[str, int] = {}
    for r in records:
        val = getattr(r, key, "") or "(empty)"
        counts[val] = counts.get(val, 0) + 1
    rows = sorted(counts.items(), key=lambda x: -x[1])
    parts = [
        f'<tr><td>{_esc(val)}</td><td><span class="badge">{cnt}</span></td></tr>'
        for val, cnt in rows
    ]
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


def _table_rows(
    records: List[ConnectionRecord],
    server_url: str,
    site_id: str,
) -> str:
    """Build HTML table rows for the main inventory table with clickable asset links.

    Args:
        records:    List of ConnectionRecord objects.
        server_url: Base Tableau server URL (for building asset links).
        site_id:    Site content URL (for building asset links).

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

        # Asset name – linked to datasource/workbook page using the webpageUrl from the REST API.
        # webpageUrl contains the correct Tableau UI URL with the numeric vizportalId.
        # Falls back to a constructed URL only when webpageUrl was not returned by the API.
        if r.webpage_url:
            asset_link = f'<a class="asset-link" href="{_esc(r.webpage_url)}" target="_blank">{_esc(r.asset_name)}</a>'
        elif r.workbook_webpage_url and r.asset_type == "workbook_embedded":
            # No datasource-level URL available; link to the parent workbook instead
            asset_link = f'<a class="asset-link" href="{_esc(r.workbook_webpage_url)}" target="_blank">{_esc(r.asset_name)}</a>'
        else:
            # Last-resort fallback using LUID-based URL (may not resolve to a valid page)
            fallback_url = _asset_url(server_url, site_id, r.asset_type, r.asset_id, r.workbook_id)
            asset_link   = f'<a class="asset-link" href="{_esc(fallback_url)}" target="_blank">{_esc(r.asset_name)}</a>'

        # Workbook name – linked to workbook page (if present)
        if r.workbook_name and r.workbook_webpage_url:
            wb_cell = f'<a class="asset-link" href="{_esc(r.workbook_webpage_url)}" target="_blank">{_esc(r.workbook_name)}</a>'
        elif r.workbook_name and r.workbook_id:
            wb_url  = _asset_url(server_url, site_id, "workbook_embedded", r.asset_id, r.workbook_id)
            wb_cell = f'<a class="asset-link" href="{_esc(wb_url)}" target="_blank">{_esc(r.workbook_name)}</a>'
        else:
            wb_cell = ""

        parts.append(
            f'<tr data-row="{i}">'
            f"<td>{asset_tag}</td>"
            f"<td>{asset_link}</td>"
            f"<td>{wb_cell}</td>"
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
    servers      = {r.server_address for r in records if r.server_address}
    databases    = {r.database_name  for r in records if r.database_name}
    ds_count     = sum(1 for r in records if r.asset_type == "datasource")
    wb_count     = sum(1 for r in records if r.asset_type == "workbook_embedded")
    pw_embedded  = sum(1 for r in records if r.password_embedded)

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
        table_rows=_table_rows(records, config.server_url, config.site_id),
        raw_json=raw_json,
    )

    path = Path(config.html_file)
    path.write_text(html, encoding="utf-8")
    logger.info("HTML report written to: %s", path.resolve())


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description="Tableau Connection Inventory – discover, report on, and bulk-replace database connections.",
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
        "--replace",
        action="store_true",
        help=(
            "Phase 2: Run safe bulk replacement of connection strings. "
            "Requires replace.enabled=true in config.yaml."
        ),
    )
    parser.add_argument(
        "--update-connections",
        metavar="MANIFEST",
        help="Legacy: Path to a YAML manifest of connection updates to apply.",
    )
    parser.add_argument(
        "--backup-mode",
        choices=["json", "full"],
        default=None,
        metavar="MODE",
        help=(
            "Override backup behaviour for --replace runs: "
            "'json' = JSON metadata snapshot only; "
            "'full' = JSON snapshot + .tdsx file download for every matched datasource "
            "(default: read from backup section in config.yaml)."
        ),
    )
    return parser.parse_args()


def main() -> None:
    """Entry point – orchestrate inventory, replace, or update run."""
    args   = parse_args()
    config = load_config(args.config)
    logger = setup_logging(config.log_level, config.log_file, args.verbose)

    # Apply --backup-mode CLI override (takes precedence over config.yaml backup settings)
    if getattr(args, "backup_mode", None) == "json":
        config.backup_download_tdsx = False
        config.backup_json_snapshot  = True
    elif getattr(args, "backup_mode", None) == "full":
        config.backup_download_tdsx = True
        config.backup_json_snapshot  = True

    logger.info("=" * 60)
    logger.info("Tableau Connection Inventory starting")
    logger.info(
        "Config: %s | Dry-run: %s | Replace: %s | Verbose: %s",
        args.config, args.dry_run, args.replace, args.verbose,
    )
    if getattr(args, "backup_mode", None):
        logger.info("Backup mode override: %s", args.backup_mode)
    logger.info("=" * 60)

    if args.replace and not config.replace_enabled:
        sys.exit(
            "[ERROR] --replace flag used but replace.enabled is false in config.yaml.\n"
            "Set  replace:\n  enabled: true  to enable bulk replacement."
        )

    client = TableauClient(config, logger)

    try:
        client.sign_in()

        if args.dry_run:
            logger.info("[DRY-RUN] Authentication successful. Skipping data collection.")
            logger.info("[DRY-RUN] Done.")
            return

        if args.update_connections:
            run_update(client, args.update_connections, logger)

        elif args.replace:
            logger.info("Running inventory before replacement …")
            records = collect_connections(client, config.connection_type_filter, logger)
            generate_html(records, config, logger)
            export_csv(records, config.csv_file, logger)
            logger.info("Pre-replacement inventory report saved.")
            run_replace(client, records, config, logger)

        else:
            records = collect_connections(client, config.connection_type_filter, logger)
            generate_html(records, config, logger)
            export_csv(records, config.csv_file, logger)
            logger.info("Inventory complete.")

    finally:
        client.sign_out()


if __name__ == "__main__":
    main()
