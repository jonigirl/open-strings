"""Tests for src.utils.dataforge_diff."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from src.utils.dataforge_contract import DATAFORGE_CATEGORY_SUBTREES
from src.utils.dataforge_diff import (
    CATEGORY_SUBTREES,
    MANIFEST_FILE,
    _hash_file,
    dirty_categories,
    update_manifest,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_xml(path: Path, content: str = "<root/>") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


# ---------------------------------------------------------------------------
# _hash_file
# ---------------------------------------------------------------------------


class TestHashFile:
    def test_returns_hex_string(self, tmp_path: Path) -> None:
        f = tmp_path / "a.xml"
        f.write_bytes(b"hello")
        result = _hash_file(f)
        assert isinstance(result, str)
        assert len(result) == 64
        assert all(c in "0123456789abcdef" for c in result)

    def test_same_content_same_hash(self, tmp_path: Path) -> None:
        a = tmp_path / "a.xml"
        b = tmp_path / "b.xml"
        a.write_bytes(b"content")
        b.write_bytes(b"content")
        assert _hash_file(a) == _hash_file(b)

    def test_different_content_different_hash(self, tmp_path: Path) -> None:
        a = tmp_path / "a.xml"
        b = tmp_path / "b.xml"
        a.write_bytes(b"foo")
        b.write_bytes(b"bar")
        assert _hash_file(a) != _hash_file(b)


# ---------------------------------------------------------------------------
# update_manifest
# ---------------------------------------------------------------------------


class TestUpdateManifest:
    def test_creates_manifest_file(self, tmp_path: Path) -> None:
        _write_xml(tmp_path / "foundry" / "records" / "entities" / "spaceships" / "ship.xml")
        update_manifest(tmp_path)
        assert (tmp_path / MANIFEST_FILE).exists()

    def test_manifest_contains_relative_path(self, tmp_path: Path) -> None:
        rel = "foundry/records/entities/spaceships/ship.xml"
        _write_xml(tmp_path / rel)
        update_manifest(tmp_path)
        data = json.loads((tmp_path / MANIFEST_FILE).read_text(encoding="utf-8"))
        assert rel in data

    def test_manifest_entry_has_mtime_and_sha256(self, tmp_path: Path) -> None:
        rel = "foundry/records/entities/spaceships/ship.xml"
        _write_xml(tmp_path / rel)
        update_manifest(tmp_path)
        data = json.loads((tmp_path / MANIFEST_FILE).read_text(encoding="utf-8"))
        entry = data[rel]
        assert "mtime" in entry
        assert "sha256" in entry
        assert len(entry["sha256"]) == 64

    def test_empty_dir_produces_empty_manifest(self, tmp_path: Path) -> None:
        update_manifest(tmp_path)
        data = json.loads((tmp_path / MANIFEST_FILE).read_text(encoding="utf-8"))
        assert data == {}

    def test_non_xml_files_are_excluded(self, tmp_path: Path) -> None:
        (tmp_path / "file.txt").write_text("ignored", encoding="utf-8")
        _write_xml(tmp_path / "foundry" / "records" / "entities" / "spaceships" / "ship.xml")
        update_manifest(tmp_path)
        data = json.loads((tmp_path / MANIFEST_FILE).read_text(encoding="utf-8"))
        assert all(k.endswith(".xml") for k in data)

    def test_progress_callback_called(self, tmp_path: Path) -> None:
        for i in range(3):
            _write_xml(tmp_path / "foundry" / "records" / f"file{i}.xml")
        calls: list[tuple] = []
        update_manifest(tmp_path, progress_callback=lambda c, t, m: calls.append((c, t, m)))
        assert calls  # at least one call made

    def test_progress_callback_reports_intermediate_batch(self, tmp_path: Path) -> None:
        for index in range(256):
            _write_xml(tmp_path / "foundry" / "records" / f"file{index}.xml")
        calls: list[tuple[int, int, str]] = []

        update_manifest(
            tmp_path, progress_callback=lambda completed, total, message: calls.append((completed, total, message))
        )

        assert any(completed == 256 and total == 256 for completed, total, _ in calls)


# ---------------------------------------------------------------------------
# dirty_categories
# ---------------------------------------------------------------------------


class TestDirtyCategories:
    def test_returns_none_when_no_manifest(self, tmp_path: Path) -> None:
        _write_xml(tmp_path / "foundry" / "records" / "entities" / "spaceships" / "ship.xml")
        result = dirty_categories(tmp_path)
        assert result is None

    def test_returns_none_when_manifest_is_corrupt(self, tmp_path: Path) -> None:
        _write_xml(tmp_path / "foundry" / "records" / "entities" / "spaceships" / "ship.xml")
        (tmp_path / MANIFEST_FILE).write_text("{not valid json", encoding="utf-8")

        assert dirty_categories(tmp_path) is None

    def test_returns_empty_set_when_nothing_changed(self, tmp_path: Path) -> None:
        _write_xml(tmp_path / "foundry" / "records" / "entities" / "spaceships" / "ship.xml")
        update_manifest(tmp_path)
        result = dirty_categories(tmp_path)
        assert result == set()

    def test_clean_cache_rehashes_all_xml(self, tmp_path: Path, monkeypatch) -> None:
        ship = tmp_path / "foundry" / "records" / "entities" / "spaceships" / "ship.xml"
        mission = tmp_path / "foundry" / "records" / "missionbroker" / "pu_missions" / "mission.xml"
        _write_xml(ship)
        _write_xml(mission)
        update_manifest(tmp_path)

        from src.utils.dataforge_diff import _hash_file as real_hash

        hashed: list[Path] = []

        def track_hash(path: Path) -> str:
            hashed.append(path)
            return real_hash(path)

        monkeypatch.setattr("src.utils.dataforge_diff._hash_file", track_hash)

        assert dirty_categories(tmp_path) == set()
        assert set(hashed) == {ship, mission}

    def test_legacy_hash_only_manifest_remains_compatible(self, tmp_path: Path) -> None:
        ship = tmp_path / "foundry" / "records" / "entities" / "spaceships" / "ship.xml"
        _write_xml(ship)
        update_manifest(tmp_path)
        manifest_path = tmp_path / MANIFEST_FILE
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        entry = manifest["foundry/records/entities/spaceships/ship.xml"]
        entry.pop("size")
        entry.pop("mtime_ns")
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        assert dirty_categories(tmp_path) == set()

    def test_same_size_timestamp_preserved_edit_is_dirty(self, tmp_path: Path) -> None:
        ship = tmp_path / "foundry" / "records" / "entities" / "spaceships" / "ship.xml"
        _write_xml(ship, "<root>A</root>")
        update_manifest(tmp_path)
        before = ship.stat()
        ship.write_text("<root>B</root>", encoding="utf-8")
        import os

        os.utime(ship, ns=(before.st_atime_ns, before.st_mtime_ns))

        assert "ships" in dirty_categories(tmp_path)

    def test_returns_dirty_category_when_file_changes(self, tmp_path: Path) -> None:
        ship = tmp_path / "foundry" / "records" / "entities" / "spaceships" / "ship.xml"
        _write_xml(ship, "<root>v1</root>")
        update_manifest(tmp_path)

        ship.write_text("<root>v2</root>", encoding="utf-8")
        # Force mtime difference so the diff check is triggered
        import time

        time.sleep(0.01)
        ship.touch()

        result = dirty_categories(tmp_path)
        assert result is not None
        assert "ships" in result

    def test_overlapping_weapon_path_marks_all_dependent_categories(self, tmp_path: Path) -> None:
        weapon = tmp_path / "foundry" / "records" / "entities" / "scitem" / "ships" / "weapons" / "gun.xml"
        _write_xml(weapon, "<root>v1</root>")
        update_manifest(tmp_path)
        weapon.write_text("<root>v2</root>", encoding="utf-8")

        result = dirty_categories(tmp_path)

        assert result == {"ships", "components", "ship_weapons", "fps_weapons", "missions", "commodities", "journal"}

    @pytest.mark.parametrize(
        "subpath",
        [
            "ships/controller",
            "ships/armor",
            "weapons/magazines",
            "weapons/weapon_modifier",
            "ships/fuel_intakes",
            "ships/fueltanks",
            "ships/lifesupport",
            "ships/countermeasures",
            "ships/missiles",
            "carryables",
        ],
    )
    def test_shared_scitem_change_routes_to_translated_outputs(self, tmp_path, subpath):
        from src.utils.app_constants import DIFF_CATEGORY_TO_GENERATOR_KEYS, ENHANCEMENTS_FILES

        source = tmp_path / "foundry/records/entities/scitem" / subpath / "example.xml"
        _write_xml(source, '<Record value="A"/>')
        update_manifest(tmp_path)
        _write_xml(source, '<Record value="B"/>')
        dirty = dirty_categories(tmp_path)
        translated = {key for category in dirty for key in DIFF_CATEGORY_TO_GENERATOR_KEYS[category]}
        assert translated == set(ENHANCEMENTS_FILES)

    def test_spaceship_change_routes_to_ships_and_mission_names(self, tmp_path):
        from src.utils.app_constants import DIFF_CATEGORY_TO_GENERATOR_KEYS

        source = tmp_path / "foundry/records/entities/spaceships/example.xml"
        _write_xml(source, '<Record value="A"/>')
        update_manifest(tmp_path)
        _write_xml(source, '<Record value="B"/>')
        translated = {
            key for category in dirty_categories(tmp_path) for key in DIFF_CATEGORY_TO_GENERATOR_KEYS[category]
        }
        assert translated == {"ship_descs", "mission_rewards"}

    @pytest.mark.parametrize(
        ("entity_path", "expected"),
        [
            ("entities/groundvehicles/example.xml", {"missions", "ships"}),
            ("actor/actors/argo_atls_example.xml", {"missions"}),
            ("actor/actors/00000000-0000-0000-0000-000000000001.xml", {"missions"}),
        ],
    )
    def test_new_reward_name_change_routes_to_missions(self, tmp_path, entity_path, expected):
        from src.utils.app_constants import DIFF_CATEGORY_TO_GENERATOR_KEYS

        source = tmp_path / "foundry/records" / entity_path
        _write_xml(source, '<Record value="A"/>')
        update_manifest(tmp_path)
        _write_xml(source, '<Record value="B"/>')
        dirty = dirty_categories(tmp_path)
        assert dirty == expected
        assert "mission_rewards" in {key for category in dirty for key in DIFF_CATEGORY_TO_GENERATOR_KEYS[category]}

    def test_returns_empty_set_when_content_unchanged_despite_mtime(self, tmp_path: Path) -> None:
        ship = tmp_path / "foundry" / "records" / "entities" / "spaceships" / "ship.xml"
        _write_xml(ship, "<root/>")
        update_manifest(tmp_path)

        # Re-write identical content — same sha256, different mtime
        ship.write_text("<root/>", encoding="utf-8")

        result = dirty_categories(tmp_path)
        assert result == set()

    def test_added_file_triggers_correct_category(self, tmp_path: Path) -> None:
        _write_xml(tmp_path / "foundry" / "records" / "entities" / "spaceships" / "existing.xml")
        update_manifest(tmp_path)

        _write_xml(tmp_path / "foundry" / "records" / "entities" / "spaceships" / "new.xml")
        result = dirty_categories(tmp_path)
        assert result is not None
        assert "ships" in result

    def test_removed_file_triggers_correct_category(self, tmp_path: Path) -> None:
        ship = tmp_path / "foundry" / "records" / "entities" / "spaceships" / "ship.xml"
        _write_xml(ship)
        update_manifest(tmp_path)

        ship.unlink()
        result = dirty_categories(tmp_path)
        assert result is not None
        assert "ships" in result

    def test_change_in_untracked_path_returns_empty_dirty(self, tmp_path: Path) -> None:
        known = tmp_path / "foundry" / "records" / "entities" / "spaceships" / "ship.xml"
        _write_xml(known)
        update_manifest(tmp_path)

        # Add a file in a path not covered by any CATEGORY_SUBTREES entry
        _write_xml(tmp_path / "foundry" / "records" / "unknown_category" / "file.xml")
        result = dirty_categories(tmp_path)
        # Result is not None (manifest exists, change detected) but the
        # changed path doesn't map to any known category
        assert result is not None
        assert result == set()


# ---------------------------------------------------------------------------
# CATEGORY_SUBTREES path correctness
# ---------------------------------------------------------------------------


class TestCategorySubtreesPaths:
    """Verify that CATEGORY_SUBTREES paths actually match snapshot entries.

    Paths in the manifest are relative to the libs/ cache_dir, so every
    valid subtree prefix must start with 'foundry/records/'.
    """

    def test_all_prefixes_start_with_foundry_records(self) -> None:
        for category, subtrees in CATEGORY_SUBTREES.items():
            for prefix in subtrees:
                assert prefix.startswith("foundry/records/"), (
                    f"CATEGORY_SUBTREES[{category!r}] has prefix {prefix!r} "
                    "that does not start with 'foundry/records/' — "
                    "paths are relative to libs/ so the foundry/records/ prefix is required"
                )

    def test_ships_category_covers_spaceships(self) -> None:
        test_path = "foundry/records/entities/spaceships/DRAK_Cutlass_Black.xml"
        matches = [cat for cat, subtrees in CATEGORY_SUBTREES.items() if any(test_path.startswith(p) for p in subtrees)]
        assert "ships" in matches, f"'ships' not matched by {test_path!r}"

    @pytest.mark.parametrize(
        ("test_path", "category"),
        [
            ("foundry/records/entities/groundvehicles/misc_raptor.xml", "ships"),
            ("foundry/records/damage/undersuitarmor.xml", "components"),
        ],
    )
    def test_category_covers_vehicle_and_resistance_records(self, test_path: str, category: str) -> None:
        matches = [cat for cat, subtrees in CATEGORY_SUBTREES.items() if any(test_path.startswith(p) for p in subtrees)]
        assert category in matches, f"{category!r} not matched by {test_path!r}"

    def test_missions_category_covers_contractgenerator(self) -> None:
        test_path = "foundry/records/contracts/contractgenerator/vaughn_gen.xml"
        matches = [cat for cat, subtrees in CATEGORY_SUBTREES.items() if any(test_path.startswith(p) for p in subtrees)]
        assert "missions" in matches, f"'missions' not matched by {test_path!r}"

    def test_no_legacy_bare_entities_prefix(self) -> None:
        for category, subtrees in CATEGORY_SUBTREES.items():
            for prefix in subtrees:
                assert not prefix.startswith("entities/"), (
                    f"CATEGORY_SUBTREES[{category!r}] has legacy bare prefix {prefix!r} "
                    "— should start with 'foundry/records/entities/'"
                )

    def test_no_dead_entities_ships_path(self) -> None:
        all_prefixes = [p for subtrees in CATEGORY_SUBTREES.values() for p in subtrees]
        assert "entities/ships" not in all_prefixes
        assert "foundry/records/entities/ships" not in all_prefixes

    def test_no_dead_itemports_path(self) -> None:
        all_prefixes = [p for subtrees in CATEGORY_SUBTREES.values() for p in subtrees]
        assert "entities/itemports" not in all_prefixes
        assert "foundry/records/entities/itemports" not in all_prefixes

    def test_category_subtrees_are_immutable(self) -> None:
        with pytest.raises(TypeError):
            DATAFORGE_CATEGORY_SUBTREES["new"] = ("foundry/records/new",)
        with pytest.raises(AttributeError):
            DATAFORGE_CATEGORY_SUBTREES["ships"].append("foundry/records/other")
