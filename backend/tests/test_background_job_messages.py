"""A background job's failure message is fixed text, never the exception's: no
SQL, bound parameters, filesystem path or hidden title can reach a client
through jobs.fail. Covers the shared runner behind the three upload finalizers
and the server-side path import."""

from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import StaticPool
from sqlmodel import create_engine

from backend.core import database as database_mod
from backend.core import jobs

SECRET_PATH = r"C:\secret\library\hidden.iso"
LEAKS = ("INSERT INTO", "secret_table", "Hidden Title", "secret", "hidden.iso")

RAISED = {
    "oserror": lambda: OSError(5, "device went away", SECRET_PATH),
    "database": lambda: OperationalError(
        "INSERT INTO secret_table (name) VALUES (?)", ("Hidden Title",), Exception("x")
    ),
    "value": lambda: ValueError(f"Cannot read {SECRET_PATH} for Hidden Title"),
}


@pytest.fixture(autouse=True)
def _engine(monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    monkeypatch.setattr(database_mod, "get_engine", lambda: engine)
    jobs._jobs.clear()
    yield
    jobs._jobs.clear()


def _failing_upload(module_name, monkeypatch, tmp_path, exc):
    """Run one upload finalizer whose reassemble step raises *exc*."""
    from backend.service.uploads import core as cu
    from backend.service.uploads import software_apps, software_games, software_media

    module = {"games": software_games, "apps": software_apps, "media": software_media}[module_name]

    def _raise(upload_id, root, job_id=None):
        raise exc

    monkeypatch.setattr(cu, "reassemble", _raise)
    job_id = jobs.create("upload", user_id=1)
    module.finalize_background("u1", str(tmp_path), job_id)
    return job_id


def _failing_path_import(monkeypatch, tmp_path, exc):
    from backend.service.games import path_import

    games_root = tmp_path / "games"
    source = games_root / "doom"
    source.mkdir(parents=True)

    def _raise(*args, **kwargs):
        raise exc

    monkeypatch.setattr(path_import.lib_svc, "_ingest_media_entry", _raise)
    job_id = jobs.create("upload", user_id=1)
    path_import.import_background(str(source), "Doom", str(games_root), job_id, delete_original=False)
    return job_id


def _run(kind, monkeypatch, tmp_path, exc):
    if kind == "path_import":
        return _failing_path_import(monkeypatch, tmp_path, exc)
    return _failing_upload(kind, monkeypatch, tmp_path, exc)


@pytest.mark.parametrize("raised", sorted(RAISED))
@pytest.mark.parametrize("kind", ["games", "apps", "media", "path_import"])
def test_unexpected_failures_reach_the_job_as_fixed_text(kind, raised, monkeypatch, tmp_path):
    job_id = _run(kind, monkeypatch, tmp_path, RAISED[raised]())

    job = jobs.get(job_id)
    assert job["status"] == "error"
    assert job["error"]
    assert job["message"] == job["error"]
    for needle in LEAKS:
        assert needle not in job["error"]


@pytest.mark.parametrize("kind", ["games", "path_import"])
def test_a_slug_collision_does_not_name_the_title_or_disc_file(kind, monkeypatch, tmp_path):
    from backend.service.games import items as lib_svc

    exc = lib_svc._SlugCollision("Import collided while adding 'Hidden Title' (disc file 'hidden.iso'). Retry.")

    job = jobs.get(_run(kind, monkeypatch, tmp_path, exc))

    assert job["error"] == "Import collided with a concurrent change, please retry."


@pytest.mark.parametrize("kind", ["games", "path_import"])
def test_a_duplicate_does_not_name_the_existing_title(kind, monkeypatch, tmp_path):
    from backend.service.games import items as lib_svc

    exc = lib_svc._ItemAlreadyExists(SimpleNamespace(id=9, title="Hidden Title"))

    job = jobs.get(_run(kind, monkeypatch, tmp_path, exc))

    assert job["error"] == "This upload's content is already in the library."


@pytest.mark.parametrize("kind", ["games", "apps", "media"])
def test_a_failed_upload_drops_its_staged_session(kind, monkeypatch, tmp_path):
    from backend.service.uploads import core as cu

    aborted = []
    monkeypatch.setattr(cu, "abort", aborted.append)

    _failing_upload(kind, monkeypatch, tmp_path, OSError(5, "boom", SECRET_PATH))

    assert aborted == ["u1"]


def test_a_failed_path_import_has_no_upload_session_to_drop(monkeypatch, tmp_path):
    from backend.service.uploads import core as cu

    aborted = []
    monkeypatch.setattr(cu, "abort", aborted.append)

    _failing_path_import(monkeypatch, tmp_path, OSError(5, "boom", SECRET_PATH))

    assert aborted == []
