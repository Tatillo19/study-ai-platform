"""
Database access layer for Study-AI Platform (MySQL 8.0+).

Provides:
- Strict environment configuration loading (relative to backend-ai/.env).
- Thread-safe lazy connection pooling (MySQLConnectionPool).
- Context managers for automatic cursor cleanup, commit and rollback.
- FastAPI dependency generator (`get_db`).
- Lightweight query helpers (`fetch_one`, `fetch_all`, `execute_write`, `execute_many`).
- Standardized MySQL error codes and safe diagnostic health check.

Note: This module intentionally contains NO FastAPI HTTP imports to preserve
clean separation between the data access layer and HTTP routing.
"""

from collections.abc import Generator, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Optional

from dotenv import load_dotenv
from mysql.connector import errors as mysql_errors
from mysql.connector import pooling

logger = logging.getLogger(__name__)

# Resolves to <project>/backend-ai regardless of current working directory
BACKEND_DIR = Path(__file__).resolve().parent.parent
ENV_FILE_PATH = BACKEND_DIR / ".env"

# Load .env once without overriding real OS / Docker environment variables
if ENV_FILE_PATH.exists():
    load_dotenv(dotenv_path=ENV_FILE_PATH, override=False)

# Standardized MySQL / Connector error codes used across routers
MYSQL_ERR_ACCESS_DENIED = 1045
MYSQL_ERR_UNKNOWN_DATABASE = 1049
MYSQL_ERR_DUPLICATE_ENTRY = 1062
MYSQL_ERR_DATA_TOO_LONG = 1406
MYSQL_ERR_FOREIGN_KEY_PARENT = 1451
MYSQL_ERR_FOREIGN_KEY_CHILD = 1452
MYSQL_ERR_CHECK_CONSTRAINT = 3819
MYSQL_ERR_CANNOT_CONNECT = 2003

SqlParams = Sequence[Any] | dict[str, Any]

_MIN_POOL_SIZE = 1
_MAX_POOL_SIZE = 32  # Standard documented upper bound in mysql-connector-python
_MAX_POOL_NAME_LENGTH = 64


@dataclass(frozen=True)
class DatabaseConfig:
    """Immutable validated database and pool configuration."""

    host: str
    port: int
    user: str
    password: str = field(repr=False)  # Prevent leaking secrets in logs/tracebacks
    database: str
    charset: str = "utf8mb4"
    collation: str = "utf8mb4_unicode_ci"
    connection_timeout: int = 10
    pool_name: str = "study_ai_pool"
    pool_size: int = 5
    pool_reset_session: bool = True
    pool_acquire_retries: int = 3
    pool_retry_delay_seconds: float = 0.1

    def to_connect_kwargs(self) -> dict[str, Any]:
        """Builds keyword arguments accepted by mysql.connector pooling."""
        return {
            "host": self.host,
            "port": self.port,
            "user": self.user,
            "password": self.password,
            "database": self.database,
            "charset": self.charset,
            "collation": self.collation,
            "autocommit": False,
            "use_unicode": True,
            "connection_timeout": self.connection_timeout,
        }

    def safe_summary(self) -> dict[str, Any]:
        """Returns non-sensitive configuration metadata for diagnostics."""
        return {
            "host": self.host,
            "port": self.port,
            "user": self.user,
            "database": self.database,
            "charset": self.charset,
            "collation": self.collation,
            "connection_timeout": self.connection_timeout,
            "pool_name": self.pool_name,
            "pool_size": self.pool_size,
            "pool_reset_session": self.pool_reset_session,
            "pool_acquire_retries": self.pool_acquire_retries,
            "pool_retry_delay_seconds": self.pool_retry_delay_seconds,
            "env_file_found": ENV_FILE_PATH.exists(),
        }


@dataclass(frozen=True)
class WriteResult:
    """Result summary for INSERT, UPDATE, DELETE and batch operations."""

    rowcount: int
    lastrowid: Optional[int]


def _parse_int_env(name: str, default: int, *, min_value: int, max_value: int) -> int:
    raw_value = os.getenv(name)
    if raw_value is None or raw_value.strip() == "":
        return default
    try:
        parsed = int(raw_value.strip())
    except ValueError as exc:
        raise ValueError(f"Environment variable '{name}' must be a valid integer.") from exc
    if not (min_value <= parsed <= max_value):
        raise ValueError(
            f"Environment variable '{name}' must be between {min_value} and {max_value}."
        )
    return parsed


def _parse_float_env(name: str, default: float, *, min_value: float) -> float:
    raw_value = os.getenv(name)
    if raw_value is None or raw_value.strip() == "":
        return default
    try:
        parsed = float(raw_value.strip())
    except ValueError as exc:
        raise ValueError(f"Environment variable '{name}' must be a valid number.") from exc
    if parsed < min_value:
        raise ValueError(f"Environment variable '{name}' must be >= {min_value}.")
    return parsed


def _parse_bool_env(name: str, default: bool) -> bool:
    raw_value = os.getenv(name)
    if raw_value is None or raw_value.strip() == "":
        return default
    normalized = raw_value.strip().lower()
    if normalized in {"true", "1", "yes", "on"}:
        return True
    if normalized in {"false", "0", "no", "off"}:
        return False
    raise ValueError(
        f"Environment variable '{name}' must be a boolean (true/false, 1/0, yes/no)."
    )


def load_database_config() -> DatabaseConfig:
    """Reads and validates database settings from environment variables."""
    host = os.getenv("DB_HOST", "127.0.0.1").strip()
    user = os.getenv("DB_USER", "root").strip()
    # Password is NOT stripped to preserve intentional leading/trailing spaces
    password = os.getenv("DB_PASSWORD", "")
    database = os.getenv("DB_NAME", "study_ai_db").strip()
    pool_name = os.getenv("DB_POOL_NAME", "study_ai_pool").strip()

    if not host:
        raise ValueError("Environment variable 'DB_HOST' cannot be empty.")
    if not user:
        raise ValueError("Environment variable 'DB_USER' cannot be empty.")
    if not database:
        raise ValueError("Environment variable 'DB_NAME' cannot be empty.")
    if not (1 <= len(pool_name) <= _MAX_POOL_NAME_LENGTH):
        raise ValueError(
            f"Environment variable 'DB_POOL_NAME' length must be 1..{_MAX_POOL_NAME_LENGTH}."
        )

    return DatabaseConfig(
        host=host,
        port=_parse_int_env("DB_PORT", 3306, min_value=1, max_value=65535),
        user=user,
        password=password,
        database=database,
        charset=os.getenv("DB_CHARSET", "utf8mb4").strip() or "utf8mb4",
        collation=os.getenv("DB_COLLATION", "utf8mb4_unicode_ci").strip()
        or "utf8mb4_unicode_ci",
        connection_timeout=_parse_int_env(
            "DB_CONNECT_TIMEOUT", 10, min_value=1, max_value=120
        ),
        pool_name=pool_name,
        pool_size=_parse_int_env(
            "DB_POOL_SIZE", 5, min_value=_MIN_POOL_SIZE, max_value=_MAX_POOL_SIZE
        ),
        pool_reset_session=_parse_bool_env("DB_POOL_RESET_SESSION", True),
        pool_acquire_retries=_parse_int_env(
            "DB_POOL_RETRIES", 3, min_value=1, max_value=10
        ),
        pool_retry_delay_seconds=_parse_float_env(
            "DB_POOL_RETRY_DELAY_SECONDS", 0.1, min_value=0.0
        ),
    )


# Module-level lazy singleton pool protected by a lock for multi-threaded requests
_pool: Optional[pooling.MySQLConnectionPool] = None
_pool_config: Optional[DatabaseConfig] = None
_pool_lock = threading.Lock()


def get_pool() -> pooling.MySQLConnectionPool:
    """
    Returns the shared MySQLConnectionPool, creating it lazily on first use.

    Lazy creation allows importing this module or running tooling even if MySQL
    is momentarily unavailable. If creation fails, `_pool` stays None so future
    requests can recover cleanly without restarting the server.
    """
    global _pool, _pool_config

    if _pool is not None:
        return _pool

    with _pool_lock:
        if _pool is None:
            config = load_database_config()
            logger.info(
                "Initializing MySQL pool '%s' (size=%d, database='%s', host='%s:%d').",
                config.pool_name,
                config.pool_size,
                config.database,
                config.host,
                config.port,
            )
            created_pool = pooling.MySQLConnectionPool(
                pool_name=config.pool_name,
                pool_size=config.pool_size,
                pool_reset_session=config.pool_reset_session,
                **config.to_connect_kwargs(),
            )
            _pool = created_pool
            _pool_config = config

    return _pool


def reset_pool() -> None:
    """
    Clears the cached pool reference so the next call rebuilds it from env.

    Existing checked-out connections still return cleanly to the previous pool
    object when closed. Intended primarily for testing or config reloads.
    """
    global _pool, _pool_config
    with _pool_lock:
        _pool = None
        _pool_config = None


def get_connection() -> Any:
    """
    Checks out and returns a pooled MySQL connection (`PooledMySQLConnection`).

    Backward-compatible with existing code calling `get_connection()`.
    Callers MUST call `connection.close()` in a `finally` block to return the
    connection to the pool; prefer `acquire_connection()`, `db_cursor()`, or
    `db_transaction()` in new code.
    """
    pool = get_pool()
    config = _pool_config or load_database_config()

    for attempt in range(1, config.pool_acquire_retries + 1):
        try:
            return pool.get_connection()
        except mysql_errors.PoolError:
            if attempt >= config.pool_acquire_retries:
                logger.error(
                    "MySQL connection pool '%s' exhausted after %d attempts.",
                    config.pool_name,
                    attempt,
                )
                raise
            wait_seconds = config.pool_retry_delay_seconds * attempt
            logger.warning(
                "MySQL pool '%s' busy (attempt %d/%d). Retrying in %.2fs.",
                config.pool_name,
                attempt,
                config.pool_acquire_retries,
                wait_seconds,
            )
            if wait_seconds > 0:
                time.sleep(wait_seconds)

    # Unreachable in practice; satisfies static analysis
    raise mysql_errors.PoolError(f"Unable to acquire connection from '{config.pool_name}'.")


@contextmanager
def acquire_connection(*, auto_rollback: bool = True) -> Iterator[Any]:
    """
    Context manager that checks out a pooled connection and always returns it.

    Always calls `connection.close()` in `finally` (even if the connection
    dropped) so the pool slot is released instead of leaking.
    """
    connection = get_connection()
    try:
        yield connection
    except Exception:
        if auto_rollback and connection.is_connected():
            try:
                connection.rollback()
            except mysql_errors.Error:
                logger.exception("Failed to roll back MySQL transaction.")
        raise
    finally:
        try:
            connection.close()
        except mysql_errors.Error:
            logger.warning("Failed to return MySQL connection cleanly to the pool.")


@contextmanager
def db_cursor(
    *,
    dictionary: bool = True,
    buffered: bool = True,
    commit: bool = False,
) -> Iterator[Any]:
    """
    Context manager yielding a single cursor from a pooled connection.

    - `dictionary=True`: rows are returned as `dict[str, Any]` (ideal for JSON APIs).
    - `buffered=True`: fetches result metadata safely to avoid unread-result errors
      when reusing pooled connections.
    - `commit=True`: commits automatically when the `with` block exits cleanly;
      any exception triggers an automatic rollback.
    """
    with acquire_connection(auto_rollback=True) as connection:
        cursor = connection.cursor(dictionary=dictionary, buffered=buffered)
        try:
            yield cursor
            if commit:
                connection.commit()
        finally:
            try:
                cursor.close()
            except mysql_errors.Error:
                logger.warning("Failed to close MySQL cursor cleanly.")


@contextmanager
def db_transaction(
    *,
    dictionary: bool = True,
    buffered: bool = True,
) -> Iterator[tuple[Any, Any]]:
    """
    Context manager yielding `(connection, cursor)` for atomic multi-step writes.

    Commits only if the entire block succeeds without raising; otherwise rolls
    back every statement executed inside the transaction.
    Example use cases: inserting an `assessment` + its `assessment_answers`,
    or creating a `user_note` + its `note_tags`.
    """
    with acquire_connection(auto_rollback=True) as connection:
        cursor = connection.cursor(dictionary=dictionary, buffered=buffered)
        try:
            yield connection, cursor
            connection.commit()
        finally:
            try:
                cursor.close()
            except mysql_errors.Error:
                logger.warning("Failed to close MySQL cursor cleanly.")


def get_db() -> Generator[Any, None, None]:
    """FastAPI dependency generator yielding one pooled connection per request."""
    with acquire_connection(auto_rollback=True) as connection:
        yield connection


def _execute_with_optional_params(
    cursor: Any,
    query: str,
    params: Optional[SqlParams],
) -> None:
    # Avoids `%` interpolation errors when running parameterless SQL (e.g., LIKE literals)
    if params is not None:
        cursor.execute(query, params)
    else:
        cursor.execute(query)


def _normalize_lastrowid(raw_lastrowid: Any) -> Optional[int]:
    if isinstance(raw_lastrowid, int) and raw_lastrowid > 0:
        return raw_lastrowid
    return None


def fetch_one(
    query: str,
    params: Optional[SqlParams] = None,
) -> Optional[dict[str, Any]]:
    """Executes a read query and returns the first row as a dict, or None."""
    with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
        _execute_with_optional_params(cursor, query, params)
        return cursor.fetchone()


def fetch_all(
    query: str,
    params: Optional[SqlParams] = None,
) -> list[dict[str, Any]]:
    """Executes a read query and returns all rows as a list of dicts."""
    with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
        _execute_with_optional_params(cursor, query, params)
        return list(cursor.fetchall())


def execute_write(
    query: str,
    params: Optional[SqlParams] = None,
) -> WriteResult:
    """Executes a single INSERT/UPDATE/DELETE statement in its own transaction."""
    with db_cursor(dictionary=False, buffered=True, commit=True) as cursor:
        _execute_with_optional_params(cursor, query, params)
        return WriteResult(
            rowcount=max(int(cursor.rowcount or 0), 0),
            lastrowid=_normalize_lastrowid(cursor.lastrowid),
        )


def execute_many(
    query: str,
    params_seq: Sequence[SqlParams],
) -> WriteResult:
    """
    Executes a batch INSERT/UPDATE/DELETE inside a single transaction.

    Skips the database round-trip completely when `params_seq` is empty.
    """
    if not params_seq:
        return WriteResult(rowcount=0, lastrowid=None)

    with db_cursor(dictionary=False, buffered=True, commit=True) as cursor:
        cursor.executemany(query, params_seq)
        return WriteResult(
            rowcount=max(int(cursor.rowcount or 0), 0),
            lastrowid=_normalize_lastrowid(cursor.lastrowid),
        )


def is_mysql_error_code(err: mysql_errors.Error, code: int) -> bool:
    """Returns True when a connector error matches the given numeric MySQL code."""
    return getattr(err, "errno", None) == code


def describe_database_error(err: mysql_errors.Error) -> str:
    """Maps common MySQL errors to clear, credential-safe messages."""
    errno = getattr(err, "errno", None)
    messages = {
        MYSQL_ERR_ACCESS_DENIED: "MySQL access denied: check DB_USER and DB_PASSWORD in .env.",
        MYSQL_ERR_UNKNOWN_DATABASE: "Target database does not exist: check DB_NAME and schema.sql.",
        MYSQL_ERR_DUPLICATE_ENTRY: "A record with the same unique value already exists.",
        MYSQL_ERR_DATA_TOO_LONG: "One or more fields exceed the allowed column length.",
        MYSQL_ERR_FOREIGN_KEY_PARENT: "Cannot modify or delete record because dependent records exist.",
        MYSQL_ERR_FOREIGN_KEY_CHILD: "Referenced parent record does not exist.",
        MYSQL_ERR_CHECK_CONSTRAINT: "Data violates a database validation (CHECK) constraint.",
        MYSQL_ERR_CANNOT_CONNECT: "Cannot connect to MySQL server: verify service is running.",
    }
    return messages.get(errno, f"Database error (errno={errno}): {err}")


def check_database_health(*, include_schema_stats: bool = False) -> dict[str, Any]:
    """
    Verifies database connectivity and measures query latency in milliseconds.

    - `include_schema_stats=False` (default): ultra-light ping for `/health`.
    - `include_schema_stats=True`: also counts BASE TABLE and VIEW objects in
      `information_schema.tables` for deeper diagnostics.
    """
    start = time.perf_counter()
    if include_schema_stats:
        row = fetch_one(
            """
            SELECT
                1 AS ok,
                VERSION() AS mysql_version,
                DATABASE() AS database_name,
                @@character_set_database AS charset,
                @@collation_database AS collation,
                (SELECT COUNT(*) FROM information_schema.tables
                 WHERE table_schema = DATABASE() AND table_type = 'BASE TABLE') AS total_tables,
                (SELECT COUNT(*) FROM information_schema.tables
                 WHERE table_schema = DATABASE() AND table_type = 'VIEW') AS total_views
            """
        )
    else:
        row = fetch_one(
            """
            SELECT
                1 AS ok,
                VERSION() AS mysql_version,
                DATABASE() AS database_name,
                @@character_set_database AS charset,
                @@collation_database AS collation
            """
        )

    latency_ms = round((time.perf_counter() - start) * 1000, 2)
    config = _pool_config or load_database_config()

    payload: dict[str, Any] = {
        "connected": bool(row and row.get("ok") == 1),
        "latency_ms": latency_ms,
        "database": row["database_name"] if row else config.database,
        "mysql_version": row["mysql_version"] if row else None,
        "charset": row["charset"] if row else None,
        "collation": row["collation"] if row else None,
        "pool_name": config.pool_name,
        "pool_size": config.pool_size,
    }
    if include_schema_stats:
        payload["total_tables"] = int(row["total_tables"]) if row else 0
        payload["total_views"] = int(row["total_views"]) if row else 0
    return payload


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(name)s | %(message)s")
    try:
        cfg = load_database_config()
        print("Database config (safe):")
        print(json.dumps(cfg.safe_summary(), indent=2, ensure_ascii=False))
        print("\nDatabase health diagnostic:")
        print(
            json.dumps(
                check_database_health(include_schema_stats=True),
                indent=2,
                ensure_ascii=False,
            )
        )
    except ValueError as exc:
        logger.error("Configuration error: %s", exc)
        raise SystemExit(1)
    except mysql_errors.Error as exc:
        logger.error("%s", describe_database_error(exc))
        raise SystemExit(1)