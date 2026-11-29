# ======================================================================
# FILE: logs/logging_config.py
# DESCRIPTION: Unified logging configuration for the runtime, AG2 events, and observability sinks.
# CHANGELOG: Unified setup, removed premature global logger creation,
# added secret redaction + safe_extra, clarified helpers.
# ======================================================================
from __future__ import annotations

import json
import logging
import logging.handlers
import os
import re
import traceback
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any
from urllib.parse import unquote

from logs.runtime_artifacts import clear_runtime_artifacts, should_clear_runtime_artifacts_on_start

# ----------------------------------------------------------------------
# Directory & file paths
# ----------------------------------------------------------------------
# Allow an explicit base directory via env var so Docker and local runs can point
# logs to an absolute path (for example Windows host path or container mount).
_env_logs_base = os.getenv("LOGS_BASE_DIR")
if _env_logs_base:
    LOGS_DIR = Path(_env_logs_base)
else:
    LOGS_DIR = Path(__file__).parent / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)


# Toggle file format via env: when true, file contents are JSON lines; otherwise, human-readable text.
LOGS_AS_JSON = os.getenv("LOGS_AS_JSON", "").lower() in ("1", "true", "yes", "on")


def agent_transcript_logging_enabled() -> bool:
    """Return whether full agent conversation transcripts may be persisted locally."""
    return os.getenv("MOZAIKS_AGENT_TRANSCRIPT_LOGGING_ENABLED", "false").lower() in (
        "1", "true", "yes", "on"
    )

# Single log file for everything
MAIN_LOG_FILE = LOGS_DIR / "mozaiks.log"

# Optional hard cap for log message length; blank disables truncation so long payloads stay intact.
_truncate_env = os.getenv("LOG_MESSAGE_TRUNCATE_LIMIT", "").strip()
try:
    LOG_MESSAGE_TRUNCATE_LIMIT = int(_truncate_env) if _truncate_env else 0
except ValueError:
    LOG_MESSAGE_TRUNCATE_LIMIT = 0

# Sensitive key substrings for redaction
_SENSITIVE_KEYS = {"api_key", "apikey", "authorization", "auth", "secret", "password", "token"}

RESERVED_LOG_RECORD_KEYS = {
    "name",
    "msg",
    "args",
    "levelname",
    "levelno",
    "pathname",
    "filename",
    "module",
    "exc_info",
    "exc_text",
    "stack_info",
    "lineno",
    "funcName",
    "created",
    "msecs",
    "relativeCreated",
    "thread",
    "threadName",
    "processName",
    "process",
    "message",
    "stacklevel",
}

def _redact(value: Any) -> Any:
    if value is None:
        return value
    if isinstance(value, str):
        if len(value) <= 8:
            return "***" if any(k in value.lower() for k in ["sk-", "key", "tok"]) else value
        return value[:4] + "***" + value[-4:]
    return value

def _filter_reserved_log_keys(data: dict[str, Any]) -> dict[str, Any]:
    if not data:
        return {}
    return {k: v for k, v in data.items() if k not in RESERVED_LOG_RECORD_KEYS}


def _maybe_redact_mapping(data: dict[str, Any]) -> dict[str, Any]:
    if not data:
        return data
    redacted = {}
    for k, v in data.items():
        if any(sens in k.lower() for sens in _SENSITIVE_KEYS):
            redacted[k] = _redact(v)
        elif isinstance(v, dict):
            redacted[k] = _maybe_redact_mapping(v)
        else:
            redacted[k] = v
    return redacted

# ----------------------------------------------------------------------
# Production JSON Formatter
# ----------------------------------------------------------------------
class ProductionJSONFormatter(logging.Formatter):
    """Structured JSON logging for production systems"""
    
    def format(self, record: logging.LogRecord) -> str:
        # Choose an emoji based on logger/level/content for quick visual scan (also useful to surface in readers)
        emoji = _pick_emoji(record)
        raw_msg = record.getMessage()
        # Sanitize highly specific secrets / tenant GUIDs from noisy third-party libs (msal)
        raw_msg = _sanitize_log_message(raw_msg)
        base = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": raw_msg,
            "mod": record.module,
            "fn": record.funcName,
            "line": record.lineno,
            "file": getattr(record, "filename", None),
            "path": getattr(record, "pathname", None),
            "source": f"{getattr(record,'filename', '')}:{record.lineno} {record.funcName}",
            "emoji": emoji,
        }
        if record.exc_info:
            base["exception"] = {
                "type": record.exc_info[0].__name__ if record.exc_info[0] else None,
                "message": _sanitize_log_message(str(record.exc_info[1])) if record.exc_info[1] else None,
                "trace": [_sanitize_log_message(line) for line in traceback.format_exception(*record.exc_info)]
            }
        # Harvest extras
        extras: dict[str, Any] = {}
        for k, v in record.__dict__.items():
            if k not in RESERVED_LOG_RECORD_KEYS:
                extras[k] = v
        if extras:
            base["extra"] = _maybe_redact_mapping(extras)
        # Third-party records can carry opaque objects (for example a WebSocket
        # connection). Never call their repr or fall into logging's raw-args
        # stderr error handler when serializing otherwise valid diagnostics.
        return json.dumps(base, ensure_ascii=False, default=lambda value: f"<{type(value).__name__}>")

# ----------------------------------------------------------------------
# Pretty, emoji-enhanced console formatter for developers
# ----------------------------------------------------------------------
_LEVEL_COLORS = {
    "DEBUG": "\x1b[38;5;244m",   # gray
    "INFO": "\x1b[38;5;39m",    # blue
    "WARNING": "\x1b[38;5;214m", # orange
    "ERROR": "\x1b[38;5;196m",   # red
    "CRITICAL": "\x1b[48;5;196m\x1b[97m", # white on red
}
_RESET = "\x1b[0m"

def _pick_emoji(record: logging.LogRecord) -> str:
    name = (record.name or "").lower()
    msg = (record.getMessage() or "").lower()
    level = record.levelname.upper()
    # Category-based
    if name.startswith("chat.") or "conversation" in msg:
        return "💬"
    if name.startswith("performance.") or "performance" in msg or "duration" in msg:
        return "⏱️"
    if name.startswith("token.") or "token" in msg:
        return "🪙"
    if "websocket" in name or "transport" in name or "mon" in msg:
        return "🔌"
    if "workflow" in name:
        return "🧩"
    if "event_dispatcher" in name or "business_event" in msg:
        return "🎯"
    # Level-based fallback
    return {"DEBUG": "🐛", "INFO": "ℹ️", "WARNING": "⚠️", "ERROR": "❌", "CRITICAL": "🚨"}.get(level, "•")

# ----------------------------------------------------------------------
# Message sanitization helper (tenant/client IDs, GUIDs from msal noise)
# ----------------------------------------------------------------------
_GUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
# Common secret/value redaction patterns in log messages (not just extras)
# 1) JSON-like key/value pairs: api_key, token, secret, password, authorization, clientSecret, etc.
_JSON_SECRET_KV_RE = re.compile(
    r"((?:[\"'])?\b(?:api[_-]?key|authorization|secret|password|(?:access[_-]|refresh[_-]|id[_-])?token|client[_-]?secret|accountkey)\b(?:[\"'])?\s*[:=]\s*[\"']?)([^\"'\s,;}&]+)([\"']?)",
    re.IGNORECASE,
)
# 2) Bearer tokens
_BEARER_RE = re.compile(r"(Bearer\s+)([A-Za-z0-9._\-~+/=]+)", re.IGNORECASE)
# Access logs include rejected URLs before the application can authenticate.
_QUERY_KV_RE = re.compile(r"([?&])([^=&#\s\"']+)=([^&#\s\"']*)")
_QUERY_SECRET_KEYS = {"access_token", "refresh_token", "id_token", "token"}
# The marker and credential may arrive in separate repeated protocol headers.
_WS_PROTOCOL_HEADER_RE = re.compile(r"(\bsec-websocket-protocol\s*:\s*)[^\r\n]*", re.IGNORECASE)
# Browser WebSocket auth uses this public marker followed by encoded bearer data.
_WS_BEARER_RE = re.compile(r"(\bmozaiks\.bearer\.v1\s*,\s*)([^,\s\"'\]]+)", re.IGNORECASE)
# 3) sk- style OpenAI keys
_OPENAI_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")
_GITHUB_TOKEN_RE = re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")
# 4) Mongo connection strings with credentials
_MONGO_RE = re.compile(r"(mongodb\+srv://)([^:@/]+):([^@/]+)(@)", re.IGNORECASE)
# 5) Azure Storage connection string AccountKey
_AZURE_ACC_KEY_RE = re.compile(r"(AccountKey=)([^;]+)(;)", re.IGNORECASE)

def _sanitize_log_message(message: str, *, max_length: int | None = None) -> str:
    if not isinstance(message, str) or not message:
        return message
    # Redact GUIDs that appear in Azure tenant / client logs
    msg = _GUID_RE.sub(lambda m: m.group(0)[:4] + "***REDACTED***" + m.group(0)[-4:], message)
    msg = _QUERY_KV_RE.sub(
        lambda m: m.group(1) + m.group(2) + "=***REDACTED***"
        if unquote(m.group(2)).lower() in _QUERY_SECRET_KEYS else m.group(0), msg,
    )
    msg = _WS_PROTOCOL_HEADER_RE.sub(lambda m: m.group(1) + "***REDACTED***", msg)
    msg = _WS_BEARER_RE.sub(lambda m: m.group(1) + "***REDACTED***", msg)
    # Redact api keys, tokens and secrets in JSON-ish text
    msg = _JSON_SECRET_KV_RE.sub(lambda m: m.group(1) + "***REDACTED***" + m.group(3), msg)
    # Redact common bearer tokens
    msg = _BEARER_RE.sub(lambda m: m.group(1) + "***REDACTED***", msg)
    # Redact OpenAI keys while keeping a short prefix/suffix for diagnostics.
    msg = _OPENAI_SK_RE.sub(
        lambda m: m.group(0)[:6] + "***REDACTED***" + m.group(0)[-4:],
        msg,
    )
    # Redact GitHub OAuth/personal access tokens when third-party client logs
    # include an Authorization value outside the standard Bearer form.
    msg = _GITHUB_TOKEN_RE.sub("***REDACTED***", msg)
    # Redact credentials in Mongo URIs
    msg = _MONGO_RE.sub(lambda m: m.group(1) + "***:***" + m.group(4), msg)
    # Redact Azure Storage AccountKey
    msg = _AZURE_ACC_KEY_RE.sub(lambda m: m.group(1) + "***REDACTED***" + m.group(3), msg)
    # Respect optional length cap for safety while allowing full logs when unset
    limit = LOG_MESSAGE_TRUNCATE_LIMIT if max_length is None else max_length
    if limit and len(msg) > limit:
        msg = msg[:limit] + "...<truncated>"
    return msg

class PrettyConsoleFormatter(logging.Formatter):
    """Human-friendly console formatter with emojis, colors, and file context.

    Format:  HH:MM:SS.mmm [LEVEL] EMOJI logger  msg  (file.py:123 func)
    Includes select extras (chat_id, workflow_name, app_id) inline.
    """
    def __init__(self, no_color: bool | None = None, *, max_length: int | None = None):
        super().__init__(datefmt="%H:%M:%S")
        env_no_color = os.getenv("NO_COLOR", "0").lower() in ("1", "true", "yes")
        self.no_color = env_no_color if no_color is None else bool(no_color)
        self._max_length_override = max_length

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created).strftime("%H:%M:%S.%f")[:-3]
        level = record.levelname
        emoji = _pick_emoji(record)
        color = _LEVEL_COLORS.get(level, "") if not self.no_color else ""
        reset = _RESET if color else ""
        logger_name = record.name
        msg = _sanitize_log_message(record.getMessage(), max_length=self._max_length_override)
        file = getattr(record, "filename", "")
        line = record.lineno
        func = record.funcName
        # Pull a few common context keys into the line if present
        extras = []
        for k in ("workflow_name", "chat_id", "app_id", "agent_name", "transport_type"):
            v = getattr(record, k, None)
            if v is not None:
                extras.append(f"{k}={v}")
        extra_str = f" | {' '.join(extras)}" if extras else ""
        base = f"{ts} [{color}{level:>5}{reset}] {emoji} {logger_name} - {msg}{extra_str}  ({file}:{line} {func})"
        if record.exc_info:
            base += "\n" + _sanitize_log_message("".join(traceback.format_exception(*record.exc_info)).rstrip())
        return base

# ----------------------------------------------------------------------
# Generic keyword / level filter
# ----------------------------------------------------------------------
class KeywordFilter(logging.Filter):
    """
    Keep the record if it contains *any* of the supplied keywords
    (case-insensitive) and optionally satisfies a minimum level.
    Can also exclude records containing certain keywords.
    """
    def __init__(
        self,
        keywords: Sequence[str] = (),
        exclude_keywords: Sequence[str] = (),
        *,
        min_level: int | None = None,
    ):
        super().__init__()
        self.kw = tuple(k.lower() for k in keywords)
        self.ex = tuple(k.lower() for k in exclude_keywords)
        self.min = min_level

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: D401
        if self.min and record.levelno < self.min:
            return False
        msg = record.getMessage().lower()
        name = record.name.lower()
        if self.ex and any(k in msg or k in name for k in self.ex):
            return False
        if not self.kw:
            return True
        return any(k in msg or k in name for k in self.kw)


class AgentConversationFilter(logging.Filter):
    """Keep safe agent summaries while gating full prompt transcripts."""

    def __init__(self, *, allow_full_transcripts: bool) -> None:
        super().__init__()
        self.allow_full_transcripts = bool(allow_full_transcripts)

    def filter(self, record: logging.LogRecord) -> bool:
        scope = str(getattr(record, "agent_transcript_scope", "") or "").strip().lower()
        if scope in {"full", "system_prompt", "prompt"} and not self.allow_full_transcripts:
            return False
        return True

# ----------------------------------------------------------------------
# Handler factory
# ----------------------------------------------------------------------
class SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that keeps writing if rollover is temporarily locked.

    Windows file watchers, editors, or sync clients can briefly lock a log file
    during rollover. The standard handler drops the current record when that
    happens. This handler backs off rollover attempts for a short interval and
    writes the record to the active file instead.
    """

    def __init__(self, *args, rollover_retry_seconds: float = 30.0, **kwargs):
        super().__init__(*args, **kwargs)
        self.rollover_retry_seconds = max(float(rollover_retry_seconds), 0.0)
        self._next_rollover_retry_at = 0.0

    def shouldRollover(self, record: logging.LogRecord) -> int:
        if self._next_rollover_retry_at and perf_counter() < self._next_rollover_retry_at:
            return 0
        return super().shouldRollover(record)

    def doRollover(self) -> None:
        try:
            super().doRollover()
            self._next_rollover_retry_at = 0.0
        except OSError as exc:
            if not isinstance(exc, PermissionError) and getattr(exc, "winerror", None) not in (32, 33):
                raise
            self._next_rollover_retry_at = perf_counter() + self.rollover_retry_seconds
            if self.stream is None or self.stream.closed:
                self.stream = self._open()


def _make_handler(
    path: Path,
    level: int,
    formatter: logging.Formatter,
    *,
    log_filter: logging.Filter | None,
    max_bytes: int,
    backup_count: int,
) -> logging.Handler:
    """Return a RotatingFileHandler with common defaults pre-applied."""
    h = SafeRotatingFileHandler(
        path,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding='utf-8',
    )
    h.setLevel(level)
    h.setFormatter(formatter)
    h.addFilter(log_filter) if log_filter else None
    return h


def _close_logger_handlers(logger: logging.Logger) -> None:
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.flush()
        except Exception:
            pass
        try:
            handler.close()
        except Exception:
            pass


def _reset_named_logger_state(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    _close_logger_handlers(logger)
    logger.setLevel(logging.NOTSET)
    logger.propagate = True
    return logger

# Global flag to prevent duplicate logging setup
_logging_initialized = False

# ----------------------------------------------------------------------
# Public configuration function
# ----------------------------------------------------------------------
def setup_logging(
    *,
    chat_level: str = "INFO",
    console_level: str = "INFO",
    max_file_size: int = 10*1024*1024,      # 10 MB
    backup_count: int  = 5,
) -> None:
    """
    Configure root logger with two rotating file handlers (chat + workflows) + console.
    Prevents duplicate initialization with global flag.
    """
    global _logging_initialized
    if _logging_initialized:
        return
    _logging_initialized = True

    # Optional clearing of existing log files
    cleared_files: list[str] = []
    clear_flag = os.getenv("CLEAR_LOGS_ON_START", "0").lower() in ("1","true","yes","on")
    cleared_runtime_artifacts: dict[str, int] = {"agent_outputs": 0, "workflow_converter": 0}
    if clear_flag:
        # Build a list of known log artifacts to clear on startup in development
        to_clear: list[Path] = []
        # 1) Main app log
        to_clear.append(MAIN_LOG_FILE)
        # 2) AG2 runtime artifacts
        # If a custom file path is configured, include it
        ag2_env_path = os.getenv("AG2_RUNTIME_LOG_FILE")
        if ag2_env_path:
            p = Path(ag2_env_path).expanduser()
            if not p.is_absolute():
                p = (LOGS_DIR / Path(ag2_env_path).name)
            to_clear.append(p)
        # Include common defaults for both file and sqlite modes
        to_clear.append(LOGS_DIR / "ag2_runtime.log")
        to_clear.append(LOGS_DIR / "ag2_runtime.db")

        # Attempt removal of each target, ignore failures
        for path in to_clear:
            try:
                if path.exists() and path.is_file():
                    path.unlink()
                    cleared_files.append(str(path))
            except Exception:
                # Non-fatal; continue clearing others
                pass

    if should_clear_runtime_artifacts_on_start():
        cleared_runtime_artifacts = clear_runtime_artifacts()

    root = logging.getLogger()
    _close_logger_handlers(root)
    root.setLevel(logging.DEBUG)
    # Choose file formatter based on env; console remains pretty
    file_fmt = ProductionJSONFormatter() if LOGS_AS_JSON else PrettyConsoleFormatter(no_color=True)
    console_fmt = PrettyConsoleFormatter()
    
    # Single file handler for everything  
    file_handler = _make_handler(
        MAIN_LOG_FILE, 
        getattr(logging, chat_level.upper()), 
        file_fmt, 
        log_filter=None, 
        max_bytes=max_file_size, 
        backup_count=backup_count
    )
    root.addHandler(file_handler)
    ch = logging.StreamHandler()
    ch.setLevel(getattr(logging, console_level.upper()))
    ch.setFormatter(console_fmt)
    root.addHandler(ch)
    
    agent_messages_logger = _reset_named_logger_state("mozaiks.workflow.agent_messages")
    agent_messages_logger.setLevel(logging.INFO)
    transcripts_enabled = agent_transcript_logging_enabled()
    agent_conv_handler = _make_handler(
        LOGS_DIR / "agent_conversations.log",
        logging.INFO,
        PrettyConsoleFormatter(no_color=True, max_length=0),
        log_filter=AgentConversationFilter(allow_full_transcripts=transcripts_enabled),
        max_bytes=max_file_size,
        backup_count=backup_count,
    )
    agent_messages_logger.addHandler(agent_conv_handler)
    # Full prompts are intentionally not sent to the root sink.
    agent_messages_logger.propagate = False
    agent_messages_logger.info(
        "AGENT_CONVERSATION_LOG_READY full_transcripts=%s",
        transcripts_enabled,
        extra={"agent_transcript_scope": "summary"},
    )
    
    for noisy in ("openai","httpx","urllib3","azure","motor","pymongo","uvicorn.access","msal","autogen","autogen.logger.file_logger"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger(__name__).info(
        "Logging initialized",
        extra={
            "logs_dir": str(LOGS_DIR),
            "files_as_json": LOGS_AS_JSON,
            "file_extension": ".log",
            "file_format": "jsonl" if LOGS_AS_JSON else "pretty",
            "agent_transcript_logging_enabled": transcripts_enabled,
            "cleared_on_start": clear_flag,
            "cleared_files_count": len(cleared_files),
            "cleared_agent_outputs_count": cleared_runtime_artifacts["agent_outputs"],
            "cleared_workflow_converter_count": cleared_runtime_artifacts["workflow_converter"],
        },
    )
    if clear_flag and cleared_files:
        logging.getLogger(__name__).info(
            "Cleared existing log files", extra={"cleared_files": cleared_files}
        )
    if any(cleared_runtime_artifacts.values()):
        logging.getLogger(__name__).info(
            "Cleared runtime artifact files",
            extra={"cleared_runtime_artifacts": cleared_runtime_artifacts},
        )
    

# Public getters -----------------------------------------------------
# Enhanced core module loggers
def get_core_logger(module_name: str) -> logging.Logger:
    """Get a logger for a specific core module file.
    
    Args:
        module_name: Name of the module (e.g., 'persistence_manager', 'simple_transport')
                    or full path like 'core.data.persistence_manager'
    
    Returns:
        Logger configured for the specified core module
    """
    if module_name.startswith('core.'):
        logger_name = module_name
    else:
        # Auto-detect the module category based on common patterns
        if module_name in ['models', 'persistence_manager']:
            logger_name = f"core.data.{module_name}"
        elif module_name in ['unified_event_dispatcher']:
            logger_name = f"core.events.{module_name}"
        elif module_name in ['performance_manager', 'realtime_token_logger']:
            logger_name = f"core.observability.{module_name}"
        elif module_name in ['simple_transport']:
            logger_name = f"core.transport.{module_name}"
        elif module_name in ['agents', 'agent_tools', 'context_variables', 'handoffs', 
                            'hooks_loader', 'llm_config', 'orchestration_patterns', 'structured_outputs',
                            'termination_handler', 'ui_tools', 'workflow_manager']:
            logger_name = f"core.workflow.{module_name}"
        elif module_name == 'core_config':
            logger_name = f"core.{module_name}"
        else:
            logger_name = f"core.{module_name}"
    
    return logging.getLogger(logger_name)

# Context logger -----------------------------------------------------
class ContextLogger:
    def __init__(self, base: logging.Logger, ctx: dict[str, Any]):
        self._base = base
        self._ctx = _filter_reserved_log_keys(ctx)

    def _log(self, lvl, msg, *args, **extra):
        exc_info = extra.pop("exc_info", None)
        stack_info = extra.pop("stack_info", None)
        stacklevel = extra.pop("stacklevel", None)
        merged = _filter_reserved_log_keys({**self._ctx, **extra})
        log_kwargs: dict[str, Any] = {"extra": _maybe_redact_mapping(merged)}
        if exc_info is not None:
            log_kwargs["exc_info"] = exc_info
        if stack_info is not None:
            log_kwargs["stack_info"] = stack_info
        if stacklevel is not None:
            log_kwargs["stacklevel"] = stacklevel
        self._base.log(lvl, msg, *args, **log_kwargs)

    def info(self, msg, *args, **extra):
        self._log(logging.INFO, msg, *args, **extra)

    def debug(self, msg, *args, **extra):
        self._log(logging.DEBUG, msg, *args, **extra)

    def warning(self, msg, *args, **extra):
        self._log(logging.WARNING, msg, *args, **extra)

    def error(self, msg, *args, **extra):
        self._log(logging.ERROR, msg, *args, **extra)

    def exception(self, msg, *args, exc_info=True, **extra):
        self._log(logging.ERROR, msg, *args, exc_info=exc_info, **extra)


def get_workflow_logger(
    workflow_name: str | None = None,
    chat_id: str | None = None,
    app_id: str | None = None,
    *,
    base_logger: logging.Logger | None = None,
    **context,
):
    ctx = {k:v for k,v in {"workflow_name":workflow_name, "chat_id":chat_id, "app_id":app_id}.items() if v}
    ctx.update(context)
    logger = base_logger or logging.getLogger("mozaiks.workflow")
    return ContextLogger(logger, ctx)

# Environment presets ------------------------------------------------
def setup_production_logging(): setup_logging(chat_level="INFO", console_level="WARNING", max_file_size=50*1024*1024, backup_count=10)

def setup_development_logging(): setup_logging(chat_level="DEBUG", console_level="INFO")
