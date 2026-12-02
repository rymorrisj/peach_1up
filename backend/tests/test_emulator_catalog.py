import pytest


def test_load_catalog_returns_all_emulators():
    from backend.service.utils.emulator_catalog import load_catalog

    catalog = load_catalog()
    slugs = {e["slug"] for e in catalog}
    required = {
        "86box-roms",
        "duckstation",
        "pcsx2",
        "mesen",
        "86box",
        "flycast",
        "project64",
        "xemu",
        "dosbox-x",
    }
    assert required <= slugs


def test_get_install_path_returns_correct_path(tmp_path, monkeypatch):
    from backend.service.utils import emulator_catalog

    monkeypatch.setattr(emulator_catalog, "_BASE_DIR", tmp_path)
    binary_path = tmp_path / "dosbox-x" / "dosbox-x.exe"
    binary_path.parent.mkdir(parents=True)
    binary_path.touch()

    path = emulator_catalog.get_install_path("dosbox-x")
    assert path == binary_path


def test_get_emulator_raises_for_unknown_slug():
    from backend.service.utils.emulator_catalog import get_emulator

    with pytest.raises(ValueError, match="Unknown emulator slug"):
        get_emulator("nonexistent-slug-xyz")


# ---------------------------------------------------------------------------
# ensure_portable_mode
# ---------------------------------------------------------------------------


class TestEnsurePortableMode:
    def test_creates_sentinel_when_declared(self, tmp_path, monkeypatch):
        from backend.service.utils import emulator_catalog

        exe = tmp_path / "duckstation-qt-x64-ReleaseLTCG.exe"
        exe.touch()
        monkeypatch.setattr(emulator_catalog, "get_emulator", lambda slug: {"portable_sentinel": "portable.txt"})
        emulator_catalog.ensure_portable_mode("duckstation", exe)
        assert (tmp_path / "portable.txt").exists()

    def test_skips_when_sentinel_is_empty_string(self, tmp_path, monkeypatch):
        from backend.service.utils import emulator_catalog

        exe = tmp_path / "Mesen.exe"
        exe.touch()
        monkeypatch.setattr(emulator_catalog, "get_emulator", lambda slug: {"portable_sentinel": ""})
        emulator_catalog.ensure_portable_mode("mesen", exe)
        assert list(tmp_path.iterdir()) == [exe]

    def test_idempotent_when_sentinel_already_exists(self, tmp_path, monkeypatch):
        from backend.service.utils import emulator_catalog

        exe = tmp_path / "pcsx2-qt.exe"
        exe.touch()
        sentinel = tmp_path / "portable.txt"
        sentinel.write_text("existing")
        monkeypatch.setattr(emulator_catalog, "get_emulator", lambda slug: {"portable_sentinel": "portable.txt"})
        emulator_catalog.ensure_portable_mode("pcsx2", exe)
        assert sentinel.read_text() == "existing"

    def test_silent_for_unknown_slug(self, tmp_path):
        from backend.service.utils import emulator_catalog

        exe = tmp_path / "unknown.exe"
        exe.touch()
        emulator_catalog.ensure_portable_mode("no-such-slug", exe)


# ---------------------------------------------------------------------------
# validate_bios_from_descriptor
# ---------------------------------------------------------------------------


class TestValidateBiosFromDescriptor:
    def _make_entry(self, bios_path: str, required: bool = True) -> dict:
        return {
            "dependencies": [
                {
                    "bios_path": bios_path,
                    "display_name": "Test BIOS",
                    "required": required,
                }
            ]
        }

    def test_raises_when_bios_directory_missing(self, tmp_path, monkeypatch):
        from backend.service.utils import emulator_catalog

        monkeypatch.setattr(emulator_catalog, "get_base_path", lambda: tmp_path)
        monkeypatch.setattr(emulator_catalog, "get_emulator", lambda slug: self._make_entry("library/system/bios/ps1"))
        with pytest.raises(FileNotFoundError, match="Test BIOS"):
            emulator_catalog.validate_bios_from_descriptor("duckstation")

    def test_raises_when_bios_directory_empty(self, tmp_path, monkeypatch):
        from backend.service.utils import emulator_catalog

        bios_dir = tmp_path / "library" / "system" / "bios" / "ps1"
        bios_dir.mkdir(parents=True)
        monkeypatch.setattr(emulator_catalog, "get_base_path", lambda: tmp_path)
        monkeypatch.setattr(emulator_catalog, "get_emulator", lambda slug: self._make_entry("library/system/bios/ps1"))
        with pytest.raises(FileNotFoundError, match="empty"):
            emulator_catalog.validate_bios_from_descriptor("duckstation")

    def test_passes_when_bios_directory_populated(self, tmp_path, monkeypatch):
        from backend.service.utils import emulator_catalog

        bios_dir = tmp_path / "library" / "system" / "bios" / "ps1"
        bios_dir.mkdir(parents=True)
        (bios_dir / "scph1001.bin").write_bytes(b"\x00" * 16)
        monkeypatch.setattr(emulator_catalog, "get_base_path", lambda: tmp_path)
        monkeypatch.setattr(emulator_catalog, "get_emulator", lambda slug: self._make_entry("library/system/bios/ps1"))
        emulator_catalog.validate_bios_from_descriptor("duckstation")

    def test_noop_for_slug_with_no_bios_dependencies(self, tmp_path, monkeypatch):
        from backend.service.utils import emulator_catalog

        monkeypatch.setattr(emulator_catalog, "get_base_path", lambda: tmp_path)
        monkeypatch.setattr(emulator_catalog, "get_emulator", lambda slug: {"dependencies": []})
        emulator_catalog.validate_bios_from_descriptor("mesen")

    def test_optional_dependency_does_not_raise_when_missing(self, tmp_path, monkeypatch):
        from backend.service.utils import emulator_catalog

        monkeypatch.setattr(emulator_catalog, "get_base_path", lambda: tmp_path)
        monkeypatch.setattr(
            emulator_catalog, "get_emulator", lambda slug: self._make_entry("library/system/bios/ps1", required=False)
        )
        emulator_catalog.validate_bios_from_descriptor("duckstation")

    def test_rejects_path_escaping_project_root(self, tmp_path, monkeypatch):
        from backend.service.utils import emulator_catalog

        monkeypatch.setattr(emulator_catalog, "get_base_path", lambda: tmp_path)
        monkeypatch.setattr(emulator_catalog, "get_emulator", lambda slug: self._make_entry("../../etc/passwd"))
        with pytest.raises(ValueError, match="outside the project root"):
            emulator_catalog.validate_bios_from_descriptor("duckstation")


# ---------------------------------------------------------------------------
# cli_args_prefix in TOML descriptors
# ---------------------------------------------------------------------------


class TestCliArgsPrefixInDescriptors:
    @pytest.mark.parametrize(
        "slug,expected",
        [
            ("duckstation", ["-batch"]),
            ("pcsx2", ["-nogui", "-batch"]),
            ("mesen", []),
            ("project64", []),
        ],
    )
    def test_cli_args_prefix_declared_in_toml(self, slug, expected):
        from backend.service.utils.emulator_catalog import get_emulator

        entry = get_emulator(slug)
        assert entry.get("cli_args_prefix") == expected


# ---------------------------------------------------------------------------
# resolve_container_enabled
# ---------------------------------------------------------------------------


class TestResolveContainerEnabled:
    def test_override_true_wins_for_normal_slug(self, monkeypatch):
        from backend.service.utils import emulator_catalog

        monkeypatch.setattr(emulator_catalog, "get_emulator", lambda slug: {"container_enabled": False})
        assert emulator_catalog.resolve_container_enabled("dosbox-x", True) is True

    def test_override_false_wins_for_normal_slug(self, monkeypatch):
        from backend.service.utils import emulator_catalog

        monkeypatch.setattr(emulator_catalog, "get_emulator", lambda slug: {"container_enabled": True})
        assert emulator_catalog.resolve_container_enabled("dosbox-x", False) is False

    def test_xemu_descriptor_disabled_but_profile_override_enables(self):
        from backend.service.utils import emulator_catalog

        assert emulator_catalog.resolve_container_enabled("xemu", None) is False
        assert emulator_catalog.resolve_container_enabled("xemu", True) is True

    def test_none_override_falls_back_to_catalog_value(self, monkeypatch):
        from backend.service.utils import emulator_catalog

        monkeypatch.setattr(emulator_catalog, "get_emulator", lambda slug: {"container_enabled": True})
        monkeypatch.setattr(emulator_catalog._settings, "get", lambda key, default=None: default)
        assert emulator_catalog.resolve_container_enabled("dosbox-x", None) is True

    def test_permanently_excluded_slug_rejects_true_override(self, monkeypatch):
        from backend.service.utils import emulator_catalog

        monkeypatch.setattr(emulator_catalog, "get_emulator", lambda slug: {"container_permanently_excluded": True})
        assert emulator_catalog.resolve_container_enabled("xemu", True) is False

    def test_permanently_excluded_slug_ignores_none_override_too(self, monkeypatch):
        from backend.service.utils import emulator_catalog

        monkeypatch.setattr(emulator_catalog, "get_emulator", lambda slug: {"container_permanently_excluded": True})
        assert emulator_catalog.resolve_container_enabled("xemu", None) is False

    def test_permanently_excluded_rejection_is_logged(self, monkeypatch, caplog):
        from backend.service.utils import emulator_catalog

        monkeypatch.setattr(emulator_catalog, "get_emulator", lambda slug: {"container_permanently_excluded": True})
        with caplog.at_level("WARNING"):
            emulator_catalog.resolve_container_enabled("xemu", True)
        assert any("permanently excluded" in r.getMessage() for r in caplog.records)

    def test_permanently_excluded_false_override_does_not_log(self, monkeypatch, caplog):
        # override is falsy (False), so the warning branch (`if override:`) is not hit.
        from backend.service.utils import emulator_catalog

        monkeypatch.setattr(emulator_catalog, "get_emulator", lambda slug: {"container_permanently_excluded": True})
        with caplog.at_level("WARNING"):
            emulator_catalog.resolve_container_enabled("xemu", False)
        assert not any("permanently excluded" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# sandbox_{slug}_* rows are read strictly: only a real boolean overrides
# ---------------------------------------------------------------------------


class TestSandboxSettingsAreStrict:
    @pytest.mark.parametrize("descriptor", [True, False])
    @pytest.mark.parametrize("stored", ["false", "true", 0, 1, "", [], {}])
    def test_non_boolean_row_reads_as_the_descriptor_value(self, monkeypatch, stored, descriptor):
        from backend.service.utils import emulator_catalog as catalog

        entry = dict.fromkeys(("container_enabled", "skip_cpu_limit", "skip_memory_limit"), descriptor)
        monkeypatch.setattr(catalog, "get_emulator", lambda slug: entry)
        monkeypatch.setattr(catalog._settings, "get", lambda key, default=None: stored)

        for read in (catalog.get_container_enabled, catalog.get_skip_cpu_limit, catalog.get_skip_memory_limit):
            assert read("duckstation") is descriptor

    def test_a_real_false_row_still_takes_effect(self, monkeypatch):
        from backend.service.utils import emulator_catalog as catalog

        entry = dict.fromkeys(("container_enabled", "skip_cpu_limit", "skip_memory_limit"), True)
        monkeypatch.setattr(catalog, "get_emulator", lambda slug: entry)
        monkeypatch.setattr(catalog._settings, "get", lambda key, default=None: False)

        for read in (catalog.get_container_enabled, catalog.get_skip_cpu_limit, catalog.get_skip_memory_limit):
            assert read("duckstation") is False


# ---------------------------------------------------------------------------
# Project64: AppContainer on (experiment: rwx install_dir), durable in the descriptor
#
# These read the real config/emulators/project64.toml (no get_emulator stub),
# so they fail if the descriptor ever regresses. Only the settings store is
# stubbed, to model a fresh or recreated DB holding no sandbox_* rows.
# ---------------------------------------------------------------------------


class TestProject64ContainerEnabled:
    @pytest.fixture(autouse=True)
    def _empty_settings(self, monkeypatch):
        from backend.service.utils import emulator_catalog

        monkeypatch.setattr(emulator_catalog._settings, "get", lambda key, default=None: default)

    def test_descriptor_loads_with_container_flags(self):
        from backend.service.utils.emulator_catalog import get_emulator

        entry = get_emulator("project64")
        assert entry["container_enabled"] is True
        assert entry["container_permanently_excluded"] is False

    def test_install_dir_grants_execute(self):
        from backend.service.utils.emulator_catalog import get_emulator

        access = {e["path_key"]: e["access"] for e in get_emulator("project64")["container_broker_files"]}
        assert access["install_dir"] == "rwx"

    def test_carries_rx_secure_emulators_root_entry(self):
        from backend.service.utils.emulator_catalog import get_emulator

        entries = [e for e in get_emulator("project64")["container_broker_files"] if e["path_key"] == "emulators_root"]
        assert [(e["access"], e["mode"]) for e in entries] == [("rx", "secure")]

    def test_descriptor_validates_against_schema(self):
        from backend.service.utils.emulator_catalog import get_emulator
        from backend.service.utils.emulator_descriptor import EmulatorDescriptor

        descriptor = EmulatorDescriptor.model_validate(get_emulator("project64"))
        assert descriptor.container_enabled is True
        assert descriptor.container_permanently_excluded is False

    def test_resolves_enabled_with_no_override(self):
        from backend.service.utils import emulator_catalog

        assert emulator_catalog.resolve_container_enabled("project64", None) is True

    def test_settings_row_false_turns_container_off(self, monkeypatch):
        from backend.service.utils import emulator_catalog

        monkeypatch.setattr(
            emulator_catalog._settings,
            "get",
            lambda key, default=None: False if key == "sandbox_project64_container_enabled" else default,
        )
        assert emulator_catalog.get_container_enabled("project64") is False
        assert emulator_catalog.resolve_container_enabled("project64", None) is False

    def test_profile_or_spec_override_is_honoured_without_warning(self, caplog):
        # Profile.container_enabled and LaunchSpec.container_enabled both feed
        # the same override argument of resolve_container_enabled().
        from backend.service.utils import emulator_catalog

        with caplog.at_level("WARNING"):
            assert emulator_catalog.resolve_container_enabled("project64", True) is True
            assert emulator_catalog.resolve_container_enabled("project64", False) is False
        assert not any("permanently excluded" in r.getMessage() for r in caplog.records)

    def test_cpu_limit_is_enforced(self):
        from backend.service.utils import emulator_catalog

        assert emulator_catalog.get_emulator("project64")["skip_cpu_limit"] is False
        assert emulator_catalog.get_skip_cpu_limit("project64") is False

    def test_memory_limit_waiver_is_unchanged(self):
        # Pins the descriptor value this change deliberately left alone. It is
        # currently True (cap waived); a stored sandbox_project64_skip_memory_limit
        # = false row is what enforces the cap today. Flip this assertion only
        # in a change that decides to enforce the cap in the descriptor.
        from backend.service.utils import emulator_catalog

        assert emulator_catalog.get_emulator("project64")["skip_memory_limit"] is True
        assert emulator_catalog.get_skip_memory_limit("project64") is True

    def test_known_limitations_record_support_prompt(self):
        # LimitationsTab renders these verbatim and only styles "warning" and
        # "critical"; the schema itself accepts any string, so pin the values
        # the UI actually understands.
        from backend.service.utils.emulator_catalog import get_emulator

        limits = get_emulator("project64")["known_limitations"]
        assert {lim["severity"] for lim in limits} <= {"info", "warning", "critical"}
        text = " ".join(f"{lim['title']} {lim['description']}" for lim in limits)
        assert "Support Project64" in text


# ---------------------------------------------------------------------------
# build_media_broker_config
# ---------------------------------------------------------------------------


class TestExecutableInstallDirGrants:
    @pytest.fixture(autouse=True)
    def _empty_settings(self, monkeypatch):
        from backend.service.utils import emulator_catalog

        monkeypatch.setattr(emulator_catalog._settings, "get", lambda key, default=None: default)

    @pytest.mark.parametrize("slug", ["duckstation", "rpcs3", "pcsx2", "mesen"])
    def test_install_dir_grants_rwx(self, slug):
        from backend.service.utils.emulator_catalog import get_emulator

        access = {e["path_key"]: e["access"] for e in get_emulator(slug)["container_broker_files"]}
        assert access["install_dir"] == "rwx"


def test_emulators_root_resolves_to_parent_of_install_dir(monkeypatch, tmp_path):
    from backend.service.utils import emulator_paths

    monkeypatch.setattr(emulator_paths, "get_base_path", lambda: tmp_path)
    root = emulator_paths.resolve_derived_path("emulators_root", "project64")
    assert root == str(tmp_path / "emulators")
    assert emulator_paths.resolve_derived_path("install_dir", "project64") == str(tmp_path / "emulators" / "project64")


class TestBuildMediaBrokerConfig:
    def test_returns_none_when_container_disabled(self, tmp_path):
        from backend.service.utils.emulator_catalog import build_media_broker_config

        result = build_media_broker_config(
            "flycast", "flycast.exe", tmp_path / "game.chd", user_item_id=1, container_enabled=False
        )
        assert result is None

    def test_profile_true_builds_a_config_when_the_setting_is_false(self, tmp_path, monkeypatch):
        from backend.service.utils import emulator_catalog

        rows = {"sandbox_duckstation_container_enabled": False}
        monkeypatch.setattr(emulator_catalog._settings, "get", lambda key, default=None: rows.get(key, default))
        media_path = tmp_path / "game.cue"

        enabled = emulator_catalog.resolve_container_enabled("duckstation", True)
        result = emulator_catalog.build_media_broker_config("duckstation", "duckstation.exe", media_path, 1, enabled)

        assert result.moniker == "Peach1UP.duckstation.1"
        assert result.broker_files[-1].path == str(media_path)

    def test_builds_grant_and_inherit_broker_files_when_enabled(self, tmp_path, monkeypatch):
        from backend.service.utils import emulator_catalog
        from wincage import SandboxConfig

        media_path = tmp_path / "media" / "game.chd"
        base_config = SandboxConfig(moniker="flycast", exe_path="flycast.exe")
        monkeypatch.setattr(
            emulator_catalog, "get_container_config", lambda slug, exe_path, user_item_id=None: base_config
        )

        result = emulator_catalog.build_media_broker_config(
            "flycast", "flycast.exe", media_path, user_item_id=1, container_enabled=True
        )

        assert result is base_config
        assert len(result.broker_files) == 2
        grant, inherit = result.broker_files
        assert grant.path == str(media_path.parent)
        assert grant.access == "r"
        assert grant.mode == "grant"
        assert inherit.path == str(media_path)
        assert inherit.access == "r"
        assert inherit.mode == "inherit"
