"""
utilities/config_loader.py
==========================
Parses settings.yaml into strongly-typed dataclasses.

Design decisions:
- Dataclasses over raw dicts: IDE autocomplete + runtime type safety
- Validation at load time: fail fast before any SQL connection is attempted
- Singleton pattern: config loaded once, referenced everywhere
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

import yaml


# =============================================================================
# TYPED CONFIGURATION DATACLASSES
# =============================================================================

@dataclass
class FrameworkConfig:
    name: str
    version: str
    timezone: str
    report_retention_days: int
    parallel_workers: int
    query_timeout_seconds: int
    connection_timeout_seconds: int
    connection_retries: int
    retry_delay_seconds: int


@dataclass
class BackupThreshold:
    full_backup_max_age_hours: int


@dataclass
class DiskThreshold:
    green_min_free_pct: float
    amber_min_free_pct: float


@dataclass
class CheckdbThreshold:
    green_max_age_days: int
    amber_max_age_days: int


@dataclass
class LogShippingThreshold:
    green_max_lag_minutes: int
    amber_max_lag_minutes: int


@dataclass
class AgThreshold:
    green_max_lag_minutes: int
    amber_max_lag_minutes: int
    green_max_redo_queue_mb: int
    amber_max_redo_queue_mb: int


@dataclass
class Thresholds:
    backup: BackupThreshold
    disk: DiskThreshold
    checkdb: CheckdbThreshold
    log_shipping: LogShippingThreshold
    ag: AgThreshold


@dataclass
class ServerConfig:
    name: str
    host: str
    port: int
    instance: str
    server_type: str          # standalone | log_shipping | ag_primary | ag_secondary
    environment: str          # PROD | UAT | DEV | DR
    auth: str                 # windows | sql
    username: str
    password: str
    enabled: bool
    ag_name: str = ""
    tags: List[str] = field(default_factory=list)

    @property
    def connection_string_host(self) -> str:
        """Return host\\instance or just host for default instances."""
        if self.instance:
            return f"{self.host}\\{self.instance}"
        return self.host

    @property
    def is_ag_member(self) -> bool:
        return self.server_type in ("ag_primary", "ag_secondary")

    @property
    def is_log_shipping(self) -> bool:
        return self.server_type == "log_shipping"

    @property
    def display_label(self) -> str:
        """Human-readable label for dashboard display."""
        env_badge = f"[{self.environment}]"
        return f"{self.name} {env_badge}"


@dataclass
class LoggingConfig:
    level: str
    log_to_file: bool
    log_to_console: bool
    max_log_size_mb: int
    backup_log_count: int


@dataclass
class ReportConfig:
    output_base_dir: str
    management_filename: str
    dba_filename: str
    embed_css: bool
    company_name: str
    logo_text: str


@dataclass
class AppConfig:
    framework: FrameworkConfig
    thresholds: Thresholds
    servers: List[ServerConfig]
    logging: LoggingConfig
    reports: ReportConfig

    @property
    def enabled_servers(self) -> List[ServerConfig]:
        """Return only servers marked enabled=true in config."""
        return [s for s in self.servers if s.enabled]

    @property
    def prod_servers(self) -> List[ServerConfig]:
        return [s for s in self.enabled_servers if s.environment == "PROD"]

    def get_server(self, name: str) -> Optional[ServerConfig]:
        """Lookup server by name."""
        return next((s for s in self.servers if s.name == name), None)


# =============================================================================
# LOADER
# =============================================================================

class ConfigLoader:
    """
    Loads and validates settings.yaml.

    Usage:
        config = ConfigLoader.load()
        for server in config.enabled_servers:
            ...
    """

    _instance: Optional[AppConfig] = None

    @classmethod
    def load(cls, config_path: Optional[Path] = None) -> AppConfig:
        """
        Load config from YAML file. Returns cached instance on subsequent calls.

        Args:
            config_path: Override path to settings.yaml. Defaults to
                         <project_root>/config/settings.yaml
        """
        if cls._instance is not None:
            return cls._instance

        if config_path is None:
            # Resolve relative to this file's location: utilities/ → project root
            project_root = Path(__file__).parent.parent
            config_path = project_root / "config" / "settings.yaml"

        if not config_path.exists():
            raise FileNotFoundError(
                f"Configuration file not found: {config_path}\n"
                "Ensure config/settings.yaml exists in the project root."
            )

        with open(config_path, "r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh)

        cls._instance = cls._parse(raw)
        cls._validate(cls._instance)
        return cls._instance

    @classmethod
    def reload(cls, config_path: Optional[Path] = None) -> AppConfig:
        """Force reload of configuration (clears cache)."""
        cls._instance = None
        return cls.load(config_path)

    @staticmethod
    def _parse(raw: dict) -> AppConfig:
        """Map raw YAML dict → typed dataclass tree."""
        fw = raw["framework"]
        th = raw["thresholds"]
        lg = raw["logging"]
        rp = raw["reports"]

        framework = FrameworkConfig(
            name=fw["name"],
            version=fw["version"],
            timezone=fw["timezone"],
            report_retention_days=fw["report_retention_days"],
            parallel_workers=fw["parallel_workers"],
            query_timeout_seconds=fw["query_timeout_seconds"],
            connection_timeout_seconds=fw["connection_timeout_seconds"],
            connection_retries=fw["connection_retries"],
            retry_delay_seconds=fw["retry_delay_seconds"],
        )

        thresholds = Thresholds(
            backup=BackupThreshold(**th["backup"]),
            disk=DiskThreshold(**th["disk"]),
            checkdb=CheckdbThreshold(**th["checkdb"]),
            log_shipping=LogShippingThreshold(**th["log_shipping"]),
            ag=AgThreshold(**th["ag"]),
        )

        servers = [
            ServerConfig(
                name=s["name"],
                host=s["host"],
                port=int(s.get("port", 1433)),
                instance=s.get("instance", ""),
                server_type=s["server_type"],
                environment=s["environment"],
                auth=s.get("auth", "windows"),
                username=s.get("username", ""),
                password=s.get("password", ""),
                enabled=bool(s.get("enabled", True)),
                ag_name=s.get("ag_name", ""),
                tags=s.get("tags", []),
            )
            for s in raw.get("servers", [])
        ]

        logging_cfg = LoggingConfig(
            level=lg["level"],
            log_to_file=lg["log_to_file"],
            log_to_console=lg["log_to_console"],
            max_log_size_mb=lg["max_log_size_mb"],
            backup_log_count=lg["backup_log_count"],
        )

        report_cfg = ReportConfig(
            output_base_dir=rp["output_base_dir"],
            management_filename=rp["management_filename"],
            dba_filename=rp["dba_filename"],
            embed_css=rp["embed_css"],
            company_name=rp["company_name"],
            logo_text=rp["logo_text"],
        )

        return AppConfig(
            framework=framework,
            thresholds=thresholds,
            servers=servers,
            logging=logging_cfg,
            reports=report_cfg,
        )

    @staticmethod
    def _validate(config: AppConfig) -> None:
        """
        Validate config semantics at load time.
        Raises ValueError with actionable message on first problem found.
        """
        # Threshold ordering sanity
        disk = config.thresholds.disk
        if not (disk.green_min_free_pct > disk.amber_min_free_pct > 0):
            raise ValueError(
                "Disk thresholds must satisfy: green > amber > 0. "
                f"Got green={disk.green_min_free_pct}, amber={disk.amber_min_free_pct}"
            )

        ls = config.thresholds.log_shipping
        if not (ls.green_max_lag_minutes < ls.amber_max_lag_minutes):
            raise ValueError(
                "Log shipping thresholds must satisfy: green < amber. "
                f"Got green={ls.green_max_lag_minutes}, amber={ls.amber_max_lag_minutes}"
            )

        ag = config.thresholds.ag
        if not (ag.green_max_lag_minutes < ag.amber_max_lag_minutes):
            raise ValueError(
                "AG thresholds must satisfy: green < amber. "
                f"Got green={ag.green_max_lag_minutes}, amber={ag.amber_max_lag_minutes}"
            )

        # SQL auth requires credentials
        for server in config.servers:
            if server.auth == "sql" and server.enabled:
                if not server.username or not server.password:
                    raise ValueError(
                        f"Server '{server.name}' uses SQL auth but "
                        "username/password are empty in config."
                    )

        # Valid server types
        valid_types = {"standalone", "log_shipping", "ag_primary", "ag_secondary"}
        for server in config.servers:
            if server.server_type not in valid_types:
                raise ValueError(
                    f"Server '{server.name}' has invalid server_type "
                    f"'{server.server_type}'. Valid: {valid_types}"
                )

        # Warn (don't fail) if no servers enabled
        if not config.enabled_servers:
            import warnings
            warnings.warn("No enabled servers found in configuration.", stacklevel=2)
