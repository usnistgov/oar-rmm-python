"""Application configuration for the NIST RMM API.

Defines the :class:`Settings` model (a ``pydantic-settings`` ``BaseSettings``
subclass) holding all configurable values: MongoDB connection details for both
the main and metrics databases, collection names, CORS/Gzip options, and the
configuration-source strategy.

Configuration can come from three sources, chosen by :meth:`Settings.load`:

1. **Remote** — a Spring Cloud Config (or plain JSON) endpoint, when
   ``USE_REMOTE_CONFIG=true`` and ``REMOTE_CONFIG_URL`` is set.
2. **Local file** — a JSON file at ``LOCAL_CONFIG_FILE``, using the same
   Java-style dotted-key mapping as the remote source.
3. **Environment** — ``.env`` file / OS environment variables (the default).

The module-level ``settings`` singleton (created at import time via
``Settings.load()``) is the object the rest of the application imports and
uses, e.g. ``from app.config import settings``.
"""
from typing import Optional, Dict, Any
from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
import os
import re
import requests
import json
import logging
from dotenv import load_dotenv

# Configure logging
logger = logging.getLogger(__name__)

# Construct the absolute path to the .env file
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
dotenv_path = os.path.join(BASE_DIR, '.env')
load_dotenv(dotenv_path=dotenv_path)

class Settings(BaseSettings):
    """Typed application settings, sourced from ``.env``/environment variables
    by default, with optional overrides from a remote config server or a
    local JSON file (see :meth:`load`).

    Every field has a sane default so the application can start in a bare
    local-development environment without any ``.env`` file present.
    """
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding='utf-8'
    )
    
    CONFIG_SOURCE: str = "local"
    ROOT_PATH: str = os.getenv("ROOT_PATH", "/rmm")

    # Gzip settings
    GZIP_MINIMUM_SIZE: int = int(os.getenv("GZIP_MINIMUM_SIZE", "1024"))  # in bytes, default 1KB

    # Main database settings
    MONGO_URI: str = os.getenv("MONGO_URI", "mongodb://localhost:27017")
    DB_NAME: str = os.getenv("DB_NAME", "oar-rmm")
    MONGO_USER: str = os.getenv("MONGO_USER", "")
    MONGO_PASSWORD: str = os.getenv("MONGO_PASSWORD", "")
    MONGO_HOST: str = os.getenv("MONGO_HOST", "localhost")
    MONGO_PORT: int = int(os.getenv("MONGO_PORT", "27017"))

    MONGO_RW_USER: str = os.getenv("MONGO_RW_USER", "")
    MONGO_RW_PASSWORD: str = os.getenv("MONGO_RW_PASSWORD", "")
    MONGO_ADMIN_USER: str = os.getenv("MONGO_ADMIN_USER", "")
    MONGO_ADMIN_PASSWORD: str = os.getenv("MONGO_ADMIN_PASSWORD", "")
    
    # Metrics database settings
    MONGO_URI_METRICS: str = os.getenv("MONGO_URI_METRICS", "")  # Empty string to use same URI as main db
    METRICS_DB_NAME: str = os.getenv("METRICS_DB_NAME", "oar-rmm-metrics")
    METRICS_MONGO_USER: str = os.getenv("METRICS_MONGO_USER", "")
    METRICS_MONGO_PASSWORD: str = os.getenv("METRICS_MONGO_PASSWORD", "")
    METRICS_MONGO_HOST: str = os.getenv("METRICS_MONGO_HOST", "")
    METRICS_MONGO_PORT: int = int(os.getenv("METRICS_MONGO_PORT", "0"))
    
    # Collection names
    RECORDS_COLLECTION: str = os.getenv("RECORDS_COLLECTION", "record")
    TAXONOMY_COLLECTION: str = os.getenv("TAXONOMY_COLLECTION", "taxonomy")
    RESOURCES_COLLECTION: str = os.getenv("RESOURCES_COLLECTION", "apis")
    FIELDS_COLLECTION: str = os.getenv("FIELDS_COLLECTION", "fields")
    RECORD_METRICS_COLLECTION: str = os.getenv("RECORD_METRICS_COLLECTION", "recordMetrics")
    FILE_METRICS_COLLECTION: str = os.getenv("FILE_METRICS_COLLECTION", "fileMetrics")
    UNIQUE_USERS_COLLECTION: str = os.getenv("UNIQUE_USERS_COLLECTION", "uniqueUsers")
    REPO_METRICS_COLLECTION: str = os.getenv("REPO_METRICS_COLLECTION", "repoMetrics")
    VERSIONS_COLLECTION: str = os.getenv("VERSIONS_COLLECTION", "versions")
    RELEASESETS_COLLECTION: str = os.getenv("RELEASESETS_COLLECTION", "releasesets")
    
    # CORS (dev only — set CORS_ORIGINS to a comma-separated list of allowed origins)
    CORS_ORIGINS: str = os.getenv("CORS_ORIGINS", "")

    # Remote Configuration
    USE_REMOTE_CONFIG: bool = os.getenv("USE_REMOTE_CONFIG", "False").lower() == "true"
    REMOTE_CONFIG_URL: Optional[str] = os.getenv("REMOTE_CONFIG_URL")

    # Local File Configuration
    LOCAL_CONFIG_FILE: Optional[str] = os.getenv("LOCAL_CONFIG_FILE")

    # --- SI (natural-language search) ---------------------------------------
    # Opt-in per environment: unset means disabled. ``SI_ENABLED=false`` is a
    # hard override that wins over the database kill switch.
    SI_ENABLED: bool = False
    SI_PROVIDER: str = "openai"  # "openai" | "fake"
    SI_MODEL: str = "gpt-4o-mini"
    SI_API_KEY: SecretStr = SecretStr("")
    SI_BASE_URL: str = "https://api.openai.com/v1"
    SI_LLM_TIMEOUT_S: float = 8.0
    SI_LLM_MAX_CONCURRENCY: int = 4
    SI_LLM_MAX_OUTPUT_TOKENS: int = 600
    SI_PRICE_IN_PER_MTOK: float = 0.15   # USD per 1M input tokens
    SI_PRICE_OUT_PER_MTOK: float = 0.60  # USD per 1M output tokens
    SI_PROMPT_VERSION: str = "nl2filter_v8"

    # Runtime limits: defaults here, overridable at runtime via /admin/limits.
    SI_RATE_LIMIT_PER_MIN: int = 10
    SI_REFINE_RATE_LIMIT_PER_MIN: int = 60  # paging/facet/sort requests answered from the cache
    SI_GLOBAL_RATE_LIMIT_PER_MIN: int = 120
    SI_MAX_QUERY_LENGTH: int = 300
    SI_DAILY_TOKEN_BUDGET: int = 1_000_000
    SI_DAILY_COST_BUDGET_USD: float = 5.0
    SI_MONTHLY_TOKEN_BUDGET: int = 20_000_000
    SI_MONTHLY_COST_BUDGET_USD: float = 100.0
    SI_BREAKER_ERROR_RATE_PCT: float = 50.0
    SI_BREAKER_WINDOW_MINUTES: int = 5
    SI_BREAKER_MIN_SAMPLES: int = 20
    SI_BREAKER_RATE_ANOMALY_RPM: int = 600
    SI_BREAKER_TRIP_ON_BUDGET: bool = True

    SI_CONTROL_CACHE_TTL_S: float = 5.0
    SI_TRANSLATION_CACHE_TTL_S: int = 900   # how long an interpreted query is reused
    SI_FACET_TIME_BUDGET_S: float = 3.0     # total time for exclude-self facet counts
    SI_LOG_RETENTION_DAYS: int = 90
    SI_MONGO_URI: str = ""   # empty: reuse the main connection
    SI_DB_NAME: str = ""     # empty: use DB_NAME
    SI_TRUSTED_PROXY_HOPS: int = 0  # reverse-proxy hops allowed to set X-Forwarded-For
    # Admin console "Open in portal" link; {q} is replaced by the URL-encoded query.
    SI_PORTAL_SEARCH_URL: str = ""
    IP_HASH_SALT: SecretStr = SecretStr("")  # required for SI to run

    # --- Admin API (/admin) ----------------------------------------------
    # ADMIN_KEYS: comma-separated ``name=<sha256 hex of the key>`` pairs.
    ADMIN_KEYS: SecretStr = SecretStr("")
    ADMIN_ALLOWED_CIDRS: str = ""  # comma-separated; empty means no IP restriction
    ADMIN_RATE_LIMIT_PER_MIN: int = 60
    ADMIN_MAX_FAILED_AUTH: int = 5
    ADMIN_LOCKOUT_MINUTES: int = 15

    @field_validator("SI_ENABLED", "SI_BREAKER_TRIP_ON_BUDGET", mode="before")
    @classmethod
    def _parse_bool_fail_safe(cls, value, info):
        """Parse booleans leniently; garbage means the safe value, never a crash."""
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off", ""):
            return False
        return info.field_name == "SI_BREAKER_TRIP_ON_BUDGET"
        
    def show_config_source(self):
        """Log and return the human-readable source of the active configuration.

        Returns:
            str: The value of ``CONFIG_SOURCE`` (e.g. ``"environment"``,
            ``"file:<path>"``, or ``"remote:<url>"``).
        """
        logger.info(f"Configuration source: {self.CONFIG_SOURCE}")
        return self.CONFIG_SOURCE
    
    def dump_config(self, hide_secrets=True):
        """
        Print all current configuration values
        
        Args:
            hide_secrets: If True, password fields will be masked
        """
        logger.info("Current configuration values:")
        for key, value in self.__dict__.items():
            # Mask password fields if hide_secrets is True
            if hide_secrets and any(w in key.lower() for w in ("password", "api_key", "salt", "admin_keys", "secret")):
                logger.info(f"  {key}: ********")
            else:
                if hide_secrets and isinstance(value, str):
                    # Hide credentials embedded in connection strings (scheme://user:pass@host)
                    value = re.sub(r"(?<=://)[^/@\s]+@", "********@", value)
                logger.info(f"  {key}: {value}")

    @classmethod
    def _coerce_typed(cls, name: str, value: Any) -> Any:
        """Convert a remote/file value to the field's declared type.

        Remote values are applied with ``setattr``, which skips pydantic
        validation, so secrets must be wrapped in ``SecretStr`` and numbers and
        booleans converted here. Returns ``None`` (value ignored, default kept)
        when the value cannot be converted.
        """
        field = cls.model_fields.get(name)
        annotation = field.annotation if field is not None else None
        try:
            if annotation is SecretStr:
                return SecretStr(str(value))
            if annotation is bool:
                return str(value).strip().lower() in ("1", "true", "yes", "on")
            if annotation is int:
                return int(value)
            if annotation is float:
                return float(value)
        except (TypeError, ValueError):
            logger.warning(f"Ignoring invalid value for {name}")
            return None
        return value

    @classmethod
    def _parse_remote_json(cls, config_json: Dict[str, Any]) -> Dict[str, Any]:
        """
        Parse the remote configuration JSON into a flat dictionary with environment variable keys
        
        Args:
            config_json: Nested JSON configuration from remote source
            
        Returns:
            Dict with flattened configuration keys and values
        """
        result = {}
        
        # Map from Java-style keys to Python settings names
        key_mapping = {
            "oar.mongodb.read.user": "MONGO_USER",
            "oar.mongodb.read.password": "MONGO_PASSWORD",
            "oar.mongodb.port": "MONGO_PORT",
            "oar.mongodb.host": "MONGO_HOST",
            "oar.mongodb.database.name": "DB_NAME",
            "oar.metrics.mongodb.port": "METRICS_MONGO_PORT",
            "oar.metrics.mongodb.host": "METRICS_MONGO_HOST",
            "oar.metrics.mongodb.database.name": "METRICS_DB_NAME",
            "oar.mongodb.readwrite.user": "MONGO_RW_USER",
            "oar.mongodb.readwrite.password": "MONGO_RW_PASSWORD",
            "oar.mongodb.admin.user": "MONGO_ADMIN_USER",
            "oar.mongodb.admin.password": "MONGO_ADMIN_PASSWORD",
            "dbcollections.records": "RECORDS_COLLECTION",
            "dbcollections.taxonomy": "TAXONOMY_COLLECTION",
            "dbcollections.resources": "RESOURCES_COLLECTION", 
            "dbcollections.recordfields": "FIELDS_COLLECTION",
            "dbcollections.recordMetrics": "RECORD_METRICS_COLLECTION",
            "dbcollections.fileMetrics": "FILE_METRICS_COLLECTION",
            "dbcollections.uniqueUsers": "UNIQUE_USERS_COLLECTION",
            "dbcollections.repoMetrics": "REPO_METRICS_COLLECTION",
            "dbcollections.versions": "VERSIONS_COLLECTION",
            "dbcollections.releasesets": "RELEASESETS_COLLECTION",
            # Natural-language search (SI) and its admin API
            "oar.si.enabled": "SI_ENABLED",
            "oar.si.provider": "SI_PROVIDER",
            "oar.si.model": "SI_MODEL",
            "oar.si.api.key": "SI_API_KEY",
            "oar.si.base.url": "SI_BASE_URL",
            "oar.si.llm.timeout": "SI_LLM_TIMEOUT_S",
            "oar.si.ip.hash.salt": "IP_HASH_SALT",
            "oar.si.trusted.proxy.hops": "SI_TRUSTED_PROXY_HOPS",
            "oar.si.log.retention.days": "SI_LOG_RETENTION_DAYS",
            "oar.si.admin.keys": "ADMIN_KEYS",
            "oar.si.admin.allowed.cidrs": "ADMIN_ALLOWED_CIDRS",
            "oar.si.portal.search.url": "SI_PORTAL_SEARCH_URL",
        }
        
        # Extract values from nested JSON
        for java_key, python_key in key_mapping.items():
            parts = java_key.split('.')
            value = config_json
            
            try:
                # Navigate through nested dictionaries
                for part in parts:
                    value = value.get(part, {})
                
                # Only set if we found a non-dictionary value
                if value and not isinstance(value, dict):
                    if python_key.startswith(("SI_", "ADMIN_", "IP_HASH_")):
                        value = cls._coerce_typed(python_key, value)
                        if value is None:
                            continue
                    result[python_key] = value
            except (AttributeError, KeyError):
                # If key doesn't exist or path is invalid, continue to next mapping
                pass
        
        # Construct URIs from components
        if "MONGO_HOST" in result and "MONGO_PORT" in result:
            user_part = ""
            if "MONGO_USER" in result and "MONGO_PASSWORD" in result:
                user_part = f"{result['MONGO_USER']}:{result['MONGO_PASSWORD']}@"
            
            result["MONGO_URI"] = f"mongodb://{user_part}{result['MONGO_HOST']}:{result['MONGO_PORT']}/{result['DB_NAME']}"
        
        if "METRICS_MONGO_HOST" in result and "METRICS_MONGO_PORT" in result:
            user_part = ""
            if "MONGO_USER" in result and "MONGO_PASSWORD" in result:
                user_part = f"{result['MONGO_USER']}:{result['MONGO_PASSWORD']}@"
                
            result["MONGO_URI_METRICS"] = f"mongodb://{user_part}{result['METRICS_MONGO_HOST']}:{result['METRICS_MONGO_PORT']}/{result['METRICS_DB_NAME']}"

        if "MONGO_PORT" in result:
            try:
                result["MONGO_PORT"] = int(result["MONGO_PORT"])
            except ValueError:
                logger.warning(f"Invalid MONGO_PORT: {result['MONGO_PORT']}, using default")
                result["MONGO_PORT"] = 27017

        if "METRICS_MONGO_PORT" in result:
            try:
                result["METRICS_MONGO_PORT"] = int(result["METRICS_MONGO_PORT"])
            except ValueError:
                logger.warning(f"Invalid METRICS_MONGO_PORT: {result['METRICS_MONGO_PORT']}, using default")
                result["METRICS_MONGO_PORT"] = 27017
        
        logger.info(f"Using MongoDB Host: {result['MONGO_HOST']}, Port: {result['MONGO_PORT']}")
        logger.info(f"Using Username: {result['MONGO_USER']}")  # Don't log the password
        logger.info(f"Constructed MONGO_URI: {result['MONGO_URI'].replace(result['MONGO_PASSWORD'], '********')}")
        return result

    @classmethod
    def from_remote_url(cls, remote_url: str) -> 'Settings':
        """
        Load configuration from a remote URL
        
        Args:
            remote_url: URL to fetch configuration from
            
        Returns:
            Settings object with values from the remote configuration
        """
        try:
            logger.info(f"Loading configuration from remote URL: {remote_url}")
            response = requests.get(remote_url)
            response.raise_for_status()
            
            # Check if the response is Spring Cloud Config format
            data = response.json()
            config_dict = {}
            
            if 'propertySources' in data:
                # Spring Cloud Config format
                if len(data['propertySources']) < 1:
                    logger.warning(f"No configuration data found at {remote_url}")
                    return cls()
                    
                config = {}
                if len(data['propertySources']) > 1:
                    # Load default data first
                    config = data['propertySources'][1].get('source', {})
                
                # Override with specific config
                config.update(data['propertySources'][0].get('source', {}))
                
                # Convert flat dot notation to nested JSON
                nested_config = {}
                for key, value in config.items():
                    parts = key.split('.')
                    current = nested_config
                    
                    # Navigate to the right level
                    for i, part in enumerate(parts):
                        if i == len(parts) - 1:
                            # Last part is the actual key
                            current[part] = value
                        else:
                            if part not in current:
                                current[part] = {}
                            current = current[part]
                
                # Parse the nested config into our settings format
                config_dict = cls._parse_remote_json(nested_config)
            else:
                # Regular JSON format
                config_dict = cls._parse_remote_json(data)
            
            # Create settings with environment vars as defaults, then override with remote config
            settings = cls()
            for key, value in config_dict.items():
                setattr(settings, key, value)
            
            settings.CONFIG_SOURCE = f"remote:{remote_url}"
            logger.info(f"Successfully loaded configuration from {remote_url}")
            
            # Log a few key config values as confirmation
            logger.info(f"Remote config values: DB_NAME={settings.DB_NAME}, MONGO_HOST={settings.MONGO_HOST}")
                
            return settings
            
        except requests.RequestException as e:
            logger.error(f"Network error loading remote config: {type(e).__name__}: {str(e)}")
            logger.info("Using default configuration due to network error")
            return cls()
        except json.JSONDecodeError as e:
            logger.error(f"Invalid JSON in remote config: {str(e)}")
            logger.info("Using default configuration due to invalid JSON")
            return cls()
        except Exception as e:
            logger.error(f"Failed to load configuration from {remote_url}: {type(e).__name__}: {str(e)}")
            logger.info("Using default configuration due to unexpected error")
            return cls()
    
    @classmethod
    def from_file(cls, file_path: str) -> 'Settings':
        """Load configuration by reading a local JSON file.

        The JSON is parsed with the same Java-style dotted-key mapping used
        for remote config (see :meth:`_parse_remote_json`), so the same file
        format works for both ``LOCAL_CONFIG_FILE`` and remote endpoints.

        Args:
            file_path: Path to a JSON configuration file.

        Returns:
            Settings: A settings instance with environment-variable defaults
            overridden by values found in the file. Falls back to default
            environment-based settings if the file is missing or invalid.
        """
        try:
            logger.info(f"Loading configuration from file: {file_path}")
            with open(file_path, 'r') as f:
                data = json.load(f)
            
            # Create settings with environment vars as defaults
            settings = cls()
            
            # Process the loaded JSON the same way we handle remote config
            config_dict = cls._parse_remote_json(data)
            for key, value in config_dict.items():
                setattr(settings, key, value)
                
            return settings
        except Exception as e:
            logger.error(f"Failed to load configuration from {file_path}: {str(e)}")
            logger.info("Using default configuration")
            return cls()

    @classmethod
    def load(cls) -> 'Settings':
        """
        Load settings from environment or remote URL based on configuration
        
        Returns:
            Settings object with appropriate configuration
        """
        use_remote = os.getenv("USE_REMOTE_CONFIG", "false").lower() == "true"
        remote_url = os.getenv("REMOTE_CONFIG_URL")
        local_file = os.getenv("LOCAL_CONFIG_FILE")
        
        if use_remote and remote_url:
            return cls.from_remote_url(remote_url)
        elif local_file and os.path.exists(local_file):
            settings = cls.from_file(local_file)
            settings.CONFIG_SOURCE = f"file:{local_file}"
            return settings
        else:
            settings = cls()
            settings.CONFIG_SOURCE = "environment"
            logger.info("Using configuration from environment variables")
            return settings



# Diagnostic logging
logger.info("=== Configuration Diagnostics ===")
logger.info(f"USE_REMOTE_CONFIG env var: {os.getenv('USE_REMOTE_CONFIG')}")
logger.info(f"REMOTE_CONFIG_URL env var: {os.getenv('REMOTE_CONFIG_URL')}")
logger.info(f".env file location: {dotenv_path}")
logger.info(f".env file exists: {os.path.exists(dotenv_path)}")
logger.info("================================")
# Create the settings instance
settings = Settings.load()

# Show configuration source
settings.show_config_source()

# Log metrics database configuration if available
if settings.MONGO_URI_METRICS:
    logger.info(f"Metrics Database Configuration:")
    logger.info(f"  METRICS_DB_NAME: {settings.METRICS_DB_NAME}")
else:
    logger.info("Metrics database using same connection as main database")