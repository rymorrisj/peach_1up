"""Destructive-operation audit lines reach the backend handlers (app.log) at
production settings, where every get_logger logger is capped at ERROR."""

import logging

import pytest

from backend.models.user import UserItem
from backend.tests.test_normalise_path import app_root  # noqa: F401, shared fixture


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


def test_app_path_refusal_is_emitted_in_production(monkeypatch, app_root):  # noqa: F811
    from fastapi import HTTPException

    from backend.service.utils.path_utils import reject_protected_path

    parent, handler = _capture(monkeypatch)
    try:
        with pytest.raises(HTTPException):
            reject_protected_path(app_root / ".env")
    finally:
        parent.removeHandler(handler)

    assert [(r.name, r.levelno) for r in handler.records] == [("backend.audit", logging.WARNING)]
    assert repr(str(app_root / ".env")) in handler.records[0].getMessage()


def test_other_loggers_keep_the_production_error_cap(monkeypatch):
    from backend.core.logger import get_logger

    parent, handler = _capture(monkeypatch)
    try:
        get_logger("backend.service.some_module").info("operational chatter")
    finally:
        parent.removeHandler(handler)

    assert handler.records == []
