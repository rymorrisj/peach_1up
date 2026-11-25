"""Destructive-operation audit lines reach the backend handlers (app.log) at
production settings, where every get_logger logger is capped at ERROR."""

import logging

from backend.models.user import UserItem


class _Collect(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.INFO)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


def _capture(monkeypatch):
    monkeypatch.setenv("PEACH_ENV", "production")
    handler = _Collect()
    parent = logging.getLogger("backend")
    parent.addHandler(handler)
    return parent, handler


def test_log_delete_is_emitted_in_production(monkeypatch):
    from backend.service.media.delete import log_delete

    parent, handler = _capture(monkeypatch)
    try:
        log_delete(UserItem(id=7, name="Deleter"), "game_item_bundle", 5, ["a.iso", "b.iso"])
    finally:
        parent.removeHandler(handler)

    lines = [r.getMessage() for r in handler.records]
    assert lines == ["Destructive operation: user 7 deleted game_item_bundle 5, 2 file(s) removed from disk"]


def test_other_loggers_keep_the_production_error_cap(monkeypatch):
    from backend.core.logger import get_logger

    parent, handler = _capture(monkeypatch)
    try:
        get_logger("backend.service.some_module").info("operational chatter")
    finally:
        parent.removeHandler(handler)

    assert handler.records == []
