"""
DataFlow Agent Logger Module

支持三种日志模式：
1. single: 单一文件模式（默认），所有日志写入同一文件
2. timestamp: 时间戳模式，每次运行生成带时间戳的日志文件
3. task: 任务级别模式，每个任务单独一个日志文件

环境变量：
- DATAFLOW_LOG_MODE: 日志模式 (single/timestamp/task)，默认 single
- DATAFLOW_LOG_FILE: 日志文件名（single 模式），默认 dataflow_agent.log
- DATAFLOW_LOG_DIR: 日志目录，默认当前目录
- DATAFLOW_LOG_LEVEL: 日志级别，默认 INFO
- DATAFLOW_LOG_FILE_LEVEL: 文件日志级别，默认 DEBUG
"""
import logging
import os
from datetime import datetime
from logging.handlers import RotatingFileHandler
from typing import Optional
from pathlib import Path

MAX_LOG_SIZE = 10 * 1024 * 1024
BACKUP_COUNT = 5
SUCCESS_LEVEL_NUM = 25

COLOR_MAP = {
    "DEBUG": "\033[46m\033[30m",
    "INFO": "\033[32m",
    "SUCCESS": "\033[93m",
    "WARNING": "\033[33m",
    "ERROR": "\033[31m",
    "CRITICAL": "\033[41m\033[37m",
    "RESET": "\033[0m",
}

FIELD_COLORS = {
    "time": "\033[90m",
    "name": "\033[35m",
    "location": "\033[96m",
    "task_id": "\033[36m",
}

if not hasattr(logging, 'SUCCESS'):
    logging.addLevelName(SUCCESS_LEVEL_NUM, "SUCCESS")
    def success(self, message, *args, **kwargs):
        if self.isEnabledFor(SUCCESS_LEVEL_NUM):
            self._log(SUCCESS_LEVEL_NUM, message, args, **kwargs)
    logging.Logger.success = success


def _get_log_level() -> str:
    return os.getenv("DATAFLOW_LOG_LEVEL", "INFO").upper()


def _get_log_file_level() -> str:
    return os.getenv("DATAFLOW_LOG_FILE_LEVEL", "DEBUG").upper()


def _get_log_dir() -> str:
    return os.getenv("DATAFLOW_LOG_DIR", ".")


def _get_log_file() -> str:
    return os.getenv("DATAFLOW_LOG_FILE", "dataflow_agent.log")


def _get_log_mode() -> str:
    return os.getenv("DATAFLOW_LOG_MODE", "single").lower()


class ColorFormatter(logging.Formatter):
    def format(self, record):
        level_name = record.levelname
        level_color = COLOR_MAP.get(level_name, "")
        reset = COLOR_MAP["RESET"]
        
        asctime = self.formatTime(record, self.datefmt)
        levelname = record.levelname
        name = record.name
        filename = record.filename
        lineno = record.lineno
        message = record.getMessage()
        
        task_id = getattr(record, 'task_id', None)
        task_str = f"{FIELD_COLORS['task_id']}[{task_id}]{reset} " if task_id else ""
        
        formatted = (
            f"{FIELD_COLORS['time']}{asctime}{reset} | "
            f"{level_color}{levelname:<8}{reset} | "
            f"{task_str}"
            f"{FIELD_COLORS['name']}{name}{reset} | "
            f"{FIELD_COLORS['location']}{filename}:{lineno}{reset} | "
            f"{level_color}{message}{reset}"
        )
        
        return formatted


class PlainFormatter(logging.Formatter):
    def format(self, record):
        record.levelname = record.levelname.ljust(8)
        return super().format(record)


class TaskIdFilter(logging.Filter):
    def __init__(self, task_id: Optional[str] = None):
        super().__init__()
        self.task_id = task_id
    
    def filter(self, record):
        if self.task_id and not hasattr(record, 'task_id'):
            record.task_id = self.task_id
        return True


def _is_windows_file_lock_error(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        return getattr(exc, "winerror", None) == 32
    return False


class SafeRotatingFileHandler(RotatingFileHandler):
    """
    A Windows-friendly rotating handler.

    When multiple local processes share the default log file, log rotation can
    fail with WinError 32 because another process still holds the file handle.
    Instead of surfacing noisy traceback spam through logging.handleError(),
    switch this process to a pid-scoped fallback file and continue emitting.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._switched_to_process_local = False

    def _process_local_path(self) -> str:
        base = Path(self.baseFilename)
        return str(base.with_name(f"{base.stem}.pid{os.getpid()}{base.suffix}"))

    def _switch_to_process_local_file(self) -> None:
        if self._switched_to_process_local:
            return
        new_path = self._process_local_path()
        if os.path.abspath(new_path) == os.path.abspath(self.baseFilename):
            self._switched_to_process_local = True
            return
        if self.stream:
            self.stream.close()
            self.stream = None
        Path(new_path).parent.mkdir(parents=True, exist_ok=True)
        self.baseFilename = os.path.abspath(new_path)
        self.stream = self._open()
        self._switched_to_process_local = True

    def emit(self, record):
        try:
            if self.shouldRollover(record):
                try:
                    self.doRollover()
                except Exception as exc:
                    if not _is_windows_file_lock_error(exc):
                        raise
                    self._switch_to_process_local_file()
            logging.FileHandler.emit(self, record)
        except Exception:
            self.handleError(record)


def _ensure_log_dir():
    log_dir = _get_log_dir()
    if log_dir and not os.path.exists(log_dir):
        os.makedirs(log_dir, exist_ok=True)


def _get_log_filepath(task_id: Optional[str] = None) -> str:
    _ensure_log_dir()
    
    log_mode = _get_log_mode()
    log_dir = _get_log_dir()
    log_file = _get_log_file()
    
    if log_mode == "task" and task_id:
        filename = f"task_{task_id}.log"
    elif log_mode == "timestamp":
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"dataflow_{timestamp}.log"
    else:
        filename = log_file
    
    return os.path.join(log_dir, filename)


def _create_handlers(log_file: str, task_id: Optional[str] = None):
    log_level = _get_log_level()
    file_level = _get_log_file_level()
    
    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(log_level)
    color_formatter = ColorFormatter(datefmt="%Y-%m-%d %H:%M:%S")
    stream_handler.setFormatter(color_formatter)
    if task_id:
        stream_handler.addFilter(TaskIdFilter(task_id))

    file_handler = SafeRotatingFileHandler(
        log_file, 
        maxBytes=MAX_LOG_SIZE, 
        backupCount=BACKUP_COUNT, 
        encoding="utf-8"
    )
    file_handler.setLevel(file_level)
    plain_formatter = PlainFormatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(filename)s:%(lineno)d | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )
    file_handler.setFormatter(plain_formatter)
    if task_id:
        file_handler.addFilter(TaskIdFilter(task_id))
    
    return [stream_handler, file_handler]


_loggers = {}


def get_logger(name: str = "dataflow_agent") -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        log_file = _get_log_filepath()
        handlers = _create_handlers(log_file)
        for handler in handlers:
            logger.addHandler(handler)
        logger.setLevel(_get_log_level())
        logger.propagate = False
    return logger


def get_task_logger(task_id: str, name: str = "dataflow_agent") -> logging.Logger:
    logger_name = f"{name}.task_{task_id}"
    
    if logger_name in _loggers:
        return _loggers[logger_name]
    
    logger = logging.getLogger(logger_name)
    if not logger.handlers:
        log_file = _get_log_filepath(task_id)
        handlers = _create_handlers(log_file, task_id)
        for handler in handlers:
            logger.addHandler(handler)
        logger.setLevel(_get_log_level())
        logger.propagate = False
    
    _loggers[logger_name] = logger
    return logger


def setup_logging(
    log_path: str = None,
    console_level: str = None,
    file_level: str = None,
    force: bool = False,
):
    """
    主应用日志初始化（必须在 get_logger() 被大量使用前调用！）
    
    Args:
        log_path: 日志文件路径
        console_level: 控制台日志级别
        file_level: 文件日志级别
        force: 是否强制重新配置
    """
    log_path = log_path or os.path.join(_get_log_dir(), _get_log_file())
    console_level = (console_level or _get_log_level()).upper()
    file_level = (file_level or _get_log_file_level()).upper()

    log_dir = os.path.dirname(log_path)
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)

    root = logging.getLogger()

    if root.handlers and not force:
        logging.warning("Root logger already configured. Skip setup_logging.")
        return

    if force:
        for h in root.handlers[:]:
            root.removeHandler(h)

    root_level = min(
        getattr(logging, console_level, logging.INFO),
        getattr(logging, file_level, logging.DEBUG)
    )
    root.setLevel(root_level)

    console_handler = logging.StreamHandler()
    console_handler.setLevel(console_level)
    console_handler.setFormatter(ColorFormatter(datefmt="%Y-%m-%d %H:%M:%S"))

    file_handler = SafeRotatingFileHandler(
        log_path,
        maxBytes=MAX_LOG_SIZE,
        backupCount=BACKUP_COUNT,
        encoding="utf-8"
    )
    file_handler.setLevel(file_level)
    file_handler.setFormatter(PlainFormatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(filename)s:%(lineno)d | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    ))

    root.addHandler(console_handler)
    root.addHandler(file_handler)

    logging.info(f"Logging initialized. Console: {console_level}, File: {file_level} -> {log_path}")


def setup_timestamp_logger(name: str = "dataflow_agent") -> logging.Logger:
    os.environ["DATAFLOW_LOG_MODE"] = "timestamp"
    return get_logger(name)


def setup_task_logger(task_id: str, name: str = "dataflow_agent") -> logging.Logger:
    return get_task_logger(task_id, name)


def get_current_log_path() -> str:
    """获取当前生效的日志文件路径（从 root handler 中提取）"""
    for handler in logging.getLogger().handlers:
        if isinstance(handler, RotatingFileHandler):
            return handler.baseFilename
    return os.path.join(_get_log_dir(), _get_log_file())


def switch_log_file(
    new_log_path: str,
    console_level: str = None,
    file_level: str = None,
    max_bytes: int = MAX_LOG_SIZE,
    backup_count: int = BACKUP_COUNT,
) -> None:
    """
    动态切换日志文件路径（不影响 console handler）
    适用于 per-task/per-request 场景
    """
    console_level = (console_level or _get_log_level()).upper()
    file_level = (file_level or _get_log_file_level()).upper()

    log_dir = os.path.dirname(new_log_path)
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)

    root = logging.getLogger()

    for handler in root.handlers[:]:
        if isinstance(handler, RotatingFileHandler):
            handler.close()
            root.removeHandler(handler)

    new_handler = SafeRotatingFileHandler(
        new_log_path,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8"
    )
    new_handler.setLevel(file_level)
    new_handler.setFormatter(PlainFormatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(filename)s:%(lineno)d | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    ))

    root.addHandler(new_handler)

    for h in root.handlers:
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler):
            h.setLevel(console_level)

    logging.info(f"Switched log file to: {new_log_path}")


def suppress_noisy_loggers():
    """压制常见第三方库的冗余日志"""
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)
    logging.getLogger("openai").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)
    logging.getLogger("watchfiles").setLevel(logging.WARNING)
    logging.getLogger("fsspec").setLevel(logging.WARNING)


log = get_logger()
