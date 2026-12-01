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

from pathlib import Path
from types import SimpleNamespace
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
# AppContainer config: built per media shape for boot and .pkg install alike,
# handed to the launcher only when resolved on, refused before any spawn when
# it cannot be built.
# ---------------------------------------------------------------------------


class _Stop(Exception):
    """Raised by the fake launcher: stops a launch before any process or install thread."""


@pytest.fixture
def sandbox_env(monkeypatch, tmp_path):
    import backend.service.backends.rpcs3 as rpcs3_mod
    from backend.service.utils import emulator_catalog
    from wincage import BrokerFile, SandboxConfig

    exe = tmp_path / "emulators" / "rpcs3" / "rpcs3.exe"
    exe.parent.mkdir(parents=True)
    exe.touch()
    lib = tmp_path / "library"
    lib.mkdir()
    env = SimpleNamespace(rpcs3=rpcs3_mod, launcher=MagicMock(side_effect=_Stop), exe=exe, lib=lib, config_error=None)

    def _base_config(slug, exe_path, user_item_id=None):
        if env.config_error is not None:
            raise env.config_error
        config = SandboxConfig(moniker="Peach1UP.rpcs3.shared", exe_path=exe_path)
        config.broker_files.append(BrokerFile(path="install_dir", access="rw", mode="grant"))
        return config

    for module in (rpcs3_mod, emulator_catalog):
        monkeypatch.setattr(module, "get_container_config", _base_config)
    monkeypatch.setattr(rpcs3_mod, "launch_under_job_object", env.launcher)
    monkeypatch.setattr(rpcs3_mod, "set_ini_key", lambda *args: None)
    monkeypatch.setattr(rpcs3_mod, "get_install_path", lambda slug: exe)
    monkeypatch.setattr(rpcs3_mod, "_check_firmware_installed", lambda install_dir: None)
    return env


def _run_launch(env, media, pkg_install, override):
    spec = _make_spec(container_enabled=override, media_path=media)
    if pkg_install:
        game_dir = env.exe.parent / "dev_hdd0" / "game" / "NPUB30724"
        return env.rpcs3._start_pkg_install(spec, env.exe, env.exe.parent, media, game_dir, game_dir / "EBOOT.BIN")
    return env.rpcs3.launch(spec)


@pytest.mark.parametrize(
    "name,make_dir,expected",
    [
        ("game.iso", False, [("{lib}", "r", "grant"), ("{media}", "r", "inherit")]),
        ("BLUS30001", True, [("{media}", "r", "grant")]),
        (None, False, []),
        ("game.pkg", False, [("{lib}", "r", "grant"), ("{media}", "r", "inherit")]),
    ],
    ids=["iso", "disc_folder", "installed_pkg", "pkg_install"],
)
def test_config_grants_per_media_shape(sandbox_env, name, make_dir, expected):
    media = sandbox_env.lib / name if name else None
    if media is not None:
        media.mkdir() if make_dir else media.touch()

    config = sandbox_env.rpcs3._sandbox_config(_make_spec(), sandbox_env.exe, media, True)

    grants = [(b.path, b.access, b.mode) for b in config.broker_files]
    filled = [(p.format(lib=sandbox_env.lib, media=media), a, m) for p, a, m in expected]
    assert grants == [("install_dir", "rw", "grant")] + filled
    assert not any(m == "inherit" and Path(p).is_dir() for p, _, m in grants)
    if make_dir:
        assert str(sandbox_env.lib) not in [p for p, _, _ in grants]


@pytest.mark.parametrize(
    "pkg_install,config_breaks", [(True, False), (True, True), (False, True)], ids=["pkg_missing", "pkg", "boot"]
)
def test_unbuildable_config_refuses_before_spawn(sandbox_env, pkg_install, config_breaks):
    from backend.service.utils.emulator_catalog import SandboxConfigUnavailable
    from wincage import SandboxError, SandboxStage

    media = sandbox_env.lib / ("game.pkg" if pkg_install else "game.iso")
    if config_breaks:
        media.touch()
        sandbox_env.config_error = SandboxError(
            message="Cannot resolve path_key", stage=SandboxStage.CONFIG_VALIDATION, suggestions=[]
        )

    with pytest.raises(SandboxConfigUnavailable):
        _run_launch(sandbox_env, media, pkg_install, True)

    sandbox_env.launcher.assert_not_called()


@pytest.mark.parametrize("override", [True, False])
@pytest.mark.parametrize("pkg_install", [True, False], ids=["pkg_install", "boot"])
def test_launcher_gets_a_config_only_when_resolved_on(sandbox_env, pkg_install, override):
    media = sandbox_env.lib / ("game.pkg" if pkg_install else "game.iso")
    media.touch()

    with pytest.raises(_Stop):
        _run_launch(sandbox_env, media, pkg_install, override)

    kwargs = sandbox_env.launcher.call_args.kwargs
    assert kwargs["container_enabled"] is override
    assert (kwargs["sandbox_config"] is not None) is override
