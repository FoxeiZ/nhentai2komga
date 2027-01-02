import os
from pathlib import Path
from typing import Any

from dotenv import find_dotenv, load_dotenv

from .utils.singleton import Singleton


class ConfigSingleton(Singleton):
    """A singleton class for managing configuration values from environment variables
    and command-line arguments.
    """

    _instance: "ConfigSingleton | None" = None

    @classmethod
    def get_instance(cls) -> "ConfigSingleton":
        """Get the singleton instance of the ConfigSingleton class."""
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self) -> None:
        if self._instance is not None:
            import warnings  # noqa: PLC0415

            warnings.warn(
                "ConfigSingleton instance already exists. Use get_instance() to access it. "
                "Making a new instance is probably not what you want.",
                UserWarning,
                stacklevel=2,
            )

        self._config: dict[str, Any] = {}
        self._load_from_env()

    def _load_from_env(self) -> None:
        """Load configuration from environment variables (if not already set by args)."""
        env_vars: dict[str, Any] = {
            "ADDR": "0.0.0.0:5000",
            "LOG_LEVEL": "INFO",
            "LOG_FUNCTION_CALL": False,
            "GALLERY_PATH": "galleries",
            "CACHE_MAX_ITEMS": 500,
            "CACHE_MAX_MEMORY_MB": 100,
            "CACHE_TTL_SECONDS": 3600,
            "CACHE_MAX_ITEM_SIZE_MB": 10,
            "METADATA_CACHE_TTL": 86400,
            "DOH_FAIL_OPEN": False,
            "MAINTENANCE_ENABLED": False,
            "CACHE_PRUNE_INTERVAL_SECONDS": 86400,
            "METADATA_REFRESH_INTERVAL_SECONDS": 86400,
            "METADATA_REFRESH_BATCH_LIMIT": 10,
            "METADATA_REFRESH_MAX_AGE_SECONDS": 604800,
            "NHENTAI_API_RPS": 3.0,
            "NHENTAI_API_BURST": 3,
            "NHENTAI_CDN_RPS": 6.0,
            "NHENTAI_CDN_BURST": 6,
            "RATE_LIMIT_TIMEOUT_SECONDS": 30.0,
            "HTTP_RETRY_ATTEMPTS": 4,
            "HTTP_RETRY_MAX_WAIT_SECONDS": 30.0,
            "CDN_IMAGE_TOTAL_TIMEOUT_SECONDS": 90.0,
            "DOWNLOAD_MAX_WORKERS": 5,
            "DOWNLOAD_MAX_IMAGE_WORKERS": 10,
            "DOWNLOAD_MAX_QUEUE_SIZE": 100,
            "API_KEY": None,
            "AUTH_ENABLED": False,
            "KOMGA_INTERNAL_URL": None,
            "KOMGA_PUBLIC_URL": None,
            "KOMGA_API_KEY": None,
            "KOMGA_CACHE_TTL_SECONDS": 3600,
        }

        load_dotenv()
        load_dotenv(find_dotenv(".env.local"))

        for key, default in env_vars.items():
            if key not in self._config:
                env_value = os.environ.get(key)
                if env_value is not None:
                    if isinstance(default, bool):
                        self._config[key] = env_value.lower() in ("1", "true", "yes")
                    elif isinstance(default, int):
                        try:
                            self._config[key] = int(env_value)
                        except ValueError:
                            self._config[key] = default
                    elif isinstance(default, float):
                        try:
                            self._config[key] = float(env_value)
                        except ValueError:
                            self._config[key] = default
                    else:
                        self._config[key] = env_value
                elif default is not None:
                    self._config[key] = default

    def get(self, key: str, default: Any = None) -> Any:
        """Get a configuration value by key."""
        return self._config.get(key, default)

    def set(self, key: str, value: Any) -> None:
        """Set a configuration value."""
        self._config[key] = value

    @property
    def gallery_path(self) -> str:
        """Get the gallery path."""
        return self._config.get("GALLERY_PATH", "galleries")

    @property
    def cache_path(self) -> str:
        """Get the cache path."""
        return str(Path(self.gallery_path) / ".cache")

    @property
    def database_path(self) -> str:
        """Get the database path."""
        return str(Path(self.gallery_path) / "nhentai2komga.db")

    @property
    def debug(self) -> bool:
        """Get the debug mode."""
        return self.log_level == "DEBUG"

    @property
    def log_level(self) -> str:
        """Get the logging level."""
        return self._config.get("LOG_LEVEL", "INFO")

    @property
    def log_function_call(self) -> bool:
        """Get the log function call setting."""
        return self._config.get("LOG_FUNCTION_CALL", False)

    @property
    def addr(self) -> str:
        """Get the address to bind the server to."""
        return self._config.get("ADDR", "0.0.0.0:5000")

    @staticmethod
    def _parse_addr(addr: str) -> tuple[str, int]:
        cleaned = addr.strip()
        if cleaned.startswith("["):
            host_end = cleaned.find("]")
            if host_end == -1:
                raise ValueError(f"invalid bracketed address: {addr!r}")
            host = cleaned[1:host_end]
            rest = cleaned[host_end + 1 :]
            if rest.startswith(":"):
                return host, int(rest[1:])
            return host, 5000
        if cleaned.count(":") == 1:
            host, port_str = cleaned.rsplit(":", maxsplit=1)
            return host, int(port_str)
        return cleaned, 5000

    @property
    def host(self) -> str:
        """Get the host to bind the server to."""
        return self._parse_addr(self.addr)[0]

    @property
    def port(self) -> int:
        """Get the port to bind the server to."""
        return self._parse_addr(self.addr)[1]

    @property
    def cache_max_items(self) -> int:
        """Get the maximum number of items in resource cache."""
        return self._config.get("CACHE_MAX_ITEMS", 500)

    @property
    def cache_max_memory_mb(self) -> int:
        """Get the maximum memory usage in MB for resource cache."""
        return self._config.get("CACHE_MAX_MEMORY_MB", 100)

    @property
    def cache_ttl_seconds(self) -> int:
        """Get the cache time-to-live in seconds."""
        return self._config.get("CACHE_TTL_SECONDS", 3600)

    @property
    def cache_max_item_size_mb(self) -> int:
        """Get the maximum size in MB for a single cached item."""
        return self._config.get("CACHE_MAX_ITEM_SIZE_MB", 10)

    @property
    def metadata_cache_ttl(self) -> int:
        """Get the metadata cache time-to-live in seconds."""
        val = self._config.get("METADATA_CACHE_TTL", 86400)
        try:
            return int(val)
        except ValueError:
            return 86400

    @property
    def doh_fail_open(self) -> bool:
        """whether DoH resolution failures fall back to system DNS"""
        return bool(self._config.get("DOH_FAIL_OPEN", False))

    @property
    def maintenance_enabled(self) -> bool:
        """whether background cache pruning and batch metadata refresh run automatically"""
        return bool(self._config.get("MAINTENANCE_ENABLED", False))

    @property
    def cache_prune_interval_seconds(self) -> int:
        return max(60, int(self._config.get("CACHE_PRUNE_INTERVAL_SECONDS", 86400)))

    @property
    def metadata_refresh_interval_seconds(self) -> int:
        return max(60, int(self._config.get("METADATA_REFRESH_INTERVAL_SECONDS", 86400)))

    @property
    def metadata_refresh_batch_limit(self) -> int:
        return max(1, min(100, int(self._config.get("METADATA_REFRESH_BATCH_LIMIT", 10))))

    @property
    def metadata_refresh_max_age_seconds(self) -> int:
        return max(0, int(self._config.get("METADATA_REFRESH_MAX_AGE_SECONDS", 604800)))

    @property
    def nhentai_api_rps(self) -> float:
        return max(0.5, float(self._config.get("NHENTAI_API_RPS", 3.0)))

    @property
    def nhentai_api_burst(self) -> int:
        return max(1, int(self._config.get("NHENTAI_API_BURST", 3)))

    @property
    def nhentai_cdn_rps(self) -> float:
        return max(0.5, float(self._config.get("NHENTAI_CDN_RPS", 6.0)))

    @property
    def nhentai_cdn_burst(self) -> int:
        return max(1, int(self._config.get("NHENTAI_CDN_BURST", 6)))

    @property
    def rate_limit_timeout_seconds(self) -> float:
        return max(1.0, float(self._config.get("RATE_LIMIT_TIMEOUT_SECONDS", 30.0)))

    @property
    def http_retry_attempts(self) -> int:
        return max(1, min(10, int(self._config.get("HTTP_RETRY_ATTEMPTS", 4))))

    @property
    def http_retry_max_wait_seconds(self) -> float:
        return max(1.0, float(self._config.get("HTTP_RETRY_MAX_WAIT_SECONDS", 30.0)))

    @property
    def cdn_image_total_timeout_seconds(self) -> float:
        return max(5.0, float(self._config.get("CDN_IMAGE_TOTAL_TIMEOUT_SECONDS", 90.0)))

    @property
    def download_max_workers(self) -> int:
        return max(1, min(20, int(self._config.get("DOWNLOAD_MAX_WORKERS", 5))))

    @property
    def download_max_image_workers(self) -> int:
        return max(1, min(50, int(self._config.get("DOWNLOAD_MAX_IMAGE_WORKERS", 10))))

    @property
    def download_max_queue_size(self) -> int:
        return max(0, int(self._config.get("DOWNLOAD_MAX_QUEUE_SIZE", 100)))

    @property
    def api_key(self) -> str | None:
        """Get the API key for authentication."""
        return self._config.get("API_KEY", None)

    @property
    def auth_enabled(self) -> bool:
        """whether SQLite-backed user authentication is enforced"""
        return bool(self._config.get("AUTH_ENABLED", False))

    @staticmethod
    def _normalize_http_url(raw: str | None) -> str | None:
        if not raw:
            return None
        from urllib.parse import urlsplit  # noqa: PLC0415

        cleaned = raw.strip().rstrip("/")
        if not cleaned:
            return None
        parsed = urlsplit(cleaned)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return None
        return cleaned

    @property
    def komga_internal_url(self) -> str | None:
        """base URL used by n2k to query standalone Komga server-side"""
        return self._normalize_http_url(self._config.get("KOMGA_INTERNAL_URL"))

    @property
    def komga_public_url(self) -> str | None:
        """base URL used in browser links pointing to standalone Komga"""
        raw_public = self._config.get("KOMGA_PUBLIC_URL")
        if raw_public:
            return self._normalize_http_url(raw_public)
        return self.komga_internal_url

    @property
    def komga_api_key(self) -> str | None:
        """API key sent as X-API-Key to standalone Komga"""
        raw = self._config.get("KOMGA_API_KEY")
        if not raw:
            return None
        cleaned = str(raw).strip()
        return cleaned or None

    @property
    def komga_cache_ttl_seconds(self) -> int:
        return max(60, int(self._config.get("KOMGA_CACHE_TTL_SECONDS", 3600)))

    @property
    def komga_enabled(self) -> bool:
        """whether standalone Komga deep-link lookup is configured"""
        return bool(self.komga_internal_url and self.komga_public_url)


Config = ConfigSingleton.get_instance()
