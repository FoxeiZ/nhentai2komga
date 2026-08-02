import logging
import os
import sys

from ..config import Config

__all__ = ("configure_uvicorn_logging", "get_logger")

RESET = "\033[0m"
DIM = "\033[2m"
LEVEL_COLORS = {
    logging.DEBUG: "\033[36m",
    logging.INFO: "\033[32m",
    logging.WARNING: "\033[33m",
    logging.ERROR: "\033[31m",
    logging.CRITICAL: "\033[1;31m",
}


def _supports_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    return hasattr(sys.stderr, "isatty") and sys.stderr.isatty()


class ColorFormatter(logging.Formatter):
    def __init__(
        self,
        fmt: str = "%(asctime)s - %(levelname)s - %(name)s - %(message)s",
        use_colors: bool | None = None,
    ):
        super().__init__(fmt=fmt)
        self._use_colors = use_colors if use_colors is not None else _supports_color()

    def format(self, record: logging.LogRecord) -> str:
        if not self._use_colors:
            return super().format(record)

        saved_levelname = record.levelname
        saved_name = record.name

        level_color = LEVEL_COLORS.get(record.levelno, "")
        record.levelname = f"{level_color}{record.levelname:<8}{RESET}"
        record.name = f"{DIM}{record.name}{RESET}"

        result = super().format(record)

        record.levelname = saved_levelname
        record.name = saved_name
        return result


def get_logger(
    name: str,
    level: str | int = Config.log_level,
) -> logging.Logger:
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger

    handler = logging.StreamHandler()
    handler.setFormatter(ColorFormatter())

    logger.setLevel("DEBUG" if Config.debug else level or "INFO")
    logger.addHandler(handler)
    logger.propagate = False
    return logger


def configure_uvicorn_logging() -> None:
    """reconfigure uvicorn loggers to use the same formatter as the application.
    safe to call even when not running under uvicorn -- if the loggers have no
    handlers, this is a no-op.
    """
    formatter = ColorFormatter()
    for name in ("uvicorn", "uvicorn.access"):
        uv_logger = logging.getLogger(name)
        for handler in uv_logger.handlers:
            handler.setFormatter(formatter)
