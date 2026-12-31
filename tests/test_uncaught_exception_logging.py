import logging
import os
import sys
import threading

import pytest

from module.logger import log, log_uncaught_exceptions


class _Records(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def records(monkeypatch):
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    handler = _Records()
    log.addHandler(handler)
    yield handler.records
    log.removeHandler(handler)


def test_exception_in_qt_slot_is_written_to_log(records):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    qapp = QApplication.instance() or QApplication([])

    def slot():
        raise ValueError("bad setting")

    log_uncaught_exceptions()
    QTimer.singleShot(0, slot)
    QTimer.singleShot(50, qapp.quit)
    qapp.exec()

    [record] = records
    assert record.levelno == logging.CRITICAL
    assert record.exc_info[1].args == ("bad setting",)


def test_exception_in_background_thread_is_written_to_log(records):
    def work():
        raise RuntimeError("thread died")

    log_uncaught_exceptions()
    thread = threading.Thread(target=work, name="socket-server")
    thread.start()
    thread.join()

    [record] = records
    assert record.exc_info[1].args == ("thread died",)
    assert "socket-server" in record.getMessage()
