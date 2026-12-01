"""Tests for _write_installed_state (backend/service/backends/rpcs3.py), the
write-back that persists PS3 .pkg install completion onto
GameItemBundle.installed. Two call sites, different failure semantics:

    - launch(), reraise=False: best-effort bookkeeping, swallows the error
    - background install-poll thread, reraise=True: the caller must see the
      exception

In-memory SQLite engine via monkeypatched backend.core.database.get_engine.
_write_installed_state resolves it through a deferred import at call time, so
patching the module attribute before each call is enough.
"""

from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlmodel import SQLModel

from backend.service.backends.rpcs3 import _write_installed_state


def _make_spec(**overrides):
    from backend.service.launch.launch_spec import LaunchSpec

    kwargs = dict(slug="rpcs3", platform="ps3", source_type="game", collection_id=1)
    kwargs.update(overrides)
    return LaunchSpec(**kwargs)


@pytest.fixture
def mem_engine(monkeypatch):
    import backend.models  # noqa: F401, registers all table models with SQLModel.metadata
    import backend.core.database as database_mod

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(database_mod, "get_engine", lambda: engine)
    return engine


def _make_bundle(engine, **overrides):
    from backend.models.game import GameItemBundle

    kwargs = dict(title="Bayonetta", platform="ps3", slug="bayonetta", installed=False)
    kwargs.update(overrides)
    with Session(engine) as db:
        bundle = GameItemBundle(**kwargs)
        db.add(bundle)
        db.commit()
        db.refresh(bundle)
        return bundle.id


# ---------------------------------------------------------------------------
# Platform/source_type/collection_id gate: a no-op skip, not an error, for any
# launch that isn't a PS3 game bundle install.
# ---------------------------------------------------------------------------


class TestPlatformGateSkipsWriteEntirely:
    def test_non_ps3_platform_never_touches_the_db(self, mem_engine):
        spec = _make_spec(platform="dos", source_type="game", collection_id=1)
        # Must not raise; the platform gate returns before a session is ever opened,
        # so there's no DB state to assert on here.
        _write_installed_state(spec, True)

    def test_non_game_source_type_is_skipped(self, mem_engine):
        bundle_id = _make_bundle(mem_engine, installed=False)
        spec = _make_spec(source_type="app", collection_id=bundle_id)

        _write_installed_state(spec, True)

        with Session(mem_engine) as db:
            from backend.models.game import GameItemBundle

            bundle = db.get(GameItemBundle, bundle_id)
            assert bundle.installed is False

    def test_none_collection_id_is_skipped(self, mem_engine):
        spec = _make_spec(collection_id=None)
        # Must not raise even though there is nothing to look up.
        _write_installed_state(spec, True)


# ---------------------------------------------------------------------------
# Real write path
# ---------------------------------------------------------------------------


class TestWritesInstalledFlag:
    def test_sets_installed_true_when_previously_false(self, mem_engine):
        bundle_id = _make_bundle(mem_engine, installed=False)
        spec = _make_spec(collection_id=bundle_id)

        _write_installed_state(spec, True)

        with Session(mem_engine) as db:
            from backend.models.game import GameItemBundle

            assert db.get(GameItemBundle, bundle_id).installed is True

    def test_sets_installed_false_when_previously_true(self, mem_engine):
        bundle_id = _make_bundle(mem_engine, installed=True)
        spec = _make_spec(collection_id=bundle_id)

        _write_installed_state(spec, False)

        with Session(mem_engine) as db:
            from backend.models.game import GameItemBundle

            assert db.get(GameItemBundle, bundle_id).installed is False

    def test_noop_when_value_already_matches(self, mem_engine, monkeypatch):
        """collection.installed != installed guards the write, confirm no
        commit happens (and thus no updated_at bump) when the value is
        already correct."""
        bundle_id = _make_bundle(mem_engine, installed=True)
        spec = _make_spec(collection_id=bundle_id)

        commits = []
        original_commit = Session.commit

        def _tracked_commit(self):
            commits.append(1)
            return original_commit(self)

        monkeypatch.setattr(Session, "commit", _tracked_commit)

        _write_installed_state(spec, True)

        assert commits == []

    def test_nonexistent_collection_id_is_a_silent_noop(self, mem_engine):
        """collection is None after db.get: not an error, just nothing to write."""
        spec = _make_spec(collection_id=999999)
        _write_installed_state(spec, True)


# ---------------------------------------------------------------------------
# Fail-loud-relevant branch: reraise controls whether a write failure is
# swallowed (launch()'s best-effort call site) or actually propagates
# (the background install-poll call site, a real job failure).
# ---------------------------------------------------------------------------


class TestFailureHandlingReraiseSplit:
    def test_default_reraise_false_swallows_the_exception(self, mem_engine, monkeypatch):
        """Best-effort bookkeeping call site (launch()): a DB failure here
        must never propagate and fail an otherwise-successful launch."""
        bundle_id = _make_bundle(mem_engine, installed=False)
        spec = _make_spec(collection_id=bundle_id)

        def _boom(self):
            raise RuntimeError("simulated commit failure")

        monkeypatch.setattr(Session, "commit", _boom)

        # Must not raise.
        _write_installed_state(spec, True)

    def test_reraise_true_propagates_the_exception(self, mem_engine, monkeypatch):
        """Background install-poll call site (_wait_for_stable_and_terminate):
        this write failing is a genuine background job failure with no launch
        to protect, so it must fail loud, not disappear silently."""
        bundle_id = _make_bundle(mem_engine, installed=False)
        spec = _make_spec(collection_id=bundle_id)

        def _boom(self):
            raise RuntimeError("simulated commit failure")

        monkeypatch.setattr(Session, "commit", _boom)

        with pytest.raises(RuntimeError, match="simulated commit failure"):
            _write_installed_state(spec, True, reraise=True)

    def test_reraise_true_still_logs_before_raising(self, mem_engine, monkeypatch):
        bundle_id = _make_bundle(mem_engine, installed=False)
        spec = _make_spec(collection_id=bundle_id)

        def _boom(self):
            raise RuntimeError("simulated commit failure")

        monkeypatch.setattr(Session, "commit", _boom)

        logged = []
        import backend.service.backends.rpcs3 as rpcs3_mod

        monkeypatch.setattr(rpcs3_mod.logger, "error", lambda *a, **kw: logged.append((a, kw)))

        with pytest.raises(RuntimeError):
            _write_installed_state(spec, True, reraise=True)

        assert len(logged) == 1


# ---------------------------------------------------------------------------
# The .pkg installer hands the launcher the resolved sandbox flag. With no
# config built, the launcher refuses True and runs False under the Job Object.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("override", [True, False])
def test_pkg_install_passes_the_resolved_flag_to_the_launcher(monkeypatch, tmp_path, override):
    import backend.service.backends.rpcs3 as rpcs3_mod

    launcher = MagicMock(side_effect=RuntimeError("stop before the install thread starts"))
    monkeypatch.setattr(rpcs3_mod, "launch_under_job_object", launcher)
    monkeypatch.setattr(rpcs3_mod, "set_ini_key", lambda *args: None)
    spec = _make_spec(container_enabled=override)
    game_dir = tmp_path / "NPUB30724"

    with pytest.raises(RuntimeError):
        rpcs3_mod._start_pkg_install(
            spec, tmp_path / "rpcs3.exe", tmp_path, tmp_path / "game.pkg", game_dir, game_dir / "EBOOT.BIN"
        )

    assert launcher.call_args.kwargs["container_enabled"] is override
    assert launcher.call_args.kwargs["sandbox_config"] is None
