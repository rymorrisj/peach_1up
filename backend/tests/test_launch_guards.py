"""Tests for launch validation guards in service/launch/coordinator.py.

Covers the concurrent-launch guard: a launch is rejected if either (a) the
same profile_id, or (b) the same (emulator_slug, user_id) pair, already has
an active launch in flight. The guard is enforced inside coordinator.launch()
via process_registry.try_reserve()/release(), the single point all three
launch entry points (launch_collection, launch_environment, launch) converge on.

No pytest-asyncio plugin is configured in this project, so async calls are
driven through asyncio.run() from plain sync test functions.
"""

import asyncio
import itertools
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def mem_session():
    from sqlalchemy.pool import StaticPool
    from sqlmodel import SQLModel, Session, create_engine
    import backend.models  # noqa: F401, registers all table models with SQLModel.metadata

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


class _FakeSettings:
    """Same fake-settings convention as test_game_items.py. get_settings() is
    a process-wide singleton gated by init_settings(), so unit tests patch it
    directly instead of relying on a real init from another test file."""

    def get(self, key, default=None):
        return default

    def get_env_var(self, key):
        return ""


@pytest.fixture(autouse=True)
def _patch_settings(monkeypatch):
    import backend.core.settings as settings_mod

    monkeypatch.setattr(settings_mod, "get_settings", lambda: _FakeSettings())


@pytest.fixture(autouse=True)
def _clean_registry():
    """process_registry is a process-wide singleton; clear it around every test
    so leftover reservations/entries from one test can't leak into the next."""
    from backend.core import process_registry as reg

    def _clear():
        with reg._lock:
            reg._registry.clear()
            reg._pending_profiles.clear()
            reg._pending_emulator_scopes.clear()

    _clear()
    yield
    _clear()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_next_pid = itertools.count(10_000)


def _make_proc(poll_return=None):
    proc = MagicMock()
    proc.pid = next(_next_pid)
    proc.poll.return_value = poll_return
    return proc


def _make_job():
    job = MagicMock()
    job.job_handle = 0xABCD  # truthy sentinel, coordinator requires this to not be None
    job.memory_limit_mb = 512
    job.cpu_limit_percent = 50
    return job


def _patch_backend_router(monkeypatch, dispatch_fn, executable_path="/fake/exe"):
    import backend.service.utils.backend_router as router_mod

    monkeypatch.setattr(router_mod, "dispatch", dispatch_fn)
    monkeypatch.setattr(router_mod, "get_executable_path", lambda platform, slug=None: executable_path)


def _make_profile(db, *, name, emulator_slug, user_item_id, platform="ps1"):
    from backend.models.profile import ProfileItem

    profile = ProfileItem(
        name=name, slug=name.lower(), emulator_slug=emulator_slug, platform=platform, user_item_id=user_item_id
    )
    db.add(profile)
    db.commit()
    db.refresh(profile)
    return profile


def _make_item(db, *, profile, platform="ps1"):
    # Build a collection-of-one (parent + single leaf) and return the collection,
    # the sole game launch target after the set/item consolidation.
    from backend.models.game import GameItemBundle, GameItem

    collection = GameItemBundle(
        title=f"Game-{profile.id}", platform=platform, slug=f"game-{profile.id}", profile_item_id=profile.id
    )
    db.add(collection)
    db.flush()
    leaf = GameItem(game_item_bundle_id=collection.id, disc_number=1, file_path="/tmp/game.bin")
    db.add(leaf)
    db.flush()
    collection.launch_disk_id = leaf.id
    db.add(collection)
    db.commit()
    db.refresh(collection)
    return collection


def _make_environment(db, *, profile, platform="ps1"):
    from backend.models.environment import EnvironmentItem

    environment = EnvironmentItem(
        name=f"Plat-{profile.id}",
        platform=platform,
        emulator_slug=profile.emulator_slug,
        profile_item_id=profile.id,
        working_image_path=f"/tmp/wp-{profile.id}.img",
        config_path=f"/tmp/cfg-{profile.id}.cfg",
    )
    db.add(environment)
    db.commit()
    db.refresh(environment)
    return environment


class TestResolveProfileForItem:
    def test_nonexistent_profile_id_returns_404(self, mem_session):
        from backend.service.launch.coordinator import _resolve_profile_for_item

        # entity_profile_id=None, explicit profile_id=9999 (does not exist) → 404
        with pytest.raises(HTTPException) as exc_info:
            _resolve_profile_for_item(None, 9999, mem_session)

        assert exc_info.value.status_code == 404


# ---------------------------------------------------------------------------
# 1. Same profile_id, second launch_collection request while first is still active
# ---------------------------------------------------------------------------


class TestSameProfileRejected:
    def test_second_launch_item_same_profile_rejected(self, mem_session, monkeypatch):
        from backend.service.launch.coordinator import launch_collection

        profile = _make_profile(mem_session, name="P1", emulator_slug="duckstation", user_item_id=1)
        item = _make_item(mem_session, profile=profile)

        calls = []

        def fake_dispatch(spec):
            calls.append(spec)
            return (_make_proc(poll_return=None), _make_job())

        _patch_backend_router(monkeypatch, fake_dispatch)

        # First launch succeeds and remains "active" (proc never exits).
        result = _run(launch_collection(item.id, None, mem_session))
        assert result.history_id is not None
        assert len(calls) == 1

        # Second launch for the same profile must be rejected before dispatch.
        with pytest.raises(HTTPException) as exc_info:
            _run(launch_collection(item.id, None, mem_session))
        assert exc_info.value.status_code == 409
        assert len(calls) == 1  # dispatch was never reached for the rejected launch


# ---------------------------------------------------------------------------
# 2. Same (emulator_slug, user_id), different profile_id -> rejected
# ---------------------------------------------------------------------------


class TestSameEmulatorUserDifferentProfileRejected:
    def test_second_launch_environment_same_emulator_user_rejected(self, mem_session, monkeypatch):
        from backend.service.launch.coordinator import launch_environment

        profile1 = _make_profile(mem_session, name="P1", emulator_slug="duckstation", user_item_id=1)
        profile2 = _make_profile(mem_session, name="P2", emulator_slug="duckstation", user_item_id=1)
        environment1 = _make_environment(mem_session, profile=profile1)
        environment2 = _make_environment(mem_session, profile=profile2)

        calls = []

        def fake_dispatch(spec):
            calls.append(spec)
            return (_make_proc(poll_return=None), _make_job())

        _patch_backend_router(monkeypatch, fake_dispatch)

        result = _run(launch_environment(environment1, None, mem_session))
        assert result.history_id is not None
        assert len(calls) == 1

        # Different profile_id, but same (emulator_slug, user_id) pair.
        with pytest.raises(HTTPException) as exc_info:
            _run(launch_environment(environment2, None, mem_session))
        assert exc_info.value.status_code == 409
        assert len(calls) == 1


# ---------------------------------------------------------------------------
# 3. Different profile_id AND different (emulator_slug, user_id) -> succeeds
# ---------------------------------------------------------------------------


class TestDifferentKeysSucceed:
    def test_unrelated_launch_succeeds_while_another_is_active(self, mem_session, monkeypatch):
        from backend.service.launch.coordinator import launch_environment

        profile1 = _make_profile(mem_session, name="P1", emulator_slug="duckstation", user_item_id=1)
        profile2 = _make_profile(mem_session, name="P2", emulator_slug="flycast", user_item_id=2, platform="dreamcast")
        environment1 = _make_environment(mem_session, profile=profile1)
        environment2 = _make_environment(mem_session, profile=profile2, platform="dreamcast")

        calls = []

        def fake_dispatch(spec):
            calls.append(spec)
            return (_make_proc(poll_return=None), _make_job())

        _patch_backend_router(monkeypatch, fake_dispatch)

        result1 = _run(launch_environment(environment1, None, mem_session))
        assert result1.history_id is not None

        # Different profile_id and different (emulator_slug, user_id) -> must succeed.
        result2 = _run(launch_environment(environment2, None, mem_session))
        assert result2.history_id is not None
        assert len(calls) == 2


# ---------------------------------------------------------------------------
# 4. Reservation is released on immediate-exit failure, no phantom lock
# ---------------------------------------------------------------------------


class TestRollbackOnImmediateExit:
    def test_reservation_released_after_immediate_crash(self, mem_session, monkeypatch):
        from backend.service.launch.coordinator import launch_collection

        profile = _make_profile(mem_session, name="P1", emulator_slug="duckstation", user_item_id=1)
        item = _make_item(mem_session, profile=profile)

        dispatch_results = [
            (_make_proc(poll_return=1), _make_job()),  # crashes immediately
            (_make_proc(poll_return=None), _make_job()),  # runs fine
        ]

        def fake_dispatch(spec):
            return dispatch_results.pop(0)

        _patch_backend_router(monkeypatch, fake_dispatch)

        # First launch: backend reports an immediate exit -> 500, not 409.
        with pytest.raises(HTTPException) as exc_info:
            _run(launch_collection(item.id, None, mem_session))
        assert exc_info.value.status_code == 500

        # The crash must have released both the reservation and the registry
        # entry (process_registry.terminate at the immediate-exit path), a
        # retry for the same profile must succeed, not hit the 409 guard.
        result = _run(launch_collection(item.id, None, mem_session))
        assert result.history_id is not None


# ---------------------------------------------------------------------------
# 4b. A clean exit (code 0) within the inline window is not a crash, the
#     launch must succeed, unlike a non-zero exit in the same window.
# ---------------------------------------------------------------------------


class TestCleanExitZeroNotTreatedAsCrash:
    def test_immediate_clean_exit_does_not_raise(self, mem_session, monkeypatch):
        from backend.service.launch.coordinator import launch_collection

        profile = _make_profile(mem_session, name="P1", emulator_slug="duckstation", user_item_id=1)
        item = _make_item(mem_session, profile=profile)

        def fake_dispatch(spec):
            return (_make_proc(poll_return=0), _make_job())

        _patch_backend_router(monkeypatch, fake_dispatch)

        # Exit code 0 within the inline window must not be treated as a
        # crash, the launch should succeed, not raise a 500.
        result = _run(launch_collection(item.id, None, mem_session))
        assert result.history_id is not None

    def test_immediate_nonzero_exit_still_raises(self, mem_session, monkeypatch):
        """Non-zero exit within the same window is unchanged: still a 500."""
        from backend.service.launch.coordinator import launch_collection

        profile = _make_profile(mem_session, name="P2", emulator_slug="flycast", user_item_id=2, platform="dreamcast")
        item = _make_item(mem_session, profile=profile, platform="dreamcast")

        def fake_dispatch(spec):
            return (_make_proc(poll_return=1), _make_job())

        _patch_backend_router(monkeypatch, fake_dispatch)

        with pytest.raises(HTTPException) as exc_info:
            _run(launch_collection(item.id, None, mem_session))
        assert exc_info.value.status_code == 500


# ---------------------------------------------------------------------------
# 5. Back-to-back reservation calls close the TOCTOU race, not just narrow it
# ---------------------------------------------------------------------------


class TestReservationRaceClosed:
    def test_second_reservation_for_same_profile_fails_without_registration(self):
        from backend.core import process_registry

        reservation1 = process_registry.try_reserve(profile_item_id=42, emulator_slug="duckstation", user_item_id=1)
        assert reservation1 is not None

        # No registration happened in between, this is the exact TOCTOU
        # window a naive "check, then separately mark" implementation would
        # leave open. A real reservation must close it.
        reservation2 = process_registry.try_reserve(profile_item_id=42, emulator_slug="other-slug", user_item_id=99)
        assert reservation2 is None

        process_registry.release(reservation1)

        # Once released, the key is free again.
        reservation3 = process_registry.try_reserve(profile_item_id=42, emulator_slug="duckstation", user_item_id=1)
        assert reservation3 is not None
        process_registry.release(reservation3)

    def test_second_reservation_for_same_emulator_user_fails(self):
        from backend.core import process_registry

        reservation1 = process_registry.try_reserve(profile_item_id=1, emulator_slug="flycast", user_item_id=7)
        assert reservation1 is not None

        # Different profile_id, same (emulator_slug, user_id), must also collide.
        reservation2 = process_registry.try_reserve(profile_item_id=2, emulator_slug="flycast", user_item_id=7)
        assert reservation2 is None

        process_registry.release(reservation1)


# ---------------------------------------------------------------------------
# 6. process_registry.register() raising must kill the spawned process,
#    surface a curated 500 (not the raw exception), and still release the
#    reservation so a retry for the same key can proceed.
# ---------------------------------------------------------------------------


class TestRegistrationFailureKillsProcessAndReleasesReservation:
    def test_register_failure_kills_process_curates_error_and_releases_reservation(self, mem_session, monkeypatch):
        from backend.core import process_registry
        from backend.service.launch.coordinator import launch_collection

        profile = _make_profile(mem_session, name="P1", emulator_slug="duckstation", user_item_id=1)
        item = _make_item(mem_session, profile=profile)

        crashing_proc = _make_proc(poll_return=None)
        crashing_job = _make_job()

        def fake_dispatch(spec):
            return (crashing_proc, crashing_job)

        _patch_backend_router(monkeypatch, fake_dispatch)

        original_register = process_registry.register

        def failing_register(pid, entry):
            raise RuntimeError("registry write failed")

        monkeypatch.setattr(process_registry, "register", failing_register)

        with pytest.raises(HTTPException) as exc_info:
            _run(launch_collection(item.id, None, mem_session))

        # (b) curated 500, not the raw RuntimeError, surfaces to the caller.
        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == "Launch failed during process registration; process was terminated."

        # (a) the spawned process was killed.
        crashing_proc.kill.assert_called_once()

        # process_registry.register() never succeeded, so no entry exists in
        # the registry either, only a leaked pending marker could block a
        # retry from here.
        monkeypatch.setattr(process_registry, "register", original_register)

        retry_proc = _make_proc(poll_return=None)
        retry_job = _make_job()

        def fake_dispatch_retry(spec):
            return (retry_proc, retry_job)

        _patch_backend_router(monkeypatch, fake_dispatch_retry)

        # (c) reservation was released, a retry for the same profile_id and
        # the same (emulator_slug, user_id) pair must succeed, not hit 409.
        result = _run(launch_collection(item.id, None, mem_session))
        assert result.history_id is not None


# ---------------------------------------------------------------------------
# 7. Environment launches take the emulator binary from the installed
#    emulator registry, with the same "not installed" 422 as a game launch.
# ---------------------------------------------------------------------------


def _patch_install_path(monkeypatch, install_path):
    import backend.service.utils.emulator_catalog as catalog_mod

    monkeypatch.setattr(catalog_mod, "get_install_path", lambda slug: install_path)


def _make_dos_environment(db):
    profile = _make_profile(db, name="Dos", emulator_slug="dosbox-x", user_item_id=1, platform="dos")
    return profile, _make_environment(db, profile=profile, platform="dos")


class TestEnvironmentEmulatorPath:
    def test_dos_environment_launch_uses_installed_emulator_path(self, mem_session, monkeypatch, tmp_path):
        import backend.service.utils.backend_router as router_mod
        from backend.service.launch.coordinator import launch_environment

        binary = tmp_path / "dosbox-x.exe"
        binary.write_bytes(b"")
        _patch_install_path(monkeypatch, binary)
        calls = []

        def fake_dispatch(spec):
            calls.append(spec)
            return (_make_proc(poll_return=None), _make_job())

        monkeypatch.setattr(router_mod, "dispatch", fake_dispatch)
        _, environment = _make_dos_environment(mem_session)
        environment.working_image_path = str(binary)  # a direct launch needs the image to exist
        mem_session.commit()

        _run(launch_environment(environment, None, mem_session))

        assert [spec.executable_path for spec in calls] == [str(binary)]

    def test_dos_environment_not_installed_matches_game_422(self, mem_session, monkeypatch):
        from types import SimpleNamespace

        import backend.service.utils.backend_router as router_mod
        from backend.service.launch import coordinator

        _patch_install_path(monkeypatch, None)
        dispatch = MagicMock()
        monkeypatch.setattr(router_mod, "dispatch", dispatch)
        profile, environment = _make_dos_environment(mem_session)

        with pytest.raises(HTTPException) as environment_error:
            _run(coordinator.launch_environment(environment, None, mem_session))
        with pytest.raises(HTTPException) as game_error:
            coordinator._build_spec_for_entity(SimpleNamespace(platform="dos"), profile, None, None, "game.exe")

        assert environment_error.value.status_code == game_error.value.status_code == 422
        assert environment_error.value.detail == game_error.value.detail
        dispatch.assert_not_called()

    @pytest.mark.parametrize("provisioned_path", [None, "/provisioned/86Box.exe"])
    def test_86box_environment_spec_is_unchanged(self, mem_session, monkeypatch, provisioned_path):
        from backend.service.launch.coordinator import _build_spec_for_environment

        # Not installed: 86Box must neither consult the registry nor raise here.
        _patch_install_path(monkeypatch, None)
        profile = _make_profile(mem_session, name="Box", emulator_slug="86box", user_item_id=1, platform="win98")
        environment = _make_environment(mem_session, profile=profile, platform="win98")

        spec = _build_spec_for_environment(environment, profile, resolved_install_path=provisioned_path)

        assert spec.slug == "86box"
        assert spec.executable_path == provisioned_path


# ---------------------------------------------------------------------------
# 8. A missing Environment file is a 422 before anything is dispatched. A DOS
#    library item runs from its own drive and is not affected.
# ---------------------------------------------------------------------------


class TestMissingEnvironmentFiles:
    @pytest.mark.parametrize(
        "platform,emulator,on_disk,expected",
        [
            ("dos", "dosbox-x", [], "Environment working image not found"),
            ("win98", "86box", ["86box.cfg"], "Environment working image not found"),
            ("win98", "86box", ["disk.img"], "86Box config not found. Put 86box.cfg at"),
        ],
    )
    def test_environment_launch_is_422_and_dispatches_nothing(
        self, mem_session, monkeypatch, tmp_path, platform, emulator, on_disk, expected
    ):
        from backend.models.launch_history import LaunchHistory
        from backend.service.launch.coordinator import launch_environment

        for name in on_disk:
            (tmp_path / name).write_bytes(b"x")
        dispatch = MagicMock()
        _patch_backend_router(monkeypatch, dispatch)
        profile = _make_profile(mem_session, name="Box", emulator_slug=emulator, user_item_id=1, platform=platform)
        environment = _make_environment(mem_session, profile=profile, platform=platform)
        environment.working_image_path = str(tmp_path / "disk.img")
        mem_session.commit()

        with pytest.raises(HTTPException) as caught:
            _run(launch_environment(environment, None, mem_session))

        assert caught.value.status_code == 422
        assert expected in caught.value.detail
        assert str(tmp_path) in caught.value.detail
        dispatch.assert_not_called()
        assert mem_session.query(LaunchHistory).count() == 0

    @pytest.mark.parametrize("image_name", [None, "missing.img"])
    def test_a_dos_library_game_still_launches(self, mem_session, monkeypatch, tmp_path, image_name):
        import backend.service.utils.vm as vm_mod
        from backend.service.launch import coordinator

        dispatch = MagicMock(return_value=(_make_proc(), _make_job()))
        _patch_backend_router(monkeypatch, dispatch)
        monkeypatch.setattr(coordinator, "hydrate_drive_for_entity", lambda entity, db: None)
        provision = MagicMock(side_effect=AssertionError("a DOS item must not provision"))
        monkeypatch.setattr(vm_mod, "provision_environment", provision)
        profile = _make_profile(mem_session, name="Dos", emulator_slug="dosbox-x", user_item_id=1, platform="dos")
        item = _make_item(mem_session, profile=profile, platform="dos")
        environment = _make_environment(mem_session, profile=profile, platform="dos")
        environment.working_image_path = str(tmp_path / image_name) if image_name else None
        item.environment_item_id = environment.id
        mem_session.commit()

        _run(coordinator.launch_collection(item.id, None, mem_session))

        dispatch.assert_called_once()
        provision.assert_not_called()


# ---------------------------------------------------------------------------
# 9. 86Box has no complete sandbox config: a launch resolved as sandboxed is
#    a 422 before anything is dispatched, resolved off launches. RPCS3 builds
#    its own config and always dispatches; a config it cannot build is a 422.
# ---------------------------------------------------------------------------


def _launch_unconfigured(db, monkeypatch, tmp_path, dispatch, *, slug, platform, media, override, rows):
    from backend.service.launch.coordinator import launch
    from backend.service.launch.launch_spec import LaunchSpec
    from backend.service.utils import settings as sandbox_settings

    monkeypatch.setattr(sandbox_settings, "get", lambda key, default=None: rows.get(key, default))
    _patch_backend_router(monkeypatch, dispatch)
    spec = LaunchSpec(
        slug=slug, platform=platform, emulator_slug=slug, media_path=tmp_path / media, container_enabled=override
    )
    return _run(launch(spec, db))


class TestNoSandboxConfig:
    @pytest.mark.parametrize(
        "slug,platform,media,override,expected",
        [
            ("86box", "win98", "game.iso", True, "86Box sandbox grants are incomplete"),
        ],
    )
    def test_resolved_on_is_422_and_dispatches_nothing(
        self, mem_session, monkeypatch, tmp_path, slug, platform, media, override, expected
    ):
        from backend.models.launch_history import LaunchHistory

        dispatch = MagicMock()

        with pytest.raises(HTTPException) as caught:
            _launch_unconfigured(
                mem_session,
                monkeypatch,
                tmp_path,
                dispatch,
                slug=slug,
                platform=platform,
                media=media,
                override=override,
                rows={},
            )

        assert caught.value.status_code == 422
        assert expected in caught.value.detail
        dispatch.assert_not_called()
        assert mem_session.query(LaunchHistory).count() == 0

    @pytest.mark.parametrize(
        "slug,platform,media,override,rows",
        [
            ("86box", "win98", "game.iso", None, {}),
            ("86box", "win98", "game.iso", False, {}),
            ("rpcs3", "ps3", "game.pkg", False, {}),
            ("rpcs3", "ps3", "game.iso", None, {"sandbox_rpcs3_container_enabled": False}),
            ("rpcs3", "ps3", "game.iso", None, {}),
            ("rpcs3", "ps3", "game.pkg", True, {}),
        ],
    )
    def test_resolved_off_or_rpcs3_still_dispatches(
        self, mem_session, monkeypatch, tmp_path, slug, platform, media, override, rows
    ):
        dispatch = MagicMock(return_value=(_make_proc(), _make_job()))

        _launch_unconfigured(
            mem_session,
            monkeypatch,
            tmp_path,
            dispatch,
            slug=slug,
            platform=platform,
            media=media,
            override=override,
            rows=rows,
        )

        dispatch.assert_called_once()

    def test_rpcs3_config_the_backend_cannot_build_is_422(self, mem_session, monkeypatch, tmp_path):
        from backend.service.utils.emulator_catalog import SandboxConfigUnavailable

        dispatch = MagicMock(side_effect=SandboxConfigUnavailable("The RPCS3 sandbox config could not be built"))

        with pytest.raises(HTTPException) as caught:
            _launch_unconfigured(
                mem_session,
                monkeypatch,
                tmp_path,
                dispatch,
                slug="rpcs3",
                platform="ps3",
                media="game.iso",
                override=True,
                rows={},
            )

        assert caught.value.status_code == 422
        assert "RPCS3 sandbox config could not be built" in caught.value.detail
