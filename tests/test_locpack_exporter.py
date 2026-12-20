"""Tests for src.utils.locpack_exporter — zip packaging of applied global.ini."""

from __future__ import annotations

import shutil
import zipfile
from datetime import datetime

import pytest
from src.utils.locpack_exporter import default_locpack_filename, write_locpack_zip, write_shared_locpack_zip

pytestmark = pytest.mark.unit


# ── default_locpack_filename ──────────────────────────────────────────────────
class TestDefaultLocpackFilename:
    def test_uses_channel_and_date(self):
        result = default_locpack_filename("LIVE", today=datetime(2026, 5, 12))
        assert result == "OpenStrings-LocPack-LIVE-20260512.zip"

    def test_distinct_per_channel(self):
        """Channel-specific because LIVE/PTU stock keys diverge — applying
        a PTU export to LIVE could produce missing-key validation errors.
        Filename surfaces the channel so recipients don't mix them up."""
        live = default_locpack_filename("LIVE", today=datetime(2026, 5, 12))
        ptu = default_locpack_filename("PTU", today=datetime(2026, 5, 12))
        assert live != ptu
        assert "LIVE" in live
        assert "PTU" in ptu

    def test_has_zip_suffix(self):
        result = default_locpack_filename("EPTU", today=datetime(2026, 5, 12))
        assert result.endswith(".zip")

    def test_today_default_does_not_raise(self):
        result = default_locpack_filename("LIVE")
        assert result.startswith("OpenStrings-LocPack-LIVE-")
        assert result.endswith(".zip")

    def test_date_format_is_yyyymmdd(self):
        result = default_locpack_filename("HOTFIX", today=datetime(2026, 1, 5))
        assert "20260105" in result


# ── write_locpack_zip ─────────────────────────────────────────────────────────
class TestWriteLocpackZip:
    def test_writes_channel_folder_layout_and_root_installation_guide(self, tmp_path):
        src = tmp_path / "global.ini"
        payload = b"vehicle_NameTestShip=Test Ship\nvehicle_NameTestCar=Test Car\n"
        src.write_bytes(payload)
        dest = tmp_path / "out.zip"

        write_locpack_zip(src, dest, channel="LIVE")

        with zipfile.ZipFile(dest) as zf:
            member = "LIVE/data/Localization/english/global.ini"
            assert zf.namelist() == ["README.txt", member]
            assert zf.read(member) == payload
            guide = zf.read("README.txt").decode("utf-8")
        assert r"StarCitizen\LIVE\data\Localization\english\global.ini" in guide
        assert "copy its data folder" in guide
        assert "restore your backup" in guide

    def test_extracts_into_game_with_no_localization_subfolders(self, tmp_path):
        source = tmp_path / "global.ini"
        source.write_bytes(b"key=Shared value\n")
        dest = tmp_path / "pack.zip"
        write_locpack_zip(source, dest, channel="LIVE")

        extracted = tmp_path / "extracted"
        extracted.mkdir()
        game_live = tmp_path / "StarCitizen" / "LIVE"
        game_live.mkdir(parents=True)
        (game_live / "Data.p4k").write_bytes(b"placeholder")

        with zipfile.ZipFile(dest) as zf:
            zf.extractall(extracted)
        shutil.copytree(extracted / "LIVE" / "data", game_live / "data", dirs_exist_ok=True)

        installed = game_live / "data" / "Localization" / "english" / "global.ini"
        assert installed.read_bytes() == b"key=Shared value\n"
        assert (extracted / "README.txt").is_file()

    def test_returns_source_size(self, tmp_path):
        src = tmp_path / "global.ini"
        payload = b"key=value\n" * 100
        src.write_bytes(payload)
        dest = tmp_path / "out.zip"

        result = write_locpack_zip(src, dest, channel="LIVE")

        assert result == len(payload)

    def test_overwrite_existing(self, tmp_path):
        src = tmp_path / "global.ini"
        src.write_bytes(b"first=value\n")
        dest = tmp_path / "out.zip"
        dest.write_bytes(b"stale data")

        write_locpack_zip(src, dest, channel="LIVE")

        with zipfile.ZipFile(dest) as zf:
            assert zf.read("LIVE/data/Localization/english/global.ini") == b"first=value\n"

    def test_uses_deflate_compression(self, tmp_path):
        src = tmp_path / "global.ini"
        # Highly compressible payload to distinguish DEFLATE from STORED
        src.write_bytes(b"key=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n" * 500)
        dest = tmp_path / "out.zip"

        write_locpack_zip(src, dest, channel="LIVE")

        with zipfile.ZipFile(dest) as zf:
            info = zf.getinfo("LIVE/data/Localization/english/global.ini")
        assert info.compress_type == zipfile.ZIP_DEFLATED

    def test_rejects_an_unsupported_channel_without_overwriting_zip(self, tmp_path):
        source = tmp_path / "global.ini"
        source.write_bytes(b"key=Applied\n")
        dest = tmp_path / "out.zip"
        dest.write_bytes(b"existing")

        with pytest.raises(ValueError, match="Unknown channel"):
            write_locpack_zip(source, dest, channel=r"..\other")

        assert dest.read_bytes() == b"existing"

    def test_raises_if_source_missing(self, tmp_path):
        src = tmp_path / "does_not_exist.ini"
        dest = tmp_path / "out.zip"

        with pytest.raises(FileNotFoundError, match="Applied global.ini not found"):
            write_locpack_zip(src, dest, channel="LIVE")

    def test_refuses_to_overwrite_applied_source(self, tmp_path):
        source = tmp_path / "global.ini"
        original = b"key=Applied\n"
        source.write_bytes(original)

        with pytest.raises(ValueError, match="must not overwrite an input file"):
            write_locpack_zip(source, source, channel="LIVE")

        assert source.read_bytes() == original

    def test_shared_locpack_excludes_user_source_but_keeps_enhancements(self, tmp_path):
        base = tmp_path / "base.ini"
        base.write_text("base_key=Stock\nshared_key=Stock\npersonal_key=Stock\n", encoding="utf-8")
        sources = {
            "global": {"base_key": "Stock", "shared_key": "Stock", "personal_key": "Stock"},
            "enhancements": {"shared_key": "Enhanced"},
            "user": {"personal_key": "Personal edit", "personal_only": "Private value"},
        }
        dest = tmp_path / "shared.zip"

        write_shared_locpack_zip(base, sources, ["global", "enhancements", "user"], dest, channel="PTU")

        with zipfile.ZipFile(dest) as zf:
            member = "PTU/data/Localization/english/global.ini"
            assert zf.namelist() == ["README.txt", member]
            assert rb"StarCitizen\PTU\data\Localization\english\global.ini" in zf.read("README.txt")
            exported = zf.read(member).decode("utf-8")

        assert "base_key=Stock" in exported
        assert "shared_key=Enhanced" in exported
        assert "personal_key=Stock" in exported
        assert "Personal edit" not in exported
        assert "personal_only" not in exported

    def test_shared_locpack_refuses_to_overwrite_base(self, tmp_path):
        base = tmp_path / "base.ini"
        original = b"stock=Base\n"
        base.write_bytes(original)

        with pytest.raises(ValueError, match="must not overwrite an input file"):
            write_shared_locpack_zip(base, {"global": {"stock": "Base"}}, ["global"], base, channel="LIVE")

        assert base.read_bytes() == original
