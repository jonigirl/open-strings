"""Worker threads and dialog for Open Strings GUI operations."""

import hashlib
import importlib.util
import json
import logging
import sys
import threading
from collections import Counter
from dataclasses import replace
from pathlib import Path

from PyQt6.QtCore import QModelIndex, Qt, QThread, pyqtSignal
from PyQt6.QtGui import QColor, QMouseEvent
from PyQt6.QtWidgets import QLabel, QProgressBar, QProgressDialog, QStyledItemDelegate, QStyleOptionViewItem, QWidget

from src.utils.dataforge_contract import ENHANCEMENTS_GENERATION_CONTRACT_VERSION
from src.utils.dataforge_diff import dirty_categories
from src.utils.file_utils import atomic_write_text
from src.utils.resource import _resolve_patches_dir
from src.utils.settings import AppSettings

logger = logging.getLogger(__name__)

_BASE_INI_GENERATION_MARKER = ".enhancements_base_ini.json"
_PROGRESS_DIALOG_WIDTH = 520
_PROGRESS_DIALOG_SCREEN_MARGIN = 40
_PROGRESS_MESSAGE_LIMIT = 300


def _base_ini_identity(path: Path) -> dict[str, int | str]:
    stat = path.stat()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "sha256": digest}


def _base_ini_needs_regeneration(base_ini: Path, cache_dir: Path, categories: set[str] | None = None) -> bool:
    marker = cache_dir / _BASE_INI_GENERATION_MARKER
    try:
        recorded = json.loads(marker.read_text(encoding="utf-8"))
        selected = AppSettings.get_enabled_enhancement_categories() if categories is None else categories
        return (
            not isinstance(recorded, dict)
            or recorded.get("base_ini") != _base_ini_identity(base_ini)
            or recorded.get("generation_contract_version") != ENHANCEMENTS_GENERATION_CONTRACT_VERSION
            or not selected.issubset(recorded.get("categories", []))
        )
    except (OSError, json.JSONDecodeError):
        return True


def _record_generated_base_ini(
    base_ini: Path, cache_dir: Path, categories: set[str] | None = None, *, reset_categories: bool = False
) -> None:
    marker = cache_dir / _BASE_INI_GENERATION_MARKER
    identity = _base_ini_identity(base_ini)
    generated = set(AppSettings.get_enabled_enhancement_categories() if categories is None else categories)
    try:
        recorded = json.loads(marker.read_text(encoding="utf-8"))
        if (
            not reset_categories
            and isinstance(recorded, dict)
            and recorded.get("base_ini") == identity
            and recorded.get("generation_contract_version") == ENHANCEMENTS_GENERATION_CONTRACT_VERSION
        ):
            generated.update(recorded.get("categories", []))
    except (OSError, json.JSONDecodeError):
        pass
    atomic_write_text(
        marker,
        json.dumps(
            {
                "base_ini": identity,
                "generation_contract_version": ENHANCEMENTS_GENERATION_CONTRACT_VERSION,
                "categories": sorted(generated),
            },
            sort_keys=True,
        ),
    )


class AnimatedProgressDialog(QProgressDialog):
    """Reusable progress dialog that toggles between indeterminate and determinate.

    Starts indeterminate (range 0-0, auto-animating). Call `set_progress(completed,
    total, message)` to switch to determinate; pass total=0 to drop back to
    indeterminate for phases with an unknown extent. The phase message shows
    in the label above the bar. In determinate mode the bar displays the
    percent-complete (default Qt ``%p%`` format); indeterminate mode hides
    the bar text since there's no meaningful percentage to show.
    """

    def __init__(self, message: str, parent: QWidget | None = None, title: str = "Processing") -> None:
        super().__init__(message, None, 0, 0, parent)
        self.setWindowTitle(title)
        self.setModal(True)
        screen = self.screen()
        width = _PROGRESS_DIALOG_WIDTH
        if screen is not None:
            width = min(width, screen.availableGeometry().width() - _PROGRESS_DIALOG_SCREEN_MARGIN)
        self.setFixedWidth(width)
        self._message_label = QLabel(self)
        self._message_label.setStyleSheet("font-size: 16px;")
        self._message_label.setWordWrap(True)
        self._message_label.setTextFormat(Qt.TextFormat.PlainText)
        self._message_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.setLabel(self._message_label)
        self.setLabelText(message)
        self._bar = self.findChild(QProgressBar)
        if self._bar is not None:
            # Start indeterminate — bar text hidden until set_progress flips
            # to determinate and a real percentage exists to display.
            self._bar.setTextVisible(False)
        self.show()

    def setLabelText(self, message: str | None) -> None:
        message = message or ""
        display = message if len(message) <= _PROGRESS_MESSAGE_LIMIT else message[: _PROGRESS_MESSAGE_LIMIT - 3] + "..."
        self._message_label.setToolTip(message if display != message else "")
        super().setLabelText(display)

    def refresh_theme(self) -> None:
        if self._bar is not None and self.maximum() > 0:
            self._apply_determinate_style()

    def _apply_determinate_style(self) -> None:
        if self._bar is None:
            return
        from src.gui.theme import get_progress_chunk_color, get_progress_groove_color

        chunk = QColor(get_progress_chunk_color())
        light = chunk.lighter(135).name()
        dark = chunk.darker(125).name()
        mid = chunk.name()
        self._bar.setStyleSheet(
            "QProgressBar {"
            f" background-color: {get_progress_groove_color()};"
            " border: 1px solid rgba(0,0,0,0.25);"
            " border-radius: 3px;"
            " text-align: center;"
            "}"
            "QProgressBar::chunk {"
            " background: qlineargradient("
            "  x1:0, y1:0, x2:0, y2:1,"
            f"  stop:0 {light},"
            f"  stop:0.5 {mid},"
            f"  stop:1 {dark}"
            " );"
            " border-radius: 2px;"
            "}"
        )

    def set_progress(self, completed: int, total: int, message: str = "") -> None:
        """Drive the bar from a ProgressSink. total=0 ⇒ indeterminate.

        Determinate mode applies a two-tone gradient QSS and shows ``%p%``
        inside the bar. Indeterminate mode clears the QSS so Fusion's
        animated busy indicator still works, and hides the bar text.
        Phase messages go to the label above the bar in both modes.
        """
        if total <= 0:
            if self.maximum() != 0 or self.minimum() != 0:
                self.setRange(0, 0)
            if self._bar is not None:
                self._bar.setTextVisible(False)
                self._bar.setStyleSheet("")
        else:
            if self.maximum() != total:
                self.setRange(0, total)
            self.setValue(min(completed, total))
            if self._bar is not None:
                # Reset format to the Qt default so %p% resolves even if
                # something upstream had set a custom format string.
                self._bar.setFormat("%p%")
                self._bar.setTextVisible(True)
                self._apply_determinate_style()
        if message:
            self.setLabelText(message)


class ClickableLabel(QLabel):
    """QLabel variant that exposes a clicked signal."""

    clicked = pyqtSignal()

    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        self.clicked.emit()
        super().mousePressEvent(event)


class ClickableWidget(QWidget):
    """QWidget variant that exposes a clicked signal."""

    clicked = pyqtSignal()

    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        self.clicked.emit()
        super().mousePressEvent(event)


class FileLoaderWorker(QThread):
    """Worker thread for loading INI files without blocking UI.

    Loads configured sources from settings and emits the merged entries plus
    pre-computed sort keys so the main thread doesn't need to re-parse base.ini.
    """

    # (entries, default_values dict, pre-computed group sort keys)
    finished = pyqtSignal(list, dict, list)
    error = pyqtSignal(str)
    progress = pyqtSignal(str)
    progress_pct = pyqtSignal(int, int, str)  # (completed, total, message)

    # 3 phase boundaries: sources read → entries built → sort keys computed.
    _PHASE_TOTAL = 3

    def run(self) -> None:
        from src.gui.string_table_model import _group_sort_key
        from src.utils.string_loader import load_source_files, load_sources_from_settings

        try:
            logger.info("FileLoaderWorker starting...")
            self.progress_pct.emit(0, self._PHASE_TOTAL, "Reading source files...")
            self.progress.emit("Reading source files...")

            sources_dict, hierarchy, enhancements_key_categories = load_sources_from_settings()
            logger.info(f"Loaded from settings: sources={list(sources_dict.keys())}, hierarchy={hierarchy}")

            if not (sources_dict and hierarchy):
                raise ValueError("No sources configured")

            self.progress_pct.emit(1, self._PHASE_TOTAL, "Creating StringEntry objects...")
            self.progress.emit("Creating StringEntry objects...")
            entries = load_source_files(
                sources_dict, hierarchy, enhancements_key_categories=enhancements_key_categories
            )
            logger.info(f"load_source_files returned {len(entries)} entries")

            default_values = dict(sources_dict.get("global", {}))

            self.progress_pct.emit(2, self._PHASE_TOTAL, "Computing sort keys...")
            self.progress.emit("Computing sort keys...")
            sort_keys = [_group_sort_key(e.key) for e in entries]

            self.progress_pct.emit(3, self._PHASE_TOTAL, "Ready")
            logger.info("FileLoaderWorker finished successfully")
            self.finished.emit(entries, default_values, sort_keys)
        except Exception as e:
            logger.exception(f"Error loading files: {e}")
            self.error.emit(str(e))


class ApplyWorker(QThread):
    """Apply the current source merge to the game without blocking the UI."""

    progress = pyqtSignal(str)
    missing_sources = pyqtSignal(list)
    completed = pyqtSignal(bool, object)
    error = pyqtSignal(str)

    def __init__(
        self,
        entries: list,
        target_path: Path,
        backups_dir: Path,
        cache_dir: Path,
        user_ini_path: Path,
        show_frontend_version: bool,
        max_backups: int,
        active_channel: str,
        user_data_root: Path,
    ) -> None:
        super().__init__()
        self._entries = [replace(entry) for entry in entries]
        self._target_path = target_path
        self._backups_dir = backups_dir
        self._cache_dir = cache_dir
        self._user_ini_path = user_ini_path
        self._show_frontend_version = show_frontend_version
        self._max_backups = max_backups
        self._active_channel = active_channel
        self._user_data_root = user_data_root
        self._source_decision = threading.Event()
        self._apply_with_missing_sources = False

    def confirm_missing_sources(self, apply_anyway: bool) -> None:
        self._apply_with_missing_sources = apply_anyway
        self._source_decision.set()

    def cancel(self) -> None:
        self.confirm_missing_sources(False)

    def run(self) -> None:
        from src.merger.ini_merger import merge_ini_files, merge_sources_by_hierarchy
        from src.utils.applied_file_validator import validate_applied_file
        from src.utils.apply_engine import create_apply_backup, find_apply_base_file
        from src.utils.file_utils import atomic_write_bytes
        from src.utils.preview_renderer import _stamp_frontend_version
        from src.utils.string_loader import load_sources_from_settings
        from src.utils.user_ini_manager import save_user_ini

        backup_path: Path | None = None
        target_written = False
        try:
            self.progress.emit("Loading current sources…")
            sources_dict, hierarchy, _ = load_sources_from_settings()
            if not sources_dict or not hierarchy:
                raise ValueError("No sources configured. Please configure sources in the Config tab.")
            if (
                AppSettings.get_active_channel() != self._active_channel
                or AppSettings.get_user_data_dir().resolve() != self._user_data_root
            ):
                raise RuntimeError(
                    "The active channel or data folder changed during Apply. No file was written; try again."
                )

            missing_sources = [
                name
                for name in hierarchy
                if name in AppSettings.AVAILABLE_SOURCES
                and name != AppSettings.SOURCE_USER
                and name not in sources_dict
                and AppSettings.is_source_enabled(name)
            ]
            if missing_sources:
                self.progress.emit("Waiting for missing-source confirmation…")
                self.missing_sources.emit(missing_sources)
                self._source_decision.wait()
                if not self._apply_with_missing_sources:
                    self.completed.emit(False, {"cancelled": True})
                    return

            self.progress.emit("Merging sources…")
            user_overrides = {entry.key: entry.custom_value for entry in self._entries if entry.custom_value}
            merged_dict = merge_sources_by_hierarchy(sources_dict, hierarchy, user_overrides)
            merged_dict = _stamp_frontend_version(
                merged_dict,
                enabled=self._show_frontend_version,
            )

            source_paths = {name: AppSettings.get_source_path(name) for name in hierarchy}
            base_file = find_apply_base_file(hierarchy, source_paths, self._cache_dir)
            if base_file is None:
                raise FileNotFoundError("No base file found. Configure sources and extract base localization first.")

            self.progress.emit("Creating backup and writing global.ini…")
            self._target_path.parent.mkdir(parents=True, exist_ok=True)
            backup_path = create_apply_backup(self._target_path, self._backups_dir, self._max_backups)
            merge_ini_files(base_file, merged_dict, self._target_path)
            target_written = True

            stock_keys = (
                set(sources_dict[AppSettings.SOURCE_GLOBAL]) if AppSettings.SOURCE_GLOBAL in sources_dict else None
            )
            validation_error = validate_applied_file(self._target_path, self._cache_dir, stock_keys)
            if validation_error:
                raise ValueError(f"The written file failed validation:\n{validation_error}")

            user_count = save_user_ini(self._entries, self._user_ini_path)
            enhancement_categories = Counter(
                entry.category for entry in self._entries if entry.source_file == "enhancements"
            )
            self.progress.emit("Apply complete")
            self.completed.emit(
                True,
                {
                    "target_path": self._target_path,
                    "user_count": user_count,
                    "enhancement_categories": dict(enhancement_categories),
                    "backup_path": backup_path,
                },
            )
        except Exception as exc:
            if target_written:
                try:
                    if backup_path is not None and backup_path.exists():
                        atomic_write_bytes(self._target_path, backup_path.read_bytes())
                    else:
                        self._target_path.unlink(missing_ok=True)
                except OSError as rollback_error:
                    logger.exception("Apply rollback failed: %s", rollback_error)
                    exc = RuntimeError(f"{exc}\n\nAutomatic rollback failed: {rollback_error}")
            logger.exception("Apply to Game failed: %s", exc)
            self.error.emit(str(exc))
            self.completed.emit(False, {"cancelled": False})


class LocPackExportWorker(QThread):
    """Create an applied or shared loc-pack without blocking the UI."""

    progress = pyqtSignal(str)
    completed = pyqtSignal(str, int, int)  # path, source bytes, zip bytes
    error = pyqtSignal(str)

    def __init__(self, output_zip_path: Path, include_personal_edits: bool) -> None:
        super().__init__()
        self._output_zip_path = Path(output_zip_path)
        self._include_personal_edits = include_personal_edits
        self._active_channel = AppSettings.get_active_channel()
        self._user_data_root = AppSettings.get_user_data_dir().resolve()

    def _ensure_context_unchanged(self) -> None:
        if (
            AppSettings.get_active_channel() != self._active_channel
            or AppSettings.get_user_data_dir().resolve() != self._user_data_root
        ):
            raise RuntimeError("The active channel or data folder changed during export. Please try again.")

    def _ensure_output_is_not_source(self) -> None:
        from src.utils.locpack_exporter import _ensure_output_is_not_input

        channel_dir = self._user_data_root / self._active_channel
        cache_dir = channel_dir / "cache"
        protected_paths = [
            AppSettings.get_global_ini_path(),
            channel_dir / "user.ini",
            cache_dir / "base.ini",
        ]
        for filename in AppSettings.ENHANCEMENTS_FILES.values():
            protected_paths.extend((cache_dir / filename, cache_dir / f"{filename}.disabled"))
        for source_name in AppSettings.AVAILABLE_SOURCES:
            source_path = AppSettings.get_source_path(source_name)
            if source_path and not source_path.startswith(("http://", "https://")):
                protected_paths.append(Path(source_path))
        _ensure_output_is_not_input(self._output_zip_path, protected_paths)

    def run(self) -> None:
        from src.utils.apply_engine import find_apply_base_file
        from src.utils.locpack_exporter import write_locpack_zip, write_shared_locpack_zip

        try:
            self._ensure_context_unchanged()
            self._ensure_output_is_not_source()
            if self._include_personal_edits:
                self.progress.emit("Packaging applied global.ini…")
                source_path = AppSettings.get_global_ini_path()
                source_size = write_locpack_zip(source_path, self._output_zip_path, channel=self._active_channel)
            else:
                from src.utils.string_loader import load_sources_from_settings

                self.progress.emit("Loading shared export sources…")
                sources, hierarchy, _ = load_sources_from_settings()
                self._ensure_context_unchanged()
                if not sources or AppSettings.SOURCE_GLOBAL not in sources:
                    raise ValueError("No base localization source is available for shared export.")

                cache_dir = AppSettings.get_cache_dir()
                enabled_categories = AppSettings.get_enabled_enhancement_categories()
                missing = [
                    filename
                    for category, filename in AppSettings.ENHANCEMENTS_FILES.items()
                    if category in enabled_categories and not (cache_dir / filename).is_file()
                ]
                if missing:
                    filenames = ", ".join(missing)
                    raise FileNotFoundError(
                        "Cannot create a complete shared loc-pack because enabled enhancement files are missing: "
                        f"{filenames}. Generate Enhancements first."
                    )

                base_hierarchy = [AppSettings.SOURCE_GLOBAL]
                source_paths = {AppSettings.SOURCE_GLOBAL: AppSettings.get_source_path(AppSettings.SOURCE_GLOBAL)}
                base_file = find_apply_base_file(base_hierarchy, source_paths, cache_dir)
                if base_file is None:
                    raise FileNotFoundError("Base localization file not found. Extract localization before exporting.")

                self.progress.emit("Merging base localization and enabled enhancements…")
                source_size = write_shared_locpack_zip(
                    base_file, sources, hierarchy, self._output_zip_path, channel=self._active_channel
                )

            zip_size = self._output_zip_path.stat().st_size
            self.completed.emit(str(self._output_zip_path), source_size, zip_size)
        except Exception as exc:
            logger.exception("Loc-pack export failed: %s", exc)
            self.error.emit(str(exc))


class StartupSyncWorker(QThread):
    """Worker thread that syncs all enabled remote sources on startup.

    Uses conditional GET (If-Modified-Since) so only changed files are downloaded.
    Emits source_starting before each download, source_synced after, source_error on
    failure. Always emits finished so loading proceeds even when sources fail.
    """

    source_starting = pyqtSignal(str)  # source_name (about to sync)
    source_synced = pyqtSignal(str, bool)  # (source_name, was_updated)
    source_error = pyqtSignal(str, str)  # (source_name, error_message)
    finished = pyqtSignal()

    def run(self) -> None:
        from src.utils.updater import download_file_if_changed

        cache_dir = AppSettings.get_cache_dir()
        cache_mapping = {
            AppSettings.SOURCE_GLOBAL: "base.ini",
        }

        for source_name in [
            AppSettings.SOURCE_GLOBAL,
        ]:
            if not AppSettings.is_source_enabled(source_name):
                continue
            if not AppSettings.get_source_auto_update(source_name):
                continue

            source_url = AppSettings.get_source_path(source_name)
            if not source_url or not source_url.startswith("https://"):
                continue

            self.source_starting.emit(source_name)
            cache_file = cache_dir / cache_mapping.get(source_name, f"{source_name}.ini")
            try:
                updated = download_file_if_changed(source_url, cache_file)
                self.source_synced.emit(source_name, updated)
            except Exception as e:
                logger.warning(f"Startup sync failed for {source_name}: {e}")
                self.source_error.emit(source_name, str(e))

        self.finished.emit()


class EnhancementsGeneratorWorker(QThread):
    """Worker thread for generating enhancements INI files via generate_enhancements_ini.py."""

    progress = pyqtSignal(str)
    progress_pct = pyqtSignal(int, int, str)  # (completed, total, message)
    finished = pyqtSignal(bool)
    error = pyqtSignal(str)

    def __init__(self, categories: set[str] | None = None, force_full: bool = False) -> None:
        super().__init__()
        self.categories = categories
        self.force_full = force_full

    def run(self) -> None:
        if self.categories == set():
            self.finished.emit(True)
            return

        from src.utils.dataforge_diff import update_manifest
        from src.utils.dataforge_patcher import apply_patches
        from src.utils.pak_extractor import patch_set_fingerprint, rebuild_patched_dataforge_cache

        try:
            if getattr(sys, "frozen", False):
                script_path = Path(getattr(sys, "_MEIPASS", "")) / "scripts" / "generate_enhancements_ini.py"
            else:
                script_path = Path(__file__).parent.parent.parent / "scripts" / "generate_enhancements_ini.py"

            if not script_path.exists():
                raise FileNotFoundError(f"Enhancements generator script not found: {script_path}")

            base_ini = AppSettings.get_cache_dir() / "base.ini"
            if not base_ini.is_file():
                raise FileNotFoundError(
                    f"base.ini not found at {base_ini}. "
                    "Use Extract from Data.p4k in the Config tab, then generate again."
                )
            cache_dir = AppSettings.get_cache_dir()
            forge_dir = AppSettings.get_dataforge_cache_dir()
            patch_fingerprint = patch_set_fingerprint(_resolve_patches_dir())

            def _apply_patches(cache_dir: Path) -> None:
                self.progress_pct.emit(0, 0, "Applying DataForge patches…")
                self.progress.emit("Applying DataForge patches…")
                report = apply_patches(_resolve_patches_dir(), cache_dir, progress_callback=self.progress.emit)
                logger.info(f"DataForge patches: {report.summary_line()}")
                if report.errors:
                    for err in report.errors:
                        logger.warning(f"  patch error: {err}")

            patched_rebuilt = rebuild_patched_dataforge_cache(
                forge_dir,
                patch_fingerprint,
                _apply_patches,
                self.progress.emit,
                lambda completed, total, message: self.progress_pct.emit(completed, total, message),
            )
            if not patched_rebuilt:
                _apply_patches(forge_dir)
            # ── Diff-cache check ──────────────────────────────────────────────
            # Compare the current DataForge XMLs against the last-run manifest.
            # None  → no manifest yet, run everything.
            # set() → nothing changed, skip entirely.
            # {...} → only re-run the categories whose source XMLs changed.
            libs_dir = forge_dir / "raw" / "libs"
            selected = set(AppSettings.ENHANCEMENTS_FILES) if self.categories is None else self.categories
            base_ini_changed = _base_ini_needs_regeneration(base_ini, cache_dir, selected)
            diff = None if self.force_full or patched_rebuilt or base_ini_changed else dirty_categories(libs_dir)
            # If any enabled enhancement files are missing, force a full
            # regeneration — even if the manifest reports some or all categories
            # as clean.  This handles first-run after a fresh install, and the
            # case where a partial prior run generated only some categories
            # (leaving the others absent).
            if diff is not None:
                missing = [
                    name
                    for key, name in AppSettings.ENHANCEMENTS_FILES.items()
                    if key in selected and not (cache_dir / name).exists()
                ]
                if missing:
                    sample = ", ".join(missing[:3])
                    ellipsis = "…" if len(missing) > 3 else ""
                    logger.info(
                        f"Diff-cache: {len(missing)} enhancement file(s) missing "
                        f"({sample}{ellipsis}), forcing full regeneration."
                    )
                    diff = None  # None = regenerate all enabled categories
            if diff is not None:
                if diff:
                    # Translate CATEGORY_SUBTREES keys → generator file keys, then
                    # intersect with what the user currently has enabled so that a
                    # dirty diff cannot trigger a category the user turned off.
                    translated: set[str] = set()
                    for diff_key in diff:
                        translated.update(AppSettings.DIFF_CATEGORY_TO_GENERATOR_KEYS.get(diff_key, [diff_key]))
                    self.categories = translated & selected
                else:
                    self.categories = set()  # nothing changed — skip all
            # ─────────────────────────────────────────────────────────────────

            if self.categories == set():
                self.finished.emit(True)
                return

            self.progress.emit("Loading enhancements generator...")

            module_name = "generate_enhancements_ini_worker"
            if module_name in sys.modules:
                del sys.modules[module_name]

            spec = importlib.util.spec_from_file_location(module_name, script_path)
            if spec is None or spec.loader is None:
                raise FileNotFoundError(f"Cannot load module spec for {script_path}")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = mod
            spec.loader.exec_module(mod)

            self.progress.emit("Generating enhancements from cached DataForge records…")
            logger.info("Enhancements generation worker: calling mod.main()")

            cat_desc = ", ".join(sorted(self.categories)) if self.categories else "all"
            logger.info(f"Enhancements generation: base_ini={base_ini}, forge_dir={forge_dir}, categories={cat_desc}")

            # Bridge the script's ProgressSink callback into a Qt-safe signal.
            # PyQt signal emits are thread-safe across QThread boundaries, so
            # this is safe to call from lookup-pool workers.
            def _on_progress(completed: int, total: int, message: str) -> None:
                self.progress_pct.emit(completed, total, message)

            mod.main(
                base_ini,
                forge_dir,
                categories=self.categories,
                progress_callback=_on_progress,
                patches_dir=_resolve_patches_dir(),
            )
            generated = set(AppSettings.ENHANCEMENTS_FILES) if self.categories is None else self.categories
            if generated:
                _record_generated_base_ini(base_ini, cache_dir, generated, reset_categories=diff is None)
            if (diff is None and AppSettings.get_enabled_enhancement_categories().issubset(generated)) or (
                diff and not (translated - generated)
            ):
                self.progress.emit("Snapshotting patched DataForge cache…")
                update_manifest(
                    libs_dir,
                    progress_callback=lambda completed, total, message: self.progress_pct.emit(
                        completed, total, message
                    ),
                )
            logger.info("Enhancements generation worker: mod.main() completed successfully")

            self.finished.emit(True)
        except Exception as e:
            logger.exception(f"Enhancements generation failed: {e}")
            self.error.emit(str(e))
            self.finished.emit(False)


class P4kExtractWorker(QThread):
    """Worker thread for extracting global.ini from Data.p4k via unp4k.exe."""

    progress = pyqtSignal(str)  # status message
    progress_pct = pyqtSignal(int, int, str)  # (completed, total, message)
    finished = pyqtSignal(bool)  # True = success
    error = pyqtSignal(str)  # error message (emitted before finished(False))

    def __init__(self, p4k_path: Path, output_path: Path, unp4k_exe: Path) -> None:
        super().__init__()
        self._p4k = p4k_path
        self._out = output_path
        self._exe = unp4k_exe

    def run(self) -> None:
        from src.utils.pak_extractor import extract_global_ini

        try:
            extract_global_ini(
                self._p4k,
                self._out,
                self._exe,
                progress_callback=self.progress.emit,
                progress_pct_callback=lambda c, t, m: self.progress_pct.emit(c, t, m),
            )
            self.finished.emit(True)
        except Exception as e:
            logger.exception(f"P4K extraction failed: {e}")
            self.error.emit(str(e))
            self.finished.emit(False)


class DataForgeExtractWorker(QThread):
    """Worker thread for extracting DataForge entity XMLs from Data.p4k."""

    progress = pyqtSignal(str)
    progress_pct = pyqtSignal(int, int, str)  # (completed, total, message)
    finished = pyqtSignal(bool)
    error = pyqtSignal(str)

    def __init__(self, p4k_path: Path, unp4k_exe: Path, unforge_exe: Path, cache_dir: Path) -> None:
        super().__init__()
        self._p4k = p4k_path
        self._unp4k_exe = unp4k_exe
        self._unforge_exe = unforge_exe
        self._cache_dir = cache_dir
        self._thread_id: int | None = None

    def cancel(self) -> None:
        """Kill the active subprocess (if any) so the worker thread can exit cleanly."""
        from src.utils.pak_extractor import kill_active_subprocess

        tid = self._thread_id
        if tid is not None:
            kill_active_subprocess(tid)

    def run(self) -> None:
        import threading as _threading

        from src.utils.dataforge_patcher import apply_patches
        from src.utils.pak_extractor import extract_dataforge, patch_set_fingerprint

        self._thread_id = _threading.get_ident()
        try:

            def _finalize_staged_cache(staging_dir: Path) -> None:
                self.progress_pct.emit(0, 0, "Applying DataForge patches…")
                self.progress.emit("Applying DataForge patches…")
                report = apply_patches(_resolve_patches_dir(), staging_dir, progress_callback=self.progress.emit)
                logger.info(f"DataForge patches: {report.summary_line()}")
                if report.errors:
                    for err in report.errors:
                        logger.warning(f"  patch error: {err}")

            extract_dataforge(
                self._p4k,
                self._unp4k_exe,
                self._unforge_exe,
                self._cache_dir,
                progress_callback=self.progress.emit,
                progress_pct_callback=lambda c, t, m: self.progress_pct.emit(c, t, m),
                finalize_callback=_finalize_staged_cache,
                patch_fingerprint=patch_set_fingerprint(_resolve_patches_dir()),
            )
            self.finished.emit(True)
        except Exception as e:
            logger.exception(f"DataForge extraction failed: {e}")
            self.error.emit(str(e))
            self.finished.emit(False)
        finally:
            self._thread_id = None


class AppUpdateCheckerWorker(QThread):
    """Check for a newer app release against the GitHub Releases API.

    Emits ``finished(update_available, new_version, release_url)`` on
    success.  Emits ``error(message)`` if the network request fails or
    the response cannot be parsed — callers that initiated the check
    manually should surface this; auto-checks can silently swallow it.

    Version comparison is done numerically on dot-separated integer
    tuples so "1.10.0" > "1.9.0" works correctly.
    """

    finished = pyqtSignal(bool, str, str)  # (update_available, new_version, release_url)
    error = pyqtSignal(str)

    _API_URL = "https://api.github.com/repos/jonigirl/open-strings/releases/latest"
    _RELEASES_URL = "https://github.com/jonigirl/open-strings/releases"

    def run(self) -> None:
        import json
        import urllib.error
        import urllib.request

        from src.utils.version import get_version

        try:
            req = urllib.request.Request(
                self._API_URL,
                headers={"User-Agent": "open-strings-update-check", "Accept": "application/vnd.github+json"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310  # HTTPS enforced by URL constant
                data = json.loads(resp.read())

            tag = data.get("tag_name", "").lstrip("v").strip()
            release_url = data.get("html_url", self._RELEASES_URL)

            if not tag:
                self.error.emit("GitHub API returned an empty tag_name")
                return

            current = get_version()
            update_available = self._is_newer(tag, current)
            AppSettings.set_last_update_check_epoch(int(__import__("time").time()))
            self.finished.emit(update_available, tag, release_url)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                # No releases published yet — not an error worth surfacing.
                logger.debug("Update check: no releases found (404)")
                self.finished.emit(False, "", self._RELEASES_URL)
            else:
                logger.warning(f"Update check failed: {e}")
                self.error.emit(str(e))
        except Exception as e:
            logger.warning(f"Update check failed: {e}")
            self.error.emit(str(e))

    @staticmethod
    def _is_newer(remote: str, current: str) -> bool:
        """Return True if *remote* version is strictly newer than *current*.

        Comparison is done on integer tuples so "1.10.0" > "1.9.0".
        Falls back to False on any parse error.
        """
        try:

            def _parts(v: str) -> tuple[int, ...]:
                return tuple(int(x) for x in v.split("."))

            return _parts(remote) > _parts(current)
        except (ValueError, AttributeError):
            return False


class SelectAllDelegate(QStyledItemDelegate):
    """Custom delegate that selects all text on edit."""

    def createEditor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> QWidget | None:
        editor = super().createEditor(parent, option, index)
        if editor is not None and hasattr(editor, "selectAll"):
            editor.selectAll()  # type: ignore  # hasattr guard is correct; type checkers can't narrow through hasattr
        return editor
