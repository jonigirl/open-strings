"""Package a global.ini and installation instructions into a shareable ZIP."""

from __future__ import annotations

import logging
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path, PureWindowsPath

from src.utils.app_constants import AVAILABLE_CHANNELS, GLOBAL_INI_RELATIVE_PATH

logger = logging.getLogger(__name__)

_INSTALL_README = r"""Open Strings Loc-Pack - Installation

This pack is for Star Citizen's {channel} channel and English localization.
Use it only with the game patch it was exported for. You do not need to
install Open Strings.

1. Close Star Citizen and extract the ZIP to a temporary folder.
2. Find your game's {channel} folder. It contains Data.p4k.
3. If a global.ini already exists at the final path below, back it up outside
   the game folder before replacing it.
4. Open the extracted {channel} folder and copy its data folder into your
   game's {channel} folder. Merge with the existing data folder if prompted.
   The copied folders supply any missing subfolders.

   Final path: StarCitizen\{install_path}

5. Launch the game in English. If the pack does not appear, double-check the
   path and game language. If you set the language manually in user.cfg
   (next to Data.p4k), use g_language = english and keep your other settings.

To undo: close the game and restore your backup, or remove the global.ini you
copied if there was no previous file. Use a fresh pack after a game update.
"""


def default_locpack_filename(channel: str, today: datetime | None = None) -> str:
    """Return a sensible default filename for the export dialog.

    Format: ``OpenStrings-LocPack-{channel}-{YYYYMMDD}.zip``. The channel
    is included because loc-files are channel-specific (a PTU export should
    not be applied to LIVE — different stock keys); the date helps the user
    distinguish revisions when iterating.
    """
    when = today or datetime.now()
    return f"OpenStrings-LocPack-{channel}-{when.strftime('%Y%m%d')}.zip"


def _ensure_output_is_not_input(output_zip_path: Path, input_paths: list[Path]) -> None:
    output = Path(output_zip_path).resolve()
    if any(Path(input_path).resolve() == output for input_path in input_paths):
        raise ValueError("Export destination must not overwrite an input file.")


def write_locpack_zip(source_global_ini: Path, output_zip_path: Path, *, channel: str) -> int:
    """Write a ZIP with a root ``README.txt`` and the channel's localization path.

    Args:
        source_global_ini: Path to the applied ``global.ini`` in the game dir.
        output_zip_path:   Destination zip path chosen by the user.
        channel:           Game channel to use in the archive and instructions.

    Returns:
        Uncompressed size of the source file in bytes (for status feedback).

    Raises:
        FileNotFoundError: if *source_global_ini* does not exist (caller
            should prompt the user to Apply to Game first).
        ValueError: if the channel is unsupported or the ZIP would overwrite an input.
    """
    if channel not in AVAILABLE_CHANNELS:
        raise ValueError(f"Unknown channel {channel!r}; expected one of {AVAILABLE_CHANNELS}")
    if not source_global_ini.exists():
        raise FileNotFoundError(f"Applied global.ini not found: {source_global_ini}")
    _ensure_output_is_not_input(output_zip_path, [source_global_ini])

    install_path = PureWindowsPath(channel).joinpath(*GLOBAL_INI_RELATIVE_PATH.parts)
    source_size = source_global_ini.stat().st_size

    with zipfile.ZipFile(output_zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("README.txt", _INSTALL_README.format(channel=channel, install_path=install_path))
        zf.write(source_global_ini, arcname=install_path.as_posix())

    logger.info(
        "Wrote loc-pack zip: %s (source %d bytes → zip %d bytes)",
        output_zip_path,
        source_size,
        output_zip_path.stat().st_size,
    )
    return source_size


def write_shared_locpack_zip(
    base_ini_path: Path,
    sources_dict: dict[str, dict[str, str]],
    hierarchy: list[str],
    output_zip_path: Path,
    *,
    channel: str,
) -> int:
    """Write a shareable loc-pack from base and enabled enhancements only."""
    from src.merger.ini_merger import merge_ini_files, merge_sources_by_hierarchy
    from src.utils.settings import AppSettings

    _ensure_output_is_not_input(output_zip_path, [base_ini_path])
    sources = {name: values for name, values in sources_dict.items() if name != AppSettings.SOURCE_USER}
    source_order = [name for name in hierarchy if name != AppSettings.SOURCE_USER]
    merged = merge_sources_by_hierarchy(sources, source_order)

    with tempfile.TemporaryDirectory(prefix="open-strings-locpack-") as temp_dir:
        clean_global_ini = Path(temp_dir) / "global.ini"
        merge_ini_files(base_ini_path, merged, clean_global_ini)
        return write_locpack_zip(clean_global_ini, output_zip_path, channel=channel)
