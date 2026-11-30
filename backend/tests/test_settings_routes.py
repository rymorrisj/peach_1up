"""Route-level (TestClient/HTTP) tests for backend/api/routes/settings.py.

Scoped to the step-up secret endpoints and the generic settings PATCH,
including PATCH /pin-pepper, which rotates the secret protecting every user's
PIN hash. GET /owner-status is covered in test_owner_guard.py. Covers:

    - is_owner gating (403 for non-owner) on GET /pin-pepper/status,
      GET /thegamesdb-api-key/status, GET /igdb-status, PATCH /pin-pepper
    - can_manage_settings gating (403 for non-editor) on PATCH /settings,
      plus its structural rejections that run before any settings I/O:
      PIN_PEPPER routed to the wrong endpoint (400), a disallowed key (403),
      and an invalid launch_history_retention value (422)
    - path keys on PATCH /settings: LIBRARY_PATH must be an existing
      directory, every path key refuses blank and malformed values (422), and
      a refused batch changes no stored value
    - owner_only keys (every registry key): 403 for a non-owner before any
      validation or write, on PATCH /settings and POST /library-path, and
      writable by the owner
    - path settings that point at the app's own files are refused (422)
    - owner_only keys on reads: omitted for a non-owner unless marked
      shared_read, and stored secrets omitted for everyone
    - unknown keys, control characters in .env values and boolean secrets are
      refused (422) with nothing written
    - the secret length limit on PATCH /settings and PATCH /pin-pepper: a value
      at the limit is written, one over it is refused (422) with nothing written
    - unauthenticated GET /first-run-status: only the wizard fields before
      setup, only first_run_complete after it
    - typed reads: a stored "false" string never reads as true
    - metadata_fetch_enabled: default false, owner-write only (403 for a
      can_manage_settings sub-account), bool only (422), with get_settings
      monkeypatched to a recorder so no real settings I/O happens
    - PATCH /pin-pepper's same-pepper no-op short-circuit, and a rotation
      with no existing owner pin_hash (owner_rehashed stays False, affected
      sub-accounts have pin_hash cleared and pin_required re-armed)
    - PATCH /pin-pepper rollback: a failed commit restores an old pepper that
      is over the length limit, without a second error

The real .env, whose contents are machine-specific, is never read or mutated:
get_env_secret/set_env_secret are monkeypatched, or run against the throwaway
file from test_env_secrets.py's isolated_env fixture.

Nothing here runs init_settings(), a DB/.env-backed boot step. Tests that
reach backend.core.settings.get_settings() monkeypatch it.
"""

from types import SimpleNamespace

import pytest

from backend.tests.test_env_secrets import isolated_env  # noqa: F401, shared fixture
from backend.tests.test_normalise_path import app_root, protected_target  # noqa: F401, shared fixtures


@pytest.fixture
def mem_db_session():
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


def _make_user(db, **overrides):
    from backend.models.user import UserItem

    kwargs = dict(name="UserItem", is_owner=False, is_admin=False)
    kwargs.update(overrides)
    user = UserItem(**kwargs)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@pytest.fixture
def http_client(mem_db_session):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api.routes import settings as settings_routes
    from backend.core.database import get_db

    app = FastAPI()
    app.include_router(settings_routes.router)
    app.dependency_overrides[get_db] = lambda: mem_db_session

    with TestClient(app) as c:
        yield c, mem_db_session, app


def _set_active_user(app, user):
    from backend.core.dependencies import get_active_user

    app.dependency_overrides[get_active_user] = lambda: user


@pytest.fixture
def stored_settings(http_client, monkeypatch, tmp_path):
    """PATCH /settings over the real settings service with throwaway state, and a
    recorder in place of both persistence layers so every write is visible."""
    import backend.service.utils.settings as settings_state
    from backend.api.routes import settings as settings_routes
    from backend.service.utils import env_secrets

    c, db, app = http_client
    before = {"LIBRARY_PATH": str(tmp_path), "ROMS_PATH": str(tmp_path), "metadata_provider": "thegamesdb"}
    state, writes = dict(before), []
    monkeypatch.setattr(settings_state, "_state", state)
    monkeypatch.setattr(settings_state, "_persist", lambda key, val: writes.append((key, val)))
    monkeypatch.setattr(env_secrets, "set_env_secret", lambda key, val: writes.append((key, val)))
    monkeypatch.setattr(settings_routes, "get_settings", lambda: settings_state)

    def _patch(updates, *, owner=False):
        _set_active_user(app, _make_user(db, is_owner=owner, can_manage_settings=True))
        return c.patch("/api/v1/settings", json={"updates": updates})

    def _library_path(key, path, *, owner=False):
        _set_active_user(app, _make_user(db, is_owner=owner, can_manage_settings=True))
        return c.post("/api/v1/settings/library-path", json={"key": key, "path": path})

    return SimpleNamespace(patch=_patch, library_path=_library_path, state=state, before=before, writes=writes)


# ---------------------------------------------------------------------------
# is_owner gate, step-up secret status endpoints
# ---------------------------------------------------------------------------


class TestSecretStatusGate:
    def test_pin_pepper_status_403_for_non_owner(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db))

        resp = c.get("/api/v1/settings/pin-pepper/status")

        assert resp.status_code == 403, resp.text

    def test_pin_pepper_status_200_for_owner(self, http_client, monkeypatch):
        from backend.service.utils import env_secrets

        c, db, app = http_client
        monkeypatch.setattr(env_secrets, "get_env_secret", lambda key: "some-pepper")
        _set_active_user(app, _make_user(db, is_owner=True))

        resp = c.get("/api/v1/settings/pin-pepper/status")

        assert resp.status_code == 200, resp.text
        assert resp.json() == {"enabled": True}

    def test_thegamesdb_status_403_for_non_owner(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db))

        resp = c.get("/api/v1/settings/thegamesdb-api-key/status")

        assert resp.status_code == 403, resp.text

    def test_thegamesdb_status_200_for_owner_reports_disabled_when_unset(self, http_client, monkeypatch):
        from backend.service.utils import env_secrets

        c, db, app = http_client
        monkeypatch.setattr(env_secrets, "get_env_secret", lambda key: "")
        _set_active_user(app, _make_user(db, is_owner=True))

        resp = c.get("/api/v1/settings/thegamesdb-api-key/status")

        assert resp.status_code == 200, resp.text
        assert resp.json() == {"enabled": False}

    def test_igdb_status_403_for_non_owner(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db))

        resp = c.get("/api/v1/settings/igdb-status")

        assert resp.status_code == 403, resp.text

    def test_igdb_status_requires_both_credentials(self, http_client, monkeypatch):
        """Only one of the two IGDB secrets set must still report disabled."""
        from backend.service.utils import env_secrets

        c, db, app = http_client
        monkeypatch.setattr(
            env_secrets,
            "get_env_secret",
            lambda key: "client-id-value" if key == "IGDB_CLIENT_ID" else "",
        )
        _set_active_user(app, _make_user(db, is_owner=True))

        resp = c.get("/api/v1/settings/igdb-status")

        assert resp.status_code == 200, resp.text
        assert resp.json() == {"enabled": False}


# ---------------------------------------------------------------------------
# can_manage_settings gate + structural checks, PATCH /settings
# ---------------------------------------------------------------------------


class TestPatchSettingsGate:
    def test_403_for_non_editor(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, can_manage_settings=False))

        resp = c.patch("/api/v1/settings", json={"updates": {"suppress_confirmations": True}})

        assert resp.status_code == 403, resp.text

    def test_pin_pepper_key_rejected_with_400(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, is_owner=True))

        resp = c.patch("/api/v1/settings", json={"updates": {"PIN_PEPPER": "x"}})

        assert resp.status_code == 400, resp.text

    def test_disallowed_key_rejected_with_403(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, is_owner=True))

        resp = c.patch("/api/v1/settings", json={"updates": {"ALLOW_NETWORK_ACCESS": True}})

        assert resp.status_code == 403, resp.text

    def test_invalid_launch_history_retention_rejected_with_422(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, is_owner=True))

        resp = c.patch("/api/v1/settings", json={"updates": {"launch_history_retention": "not-a-real-value"}})

        assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# metadata_fetch_enabled, owner-write only, bool only, default false
# ---------------------------------------------------------------------------


class _RecordingSettings:
    def __init__(self):
        self.flags: list[tuple[str, object]] = []
        self.paths: list[tuple[str, str]] = []

    def set_flag(self, key, value):
        self.flags.append((key, value))

    def set_paths(self, values):
        self.paths.extend(values.items())


class TestBlankLibraryPath:
    @pytest.mark.parametrize("value", ["", "   ", None])
    def test_patch_refuses_blank_with_422_before_any_write(self, http_client, monkeypatch, value):
        from backend.api.routes import settings as settings_routes

        c, db, app = http_client
        _set_active_user(app, _make_user(db, is_owner=True))
        recorder = _RecordingSettings()
        monkeypatch.setattr(settings_routes, "get_settings", lambda: recorder)

        resp = c.patch(
            "/api/v1/settings",
            json={"updates": {"delete_original_on_upload": True, "LIBRARY_PATH": value}},
        )

        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == "LIBRARY_PATH cannot be blank."
        assert recorder.flags == []
        assert recorder.paths == []

    @pytest.mark.parametrize("value", ["", "   "])
    def test_set_path_refuses_blank_and_keeps_the_stored_value(self, tmp_path, monkeypatch, value):
        import backend.service.utils.settings as settings_state

        persisted: list = []
        monkeypatch.setattr(settings_state, "_state", {"LIBRARY_PATH": str(tmp_path)})
        monkeypatch.setattr(settings_state, "_persist", lambda key, val: persisted.append((key, val)))

        with pytest.raises(ValueError, match="LIBRARY_PATH cannot be blank"):
            settings_state.set_path("LIBRARY_PATH", value)

        assert settings_state._state["LIBRARY_PATH"] == str(tmp_path)
        assert persisted == []


class TestPatchPathValidation:
    """PATCH /settings over the real settings service with throwaway state, so a
    refusal is checked against every stored value."""

    @pytest.fixture
    def patch_refused(self, stored_settings):
        def _patch(updates):
            resp = stored_settings.patch(updates, owner=True)
            assert resp.status_code == 422, resp.text
            assert stored_settings.state == stored_settings.before
            assert stored_settings.writes == []
            return resp.json()["detail"]

        return _patch

    @pytest.mark.parametrize(
        ("name", "reason"),
        [("missing", "Path does not exist."), ("a_file", "Path is not a directory.")],
    )
    def test_library_path_must_be_an_existing_directory(self, patch_refused, tmp_path, name, reason):
        (tmp_path / "a_file").write_bytes(b"x")

        assert patch_refused({"LIBRARY_PATH": str(tmp_path / name)}) == f"LIBRARY_PATH: {reason}"

    @pytest.mark.parametrize("value", ["", "   ", None, True, "bad\x00path", "\\\\.\\PhysicalDrive0", "C:relative"])
    def test_other_path_key_refuses_blank_and_malformed(self, patch_refused, value):
        assert patch_refused({"ROMS_PATH": value}).startswith("ROMS_PATH")

    def test_refused_batch_changes_no_stored_value(self, patch_refused, tmp_path):
        valid = tmp_path / "new_library"
        valid.mkdir()

        patch_refused({"delete_original_on_upload": True, "LIBRARY_PATH": str(valid), "ROMS_PATH": ""})

    def test_every_value_is_checked_before_the_first_write(self, monkeypatch):
        """A UNC value is judged against the configured roots, so a write between
        checks could refuse a later value after an earlier one landed."""
        import backend.service.utils.path_utils as path_utils
        import backend.service.utils.settings as settings_state

        state = {"SOFTWARE_PATH": "old"}
        roots_seen: list = []
        monkeypatch.setattr(settings_state, "_state", state)
        monkeypatch.setattr(settings_state, "_persist", lambda key, val: None)
        monkeypatch.setattr(path_utils, "normalise_path", lambda raw: roots_seen.append(state["SOFTWARE_PATH"]) or raw)

        settings_state.set_paths({"SOFTWARE_PATH": "new", "MEDIA_PATH": "other"})

        assert roots_seen == ["old", "old"]
        assert state == {"SOFTWARE_PATH": "new", "MEDIA_PATH": "other"}


# ---------------------------------------------------------------------------
# owner_only keys, refused values and typed reads
# ---------------------------------------------------------------------------


_OWNER_ONLY_UPDATES = {
    "PIN_PEPPER": "pepper",
    "THEGAMESDB_API_KEY": "key",
    "AI_API_KEY": "key",
    "IGDB_CLIENT_ID": "client-id",
    "IGDB_CLIENT_SECRET": "client-secret",
    "igdb_access_token": "token",
    "igdb_access_token_expires_at": "1",
    "metadata_provider": "igdb",
    "metadata_fetch_enabled": True,
}


_PATH_AND_LIBRARY_UPDATES = {
    "LIBRARY_PATH": "any",
    "ROMS_PATH": "any",
    "delete_media_on_removal": True,
    "delete_original_on_upload": True,
    "launch_history_retention": "1_week",
    "suppress_confirmations": True,
}


class TestOwnerOnlyKeys:
    def test_registry_marks_every_key_owner_only(self):
        from backend.service.utils.settings import SETTINGS

        assert all(spec.owner_only for spec in SETTINGS.values())

    @pytest.mark.parametrize(("key", "value"), list((_OWNER_ONLY_UPDATES | _PATH_AND_LIBRARY_UPDATES).items()))
    def test_non_owner_gets_403_and_nothing_is_written(self, stored_settings, key, value):
        resp = stored_settings.patch({key: value})

        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"] == "Only the owner can change this setting."
        assert stored_settings.writes == []

    def test_owner_check_runs_before_any_validation(self, stored_settings):
        resp = stored_settings.patch({"not_a_setting": "x", "ROMS_PATH": "", "THEGAMESDB_API_KEY": "a\nb"})

        assert resp.status_code == 403, resp.text
        assert stored_settings.writes == []

    def test_mixed_batch_with_one_refused_key_writes_nothing(self, stored_settings, tmp_path):
        resp = stored_settings.patch({"delete_media_on_removal": True, "ROMS_PATH": str(tmp_path), "AI_API_KEY": "key"})

        assert resp.status_code == 403, resp.text
        assert stored_settings.writes == []
        assert stored_settings.state == stored_settings.before

    def test_owner_can_write_every_writable_owner_only_key(self, stored_settings):
        from backend.service.utils.settings import SETTINGS

        updates = {key: value for key, value in _OWNER_ONLY_UPDATES.items() if SETTINGS[key].writable}

        resp = stored_settings.patch(updates, owner=True)

        assert resp.status_code == 200, resp.text
        assert dict(stored_settings.writes) == updates

    def test_owner_can_write_path_keys_and_library_defaults(self, stored_settings, tmp_path):
        updates = {"ROMS_PATH": str(tmp_path), "delete_media_on_removal": True, "launch_history_retention": "1_week"}

        resp = stored_settings.patch(updates, owner=True)

        assert resp.status_code == 200, resp.text
        assert dict(stored_settings.writes) == updates | {"ROMS_PATH": str(tmp_path.resolve())}

    @pytest.mark.parametrize(("owner", "status"), [(False, 403), (True, 200)])
    def test_library_path_route_is_owner_only(self, stored_settings, tmp_path, owner, status):
        resp = stored_settings.library_path("media_path", str(tmp_path), owner=owner)

        assert resp.status_code == status, resp.text
        assert stored_settings.writes == ([("MEDIA_PATH", str(tmp_path.resolve()))] if owner else [])


class TestPathSettingsRefuseAppOwnedPaths:
    @pytest.mark.parametrize("key", ["LIBRARY_PATH", "SOFTWARE_PATH", "ROMS_PATH"])
    def test_patch_is_422_and_writes_nothing(self, stored_settings, protected_target, key):  # noqa: F811
        resp = stored_settings.patch({"delete_media_on_removal": True, key: protected_target}, owner=True)

        assert resp.status_code == 422, resp.text
        assert resp.json() == {"detail": "This path cannot be used."}
        assert stored_settings.writes == []

    @pytest.mark.parametrize("key", ["library_path", "media_path"])
    def test_library_path_route_is_422_and_writes_nothing(self, stored_settings, protected_target, key):  # noqa: F811
        resp = stored_settings.library_path(key, protected_target, owner=True)

        assert resp.status_code == 422, resp.text
        assert resp.json() == {"detail": "This path cannot be used."}
        assert stored_settings.writes == []

    @pytest.mark.parametrize("name", ["config", "logs", "database", "backend"])
    def test_app_folder_is_refused(self, stored_settings, app_root, name):  # noqa: F811
        (app_root / name).mkdir(exist_ok=True)

        resp = stored_settings.library_path("library_path", str(app_root / name), owner=True)

        assert resp.status_code == 422, resp.text
        assert stored_settings.writes == []


_SHARED_READ_KEYS = {"metadata_provider", "metadata_fetch_enabled"}


class TestOwnerOnlyKeyVisibility:
    def test_registry_shares_every_key_but_the_secrets(self):
        from backend.service.utils.settings import SETTINGS

        secrets = set(_OWNER_ONLY_UPDATES) - _SHARED_READ_KEYS
        assert {key for key, spec in SETTINGS.items() if not spec.shared_read} == secrets

    @pytest.mark.parametrize("is_owner", [False, True])
    @pytest.mark.parametrize("route", ["", "/library-defaults", "/first-run-status"])
    def test_response_carries_only_the_owner_only_keys_its_reader_may_see(
        self, http_client, monkeypatch, route, is_owner
    ):
        import backend.service.utils.settings as settings_state
        from backend.api.routes import settings as settings_routes

        c, db, app = http_client
        monkeypatch.setattr(settings_state, "_state", {**_OWNER_ONLY_UPDATES, "delete_media_on_removal": False})
        monkeypatch.setattr(settings_state, "compute_setup_status", lambda: [])
        monkeypatch.setattr(settings_routes, "get_settings", lambda: settings_state)
        _set_active_user(app, _make_user(db, is_owner=is_owner, can_manage_settings=True, can_manage_game=True))

        resp = c.get(f"/api/v1/settings{route}")

        assert resp.status_code == 200, resp.text
        body = resp.json()
        restricted = {key.lower() for key in _OWNER_ONLY_UPDATES}
        found = {key.lower() for key in body} & restricted
        expected = set()
        if route == "":
            expected = _SHARED_READ_KEYS | ({"igdb_access_token_expires_at"} if is_owner else set())
        assert found == expected


class TestRefusedWrites:
    def test_unknown_key_is_422_and_nothing_is_written(self, stored_settings):
        resp = stored_settings.patch({"delete_media_on_removal": True, "not_a_setting": "x"}, owner=True)

        assert resp.status_code == 422, resp.text
        assert "not_a_setting" in resp.json()["detail"]
        assert stored_settings.writes == []

    @pytest.mark.parametrize("value", ["a\nPIN_PEPPER=x", "a\r", "a\x00", "a\tb", "a b"])
    def test_control_characters_are_refused_before_any_write(self, stored_settings, value):
        resp = stored_settings.patch({"delete_media_on_removal": True, "THEGAMESDB_API_KEY": value}, owner=True)

        assert resp.status_code == 422, resp.text
        assert stored_settings.writes == []

    def test_boolean_secret_saves_nothing_else_in_the_batch(self, stored_settings, tmp_path):
        resp = stored_settings.patch(
            {"ROMS_PATH": str(tmp_path / "new"), "delete_media_on_removal": True, "THEGAMESDB_API_KEY": True},
            owner=True,
        )

        assert resp.status_code == 422, resp.text
        assert stored_settings.writes == []
        assert stored_settings.state == stored_settings.before

    def test_pin_pepper_route_refuses_control_characters(self, http_client, monkeypatch):
        from backend.service.utils import env_secrets

        c, db, app = http_client
        monkeypatch.setattr(env_secrets, "get_env_secret", lambda key: "")
        set_calls: list = []
        monkeypatch.setattr(env_secrets, "set_env_secret", lambda key, value: set_calls.append((key, value)))
        _set_active_user(app, _make_user(db, is_owner=True))

        resp = c.patch("/api/v1/settings/pin-pepper", json={"pepper": "a\nMEDIA_PATH=x"})

        assert resp.status_code == 422, resp.text
        assert set_calls == []


class TestSecretLengthLimit:
    def test_patch_writes_a_secret_at_the_limit(self, stored_settings):
        from backend.service.utils.env_secrets import MAX_SECRET_LENGTH

        value = "k" * MAX_SECRET_LENGTH

        resp = stored_settings.patch({"THEGAMESDB_API_KEY": value}, owner=True)

        assert resp.status_code == 200, resp.text
        assert stored_settings.writes == [("THEGAMESDB_API_KEY", value)]

    def test_patch_over_the_limit_writes_nothing(self, stored_settings):
        from backend.service.utils.env_secrets import MAX_SECRET_LENGTH

        resp = stored_settings.patch(
            {"delete_media_on_removal": True, "THEGAMESDB_API_KEY": "k" * (MAX_SECRET_LENGTH + 1)},
            owner=True,
        )

        assert resp.status_code == 422, resp.text
        assert stored_settings.writes == []
        assert stored_settings.state == stored_settings.before

    @pytest.mark.parametrize(("extra", "status"), [(0, 200), (1, 422)])
    def test_pin_pepper_route_limit(self, http_client, monkeypatch, extra, status):
        from backend.service.utils import env_secrets

        c, db, app = http_client
        monkeypatch.setattr(env_secrets, "get_env_secret", lambda key: "")
        set_calls: list = []
        monkeypatch.setattr(env_secrets, "set_env_secret", lambda key, value: set_calls.append((key, value)))
        sub = _make_user(db, name="Sub", pin_hash="some-hash")
        _set_active_user(app, _make_user(db, name="Owner", is_owner=True))
        pepper = "p" * (env_secrets.MAX_SECRET_LENGTH + extra)

        resp = c.patch("/api/v1/settings/pin-pepper", json={"pepper": pepper})

        assert resp.status_code == status, resp.text
        assert set_calls == ([("PIN_PEPPER", pepper)] if status == 200 else [])
        db.refresh(sub)
        assert sub.pin_hash == (None if status == 200 else "some-hash")


class TestFirstRunStatus:
    """No active user is set, so every request here is unauthenticated."""

    def test_before_setup_returns_only_the_wizard_fields(self, http_client, monkeypatch, tmp_path):
        import backend.service.utils.emulator_catalog as catalog
        import backend.service.utils.settings as settings_state
        from backend.api.routes import settings as settings_routes

        c, db, app = http_client
        binary = tmp_path / "emulator.exe"
        binary.write_bytes(b"x")
        monkeypatch.setattr(catalog, "load_catalog", lambda: [{"slug": "dosbox-x", "required": True}])
        monkeypatch.setattr(catalog, "get_install_path", lambda slug: binary)
        monkeypatch.setattr(settings_routes, "get_settings", lambda: settings_state)

        resp = c.get("/api/v1/settings/first-run-status")

        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "first_run_complete": False,
            "owner_exists": False,
            "emulators": [{"required": True, "available": True}],
        }

    def test_after_setup_returns_only_what_routing_needs(self, http_client):
        from backend.models.settings import Settings

        c, db, app = http_client
        db.add(Settings(key="first_run_complete", value="true"))
        db.commit()
        _make_user(db, name="Owner", is_owner=True)

        resp = c.get("/api/v1/settings/first-run-status")

        assert resp.status_code == 200, resp.text
        assert resp.json() == {"first_run_complete": True}


class TestTypedReads:
    @pytest.mark.parametrize(
        "key",
        [
            "delete_media_on_removal",
            "delete_original_on_upload",
            "metadata_fetch_enabled",
            "reset_db",
            "ALLOW_NETWORK_ACCESS",
        ],
    )
    def test_string_false_reads_as_false(self, monkeypatch, key):
        import backend.service.utils.settings as settings_state

        monkeypatch.setattr(settings_state, "_state", {key: "false"})

        assert settings_state.get(key, False) is False

    def test_int_setting_parses_or_falls_back_to_the_default(self, monkeypatch):
        import backend.service.utils.settings as settings_state

        monkeypatch.setattr(settings_state, "_state", {"UPLOAD_MAX_BYTES": "12"})
        assert settings_state.get("UPLOAD_MAX_BYTES", 5) == 12

        monkeypatch.setattr(settings_state, "_state", {"UPLOAD_MAX_BYTES": "lots"})
        assert settings_state.get("UPLOAD_MAX_BYTES", 5) == 5

    def test_routes_and_delete_choice_read_string_false_as_false(self, http_client, monkeypatch):
        import backend.core.settings as core_settings
        import backend.service.utils.settings as settings_state
        from backend.api.routes import settings as settings_routes
        from backend.service.media.delete import should_delete_media

        c, db, app = http_client
        stored = {"delete_media_on_removal": "false", "delete_original_on_upload": "false"}
        monkeypatch.setattr(settings_state, "_state", dict(stored))
        monkeypatch.setattr(settings_routes, "get_settings", lambda: settings_state)
        monkeypatch.setattr(core_settings, "get_settings", lambda: settings_state)
        _set_active_user(app, _make_user(db, is_owner=True))
        expected = {"delete_media_on_removal": False, "delete_original_on_upload": False}

        assert c.get("/api/v1/settings/library-defaults").json() == expected
        assert c.get("/api/v1/settings").json() == expected
        assert should_delete_media(None) is False


class TestMetadataFetchEnabledSetting:
    def test_default_is_false(self):
        from backend.service.utils.settings import _DEFAULTS

        assert _DEFAULTS["metadata_fetch_enabled"] is False

    def test_settings_manager_non_owner_refused_403_and_nothing_written(self, http_client, monkeypatch):
        from backend.api.routes import settings as settings_routes

        c, db, app = http_client
        _set_active_user(app, _make_user(db, can_manage_settings=True, is_admin=True))
        recorder = _RecordingSettings()
        monkeypatch.setattr(settings_routes, "get_settings", lambda: recorder)

        resp = c.patch("/api/v1/settings", json={"updates": {"metadata_fetch_enabled": True}})

        assert resp.status_code == 403, resp.text
        assert recorder.flags == []

    def test_non_owner_refused_even_when_mixed_with_writable_keys(self, http_client, monkeypatch):
        from backend.api.routes import settings as settings_routes

        c, db, app = http_client
        _set_active_user(app, _make_user(db, can_manage_settings=True))
        recorder = _RecordingSettings()
        monkeypatch.setattr(settings_routes, "get_settings", lambda: recorder)

        resp = c.patch(
            "/api/v1/settings",
            json={"updates": {"metadata_provider": "igdb", "metadata_fetch_enabled": True}},
        )

        assert resp.status_code == 403, resp.text
        assert recorder.flags == []

    @pytest.mark.parametrize("value", [True, False])
    def test_owner_can_write(self, http_client, monkeypatch, value):
        from backend.api.routes import settings as settings_routes

        c, db, app = http_client
        _set_active_user(app, _make_user(db, is_owner=True))
        recorder = _RecordingSettings()
        monkeypatch.setattr(settings_routes, "get_settings", lambda: recorder)

        resp = c.patch("/api/v1/settings", json={"updates": {"metadata_fetch_enabled": value}})

        assert resp.status_code == 200, resp.text
        assert recorder.flags == [("metadata_fetch_enabled", value)]

    @pytest.mark.parametrize("value", ["true", "yes", None])
    def test_owner_non_bool_rejected_422(self, http_client, monkeypatch, value):
        from backend.api.routes import settings as settings_routes

        c, db, app = http_client
        _set_active_user(app, _make_user(db, is_owner=True))
        recorder = _RecordingSettings()
        monkeypatch.setattr(settings_routes, "get_settings", lambda: recorder)

        resp = c.patch("/api/v1/settings", json={"updates": {"metadata_fetch_enabled": value}})

        assert resp.status_code == 422, resp.text
        assert recorder.flags == []


# ---------------------------------------------------------------------------
# PATCH /pin-pepper
# ---------------------------------------------------------------------------


class TestPatchPinPepper:
    def test_403_for_non_owner(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db))

        resp = c.patch("/api/v1/settings/pin-pepper", json={"pepper": "new-pepper"})

        assert resp.status_code == 403, resp.text

    def test_same_pepper_is_a_noop(self, http_client, monkeypatch):
        from backend.service.utils import env_secrets

        c, db, app = http_client
        monkeypatch.setattr(env_secrets, "get_env_secret", lambda key: "current-pepper")
        set_calls = []
        monkeypatch.setattr(env_secrets, "set_env_secret", lambda key, value: set_calls.append((key, value)))
        _set_active_user(app, _make_user(db, is_owner=True))

        resp = c.patch("/api/v1/settings/pin-pepper", json={"pepper": "current-pepper"})

        assert resp.status_code == 200, resp.text
        assert resp.json() == {"pepper_enabled": True, "owner_rehashed": False, "sub_accounts_reset": []}
        assert set_calls == []

    def test_rotation_with_no_existing_owner_pin_clears_sub_account_pins(self, http_client, monkeypatch):
        """Owner has no pin_hash set yet (pin_hash=None), so the re-hash/
        verify branch is skipped entirely; sub-accounts with a pin_hash are
        still cleared and re-armed for the admin reset-pin flow."""
        from backend.service.utils import env_secrets

        c, db, app = http_client
        monkeypatch.setattr(env_secrets, "get_env_secret", lambda key: "old-pepper")
        set_calls = []
        monkeypatch.setattr(env_secrets, "set_env_secret", lambda key, value: set_calls.append((key, value)))

        owner = _make_user(db, name="Owner", is_owner=True, pin_hash=None)
        sub = _make_user(db, name="Sub", pin_hash="some-hash", pin_required=False)
        _set_active_user(app, owner)

        resp = c.patch("/api/v1/settings/pin-pepper", json={"pepper": "new-pepper"})

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["owner_rehashed"] is False
        assert body["sub_accounts_reset"] == ["Sub"]
        assert set_calls == [("PIN_PEPPER", "new-pepper")]

        db.refresh(sub)
        assert sub.pin_hash is None
        assert sub.pin_required is True

    def test_failed_commit_restores_an_over_length_old_pepper(self, http_client, isolated_env, monkeypatch):  # noqa: F811
        env_file, env_secrets = isolated_env
        old_pepper = "p" * (env_secrets.MAX_SECRET_LENGTH + 1)
        env_file.write_text(f"PIN_PEPPER={old_pepper}\n", encoding="utf-8")

        c, db, app = http_client
        owner = _make_user(db, name="Owner", is_owner=True)
        sub = _make_user(db, name="Sub", pin_hash="some-hash")
        _set_active_user(app, owner)

        def _fail_commit():
            raise RuntimeError("simulated commit failure")

        monkeypatch.setattr(db, "commit", _fail_commit)

        # The commit error surfaces, not a length error from the restoring write.
        with pytest.raises(RuntimeError, match="simulated commit failure"):
            c.patch("/api/v1/settings/pin-pepper", json={"pepper": "new-pepper"})

        assert env_file.read_text(encoding="utf-8") == f"PIN_PEPPER='{old_pepper}'\n"
        assert env_secrets.get_env_secret("PIN_PEPPER") == old_pepper
        db.refresh(sub)
        assert sub.pin_hash == "some-hash"
