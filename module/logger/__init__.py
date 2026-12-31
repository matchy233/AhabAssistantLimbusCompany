import logging
import sys
import threading

# "AALC" logger 的 handler（控制台/文件/UI 面板）由入口构造 module.logger.my_log.Logger() 时挂上。
# 这里只按名取它、不构造，所以业务模块 `from module.logger import log` 不会顺带把 GUI 拉进来。
# Logger 和 ui_log_dispatcher（带 Qt）由入口/UI 自己 `from module.logger.my_log import ...`。
log = logging.getLogger("AALC")


def log_uncaught_exceptions() -> None:
    # 打包版 console=False 时 sys.stderr 为 None，Qt 槽函数里没接住的异常默认会被丢弃且程序照常运行
    def on_main(exc_type, exc, tb):
        log.critical("未捕获的异常", exc_info=(exc_type, exc, tb))

    def on_thread(args):
        log.critical(
            f"线程 {args.thread.name} 未捕获的异常", exc_info=(args.exc_type, args.exc_value, args.exc_traceback)
        )

    sys.excepthook = on_main
    threading.excepthook = on_thread


__all__ = ["log", "log_uncaught_exceptions"]
