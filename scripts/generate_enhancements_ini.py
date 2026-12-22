"""
generate_enhancements_ini.py
────────────────────────────
Generates enhancement-augmented INI files for use as additional sources in
Open Strings.

All enhancements are sourced directly from the game's DataForge entity XML files
(extracted from Data.p4k via unp4k + unforge).  No external JSON sources.

Output files (written to OUTPUT_DIR / cache):
  ships_desc_enhancements.ini        – vehicle_Desc* entries with flight/specs data
  components_desc_enhancements.ini   – item_Desc* COOL/SHLD/POWR/QDRV with numerical data
  ship_weapons_desc_enhancements.ini – item_Desc* ship weapon data
  fps_weapons_desc_enhancements.ini  – item_Desc* FPS weapon data

Usage:
  python scripts/generate_enhancements_ini.py [base_ini_path [dataforge_cache_dir]]
"""

import hashlib
import json
import logging
import math
import os
import pickle
import re
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from src.utils import enhancement_formatters as _enh_formatters
from src.utils.dataforge_diff import _build_snapshot
from src.utils.dataforge_xml import attr as _attr
from src.utils.dataforge_xml import find as _find
from src.utils.dataforge_xml import is_entity_record as _is_entity_record
from src.utils.dataforge_xml import is_record_type as _is_record_type
from src.utils.dataforge_xml import poly_type as _poly_type
from src.utils.dataforge_xml import record_class_name as _record_class_name
from src.utils.dataforge_xml import record_stem as _record_stem
from src.utils.enhancement_formatters import CountRange, SpawnCounts
from src.utils.file_utils import atomic_write_text
from src.utils.formatting import NULL_UUID
from src.utils.formatting import fmt as _fmt
from src.utils.pak_extractor import DATAFORGE_IDENTITY_FILE

logger = logging.getLogger(__name__)
MINUTES_PER_HOUR = 60

# ── Paths ─────────────────────────────────────────────────────────────────────

SCRIPT_DIR = Path(__file__).parent
PROJECT_ROOT = SCRIPT_DIR.parent


def _get_documents_dir() -> Path:
    if sys.platform == "win32":
        try:
            import winreg

            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
            )
            docs = Path(winreg.QueryValueEx(key, "Personal")[0])
            winreg.CloseKey(key)
            return docs
        except OSError:
            pass
    return Path.home() / "Documents"


def _get_default_cache_dir() -> Path:
    """Resolve the app's active cache directory for standalone CLI defaults.

    Imports AppSettings so the CLI respects any user_data_dir registry
    override. Falls back to the Documents default if the import fails
    (e.g. running the script outside the repo).
    """
    try:
        if str(PROJECT_ROOT) not in sys.path:
            sys.path.insert(0, str(PROJECT_ROOT))
        from src.utils.settings import AppSettings

        return AppSettings.get_cache_dir()
    except (ImportError, OSError) as e:
        logger.debug(f"Falling back to Documents cache default: {e}")
        return _get_documents_dir() / "Open Strings" / "LIVE" / "cache"


APP_CACHE_DIR = _get_default_cache_dir()
DEFAULT_BASE_INI = APP_CACHE_DIR / "base.ini"
DEFAULT_FORGE_DIR = APP_CACHE_DIR / "dataforge"

OUTPUT_DIR = APP_CACHE_DIR


# Canonical enhancement output mapping for this generator. This keeps
# job/write wiring centralized so adding a new enhancement key requires
# one mapping update instead of multiple hand-edited blocks.
ENHANCEMENT_OUTPUT_FILES: dict[str, str] = {
    "ship_descs": "ships_desc_enhancements.ini",
    "component_descs": "components_desc_enhancements.ini",
    "ship_weapon_descs": "ship_weapons_desc_enhancements.ini",
    "fps_weapon_descs": "fps_weapons_desc_enhancements.ini",
    "fps_attachment_descs": "fps_attachments_enhancements.ini",
    "fps_armor_descs": "fps_armor_enhancements.ini",
    "ship_fuel_descs": "ship_fuel_enhancements.ini",
    "countermeasure_descs": "countermeasure_enhancements.ini",
    "lifesupport_descs": "lifesupport_enhancements.ini",
    "mission_rewards": "mission_rewards_enhancements.ini",
    "commodity_crafting": "commodity_crafting_enhancements.ini",
    "journal": "journal_enhancements.ini",
    "missile_enhancements": "missile_enhancements.ini",
}


# ── INI helpers ───────────────────────────────────────────────────────────────


def parse_ini(path: Path) -> dict[str, str]:
    result = {}
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.rstrip("\r\n")
            if not line.strip() or line.strip().startswith(";"):
                continue
            if "=" not in line:
                continue
            k, _, v = line.partition("=")
            lookup_key = k.strip().split(",")[0].strip()
            if lookup_key:
                result[lookup_key] = v.strip()
    return result


def write_ini(path: Path, entries: dict[str, str]) -> None:
    lines = [f"{k}={v}" for k, v in sorted(entries.items())]
    atomic_write_text(path, "\n".join(lines))
    logger.info(f"Written {len(entries):,} entries -> {path}")


def write_output_batch(output_dir: Path, files: dict[str, str]) -> None:
    """Publish a set of generated files together, restoring prior files on replacement failure."""
    output_dir.mkdir(parents=True, exist_ok=True)
    staging_dir = Path(tempfile.mkdtemp(prefix=".enhancements-", dir=output_dir))
    backup_dir = staging_dir / "backup"
    committed: list[Path] = []
    try:
        for file_name, content in files.items():
            atomic_write_text(staging_dir / file_name, content)

        backup_dir.mkdir()
        for file_name in files:
            target = output_dir / file_name
            if target.exists():
                shutil.copy2(target, backup_dir / file_name)

        try:
            for file_name in files:
                target = output_dir / file_name
                os.replace(staging_dir / file_name, target)
                committed.append(target)
        except OSError:
            for target in reversed(committed):
                backup = backup_dir / target.name
                if backup.exists():
                    os.replace(backup, target)
                else:
                    target.unlink(missing_ok=True)
            raise
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


# ── Derived-lookup disk cache ─────────────────────────────────────────────────
# History:
#   blueprint_pools v2 (1.3.1) — walks all crafting/blueprintrewards/
#     subdirs (was: only blueprintmissionpools/). Adds ~40 new pool
#     records that 4.8 PTU references via 48blueprints/ + a new
#     xenothreat2rewards/ dir.
#   blueprint_pools v3 (1.3.1) — fallback name from blueprint XML
#     filename when the entityClass UUID isn't __ref'd anywhere in
#     the cache (PTU WIP state — blueprints shipped ahead of their
#     entity records, e.g. fuel-nozzle blueprints in 4.8). Without
#     this the pool's names list ended up empty and the entire pool
#     was dropped, swallowing the [BP?] tag for those missions.
#   blueprint_pools v4 (1.3.1) — entity_names_by_filename (stem →
#     display name) tier added to build_blueprint_pool_lookup so
#     blueprint records whose entityClass __ref is absent can still
#     resolve via the blueprint XML's own stem key, giving a name
#     match even when the fallback name differs from the entity's
#     display name.
#   scitem_lookups v2 (1.3.1) — emits entity_names_by_filename
#     (xml_file.stem.lower() → display name) as a third return value;
#     enables build_blueprint_pool_lookup's filename-stem tier.
#   scitem_lookups v3 (1.4.0) — added a fourth tuple slot
#     (entity_name_tags: ref → "[CLASS-Sx-grade]") so blueprint pool
#     items get the same annotation components do in their stock title.
#     v2 pickles unpack as 3-tuples and crash the new 4-tuple consumer.
#   blueprint_pools v5 (1.4.0) — blueprint pool items now carry inline
#     [CLASS-Sx-grade] tags on UUID-resolved names (e.g. "Norfield"
#     becomes "Norfield [MIL-S1-A]"). v4 pickles hold the un-annotated
#     names and would silently undo the annotation on cache hit.
#   blueprint_pools v6 (1.4.0) — strip the leading CIG-baked size prefix
#     (S0 , S00 , S1 …) from blueprint-list display names
#     so mining-head entries like "S0 Helix" render as "Helix".
#     v5 pickles hold the un-stripped names.
#   scitem_lookups v4 / blueprint_pools v7 (1.4.0) — _component_name_tag
#     gained a fallback path that tags items lacking the full
#     Size:/Grade:/Class: trio, using Item Type: as a Class: substitute
#     (e.g. mining heads carry "Item Type: Mining Laser" → "MIN").
#     Both caches stored values produced by the strict-only tagger and
#     would silently keep mining heads / lasers untagged on cache hit.
#   blueprint_pools v8 (1.4.0) — return tuple shape changed from
#     dict[uuid, items] to (dict[uuid, items], dict[uuid, name])
#     so downstream rendering can derive rank-tier labels (Rank 0–1,
#     Rank 2–3, Rank 4) from the pool filename. v7 pickles unpack as
#     a bare dict and would crash the new 2-tuple consumer.
#   scitem_lookups v7 / blueprint_pools v10 / component_tag_fallbacks v3 (1.5.3)
#     — Size: must start a line, so FPS "Battery Size: 30" no longer tags.
_LOOKUP_VERSIONS: dict[str, str] = {
    "blueprint_pools": "v10",
    "scitem_lookups": "v7",
    "component_tag_fallbacks": "v3",
}


def _dataforge_cache_key(forge_dir: Path, loc: dict[str, str] | None = None) -> str:
    """Fingerprint current XML content, extraction/patch identity, and localization."""
    snapshot = _build_snapshot(forge_dir / "raw" / "libs")
    digest = hashlib.sha256()
    digest.update(
        json.dumps({path: entry["sha256"] for path, entry in snapshot.items()}, sort_keys=True).encode("utf-8")
    )
    for filename in (".p4k_mtime", DATAFORGE_IDENTITY_FILE):
        path = forge_dir / filename
        digest.update(filename.encode("utf-8"))
        if path.exists():
            digest.update(path.read_bytes())
    digest.update(json.dumps(loc, sort_keys=True).encode("utf-8"))
    return digest.hexdigest()


def _cached_lookup(forge_dir: Path, name: str, builder, *, dependency_key: str | None = None):
    """Memoize *builder*'s output to cache/dataforge/.lookups/{name}.pkl.

    The builder version and current input content both invalidate stored results.
    Pickle errors fall back to rebuilding.
    """
    cache_dir = forge_dir / ".lookups"
    cache_file = cache_dir / f"{name}.pkl"
    builder_version = _LOOKUP_VERSIONS.get(name, "v1")
    key = f"{builder_version}:{dependency_key or _dataforge_cache_key(forge_dir)}"

    if cache_file.exists():
        try:
            with cache_file.open("rb") as f:
                stored_key, value = pickle.load(f)
            if stored_key == key:
                logger.info(f"Lookup cache hit: {name} ({builder_version})")
                return value
            else:
                logger.info(f"Lookup cache invalidated: {name} (stored={stored_key!r}, expected={key!r})")
        except (pickle.PickleError, OSError, EOFError, ValueError):
            pass

    value = builder()
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        with cache_file.open("wb") as f:
            pickle.dump((key, value), f, protocol=pickle.HIGHEST_PROTOCOL)
    except (pickle.PickleError, OSError) as e:
        logger.debug(f"Could not write lookup cache {name}: {e}")
    return value


LOOKUP_MAX_WORKERS = 3


def _run_jobs_with_retry(
    jobs: dict[str, Callable],
    max_workers: int,
    thread_name_prefix: str,
) -> dict[str, Any]:
    """Run *jobs* concurrently, retrying any job serially once if it fails.

    SystemError and MemoryError are retried after the pool drains. Their cause
    is not assumed; native process crashes cannot be recovered by this retry.
    """
    results: dict[str, Any] = {}
    failed_names: list[str] = []
    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=thread_name_prefix) as pool:
        futures = {name: pool.submit(fn) for name, fn in jobs.items()}
        for name, fut in futures.items():
            try:
                results[name] = fut.result()
            except (SystemError, MemoryError) as exc:
                logger.warning(
                    f"Job {name!r} failed under concurrency ({type(exc).__name__}: {exc}); "
                    "will retry serially after the pool drains…"
                )
                failed_names.append(name)

    for name in failed_names:
        results[name] = jobs[name]()
    return results


ENHANCEMENT_SEPARATOR = "\\n\\n--- STATS ---\\n"
MISSION_SEPARATOR = "\\n\\n<EM3>MISSION DETAILS</EM3>\\n"


def append_enhancements(existing_value: str, enhancements_block: str, separator: str = ENHANCEMENT_SEPARATOR) -> str:
    if not enhancements_block:
        return existing_value
    # Strip any existing stats/mission details block. BP/ITEMS/BLUEPRINT DATA
    # markers are intentionally NOT listed here — they're sibling sections to
    # MISSION DETAILS and belong with the base content, not treated as stale
    # augmentation. Stripping them would remove content the caller just
    # prepended in the same run (see mission desc construction in main()).
    for marker in (
        "\\n\\n--- STATS ---",
        "\\n\\n<EM3>STATS</EM3>",
        "\\n\\n<EM3>MISSION DETAILS</EM3>",
        "\\n\\n<EM3>== Stats ==</EM3>",
        "\\n\\n<EM3>== Mission Details ==</EM3>",
        "\\n\\n== Stats ==",
        "\\n\\n== Mission Details ==",
    ):
        if marker in existing_value:
            existing_value = existing_value[: existing_value.index(marker)]
            break
    return existing_value + separator + enhancements_block


# ── Stat formatters ───────────────────────────────────────────────────────────

# CIG system-sentinel loc keys. When a ContractStringParam or entity
# Localization reference points at one of these, the game resolves it at
# runtime to a literal placeholder string (``<= UNINITIALIZED =>`` etc.)
# that surfaces anywhere a reference fails to bind — objective panels,
# inner-thoughts, tooltips. Augmenting these keys turns every such
# placeholder surface into a POTENTIAL BLUEPRINTS / ITEM REWARDS block,
# which is the bug we guard against in scan_contract_generators and
# _loc_key. Keep this list synced with the ``LOC_*`` entries at the top
# of base.ini.
_SENTINEL_LOC_KEYS = frozenset(
    {
        "LOC_BADSTRING",
        "LOC_BADTOKEN",
        "LOC_DEBUG",
        "LOC_EMPTY",
        "LOC_INVALID",
        "LOC_NOINNERTHOUGHT",
        "LOC_PLACEHOLDER",
        "LOC_UNINITIALIZED",
    }
)


def _is_sentinel_loc_ref(ref: str) -> bool:
    """Return True if *ref* (e.g. ``@LOC_UNINITIALIZED``) is a CIG sentinel.

    Accepts the raw ``@Name`` form that ContractStringParam / Localization
    attributes carry. Stripping the leading ``@`` before lookup keeps the
    check identical to the contract-generator path's set check.
    """
    if not ref:
        return True
    return ref.lstrip("@") in _SENTINEL_LOC_KEYS


# Resolved-text counterparts of the sentinel loc-keys above. When a
# `@LOC_PLACEHOLDER` reference makes it past _is_sentinel_loc_ref (e.g. via
# an attribute that doesn't go through that gate) and gets resolved by
# `loc.get`, we still want to drop the resulting `<= PLACEHOLDER =>`
# string before it appears in a stats list.
_PLACEHOLDER_TEXTS = frozenset(
    {
        "<= PLACEHOLDER =>",
        "← PLACEHOLDER →",
        "<Place Holder>",
        "<= UNINITIALIZED =>",
        "<= BADSTRING =>",
        "<= BADTOKEN =>",
        "<= DEBUG =>",
        "<= EMPTY =>",
        "<= INVALID =>",
        "<= NOINNERTHOUGHT =>",
    }
)


def _is_placeholder_text(s: str) -> bool:
    return s.strip() in _PLACEHOLDER_TEXTS


_MISSION_REP_FALLBACK_LABEL = "Unknown Reputation Track (Upstream Placeholder)"
_MISSION_REP_PLACEHOLDER_HITS: dict[str, int] = {}


def _looks_like_placeholder_label(value: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "", value.lower())
    return normalized in {
        "placeholder",
        "uninitialized",
        "badstring",
        "badtoken",
        "debug",
        "empty",
        "invalid",
        "noinnerthought",
    }


def _record_mission_reputation_placeholder(raw_scope: str, mission_key: str | None) -> None:
    previous = _MISSION_REP_PLACEHOLDER_HITS.get(raw_scope, 0)
    _MISSION_REP_PLACEHOLDER_HITS[raw_scope] = previous + 1
    if previous == 0:
        logger.warning(
            f"Mission reputation placeholder detected: scope={raw_scope!r}, "
            f"mission={mission_key or '<unknown>'!r}; using fallback label {_MISSION_REP_FALLBACK_LABEL!r}"
        )


def _extract_mission_reputation_track(root: ET.Element) -> str | None:
    rep_lists = root.findall(".//missionResultReputationRewards/SReputationAmountListParams")
    if not rep_lists:
        return None
    rep_amounts = rep_lists[0].findall(".//SReputationAmountParams")
    if not rep_amounts:
        return None
    scope = (rep_amounts[0].get("reputationScope") or "").strip()
    if not scope:
        return None

    if _is_sentinel_loc_ref(scope) or _is_placeholder_text(scope) or _looks_like_placeholder_label(scope):
        _record_mission_reputation_placeholder(scope, _mission_loc_key(root))
        return _MISSION_REP_FALLBACK_LABEL

    return scope.lstrip("@")


def _loc_key(root: ET.Element) -> str | None:
    """Extract the item_Desc* localization key from the entity XML."""
    for el in root.iter("Localization"):
        desc = el.get("Description", "")
        if desc.startswith("@") and not _is_sentinel_loc_ref(desc):
            return desc.lstrip("@")
    return None


def _loc_name_key(root: ET.Element) -> str | None:
    """Extract the item_Name* localization key from the entity XML."""
    for el in root.iter("Localization"):
        name = el.get("Name", "")
        if name.startswith("@") and not _is_sentinel_loc_ref(name):
            return name.lstrip("@")
    return None


# Classification abbreviations for component name tags
_CLASS_ABBREV = {
    "Competition": "CMP",
    "Military": "MIL",
    "Civilian": "CIV",
    "Industrial": "IND",
    "Stealth": "STH",
    "Exploration": "EXP",
}

# Abbreviations for the "Item Type:" field found in mining-head and related
# descriptions that lack the full Size:/Grade:/Class: trio. Extend this dict
# as new gear categories surface that need similar handling.
_ITEM_TYPE_ABBREV: dict[str, str] = {
    "Mining Laser": "MIN",
    "Survey Scanner": "SUR",
}


def _record_tag_fallback(
    fallbacks: dict[str, dict[str, dict[str, Any]]],
    kind: str,
    value: str,
    token: str,
    source: str | None,
) -> None:
    entries = fallbacks[kind]
    record = entries.setdefault(value, {"token": token, "count": 0, "sources": []})
    record["count"] = int(record["count"]) + 1
    sources = record["sources"]
    if source and source not in sources and len(sources) < 5:
        sources.append(source)


def _derive_tag_token(raw: str) -> str:
    """Create a compact 3-letter token for new component classes/types."""
    cleaned = re.sub(r"[^A-Za-z]+", " ", raw).strip()
    if not cleaned:
        return "UNK"

    letters: list[str] = []
    for part in cleaned.split():
        letters.extend(ch for ch in part if ch.isalpha())
        if len("".join(letters)) >= 3:
            break
    token = "".join(letters)[:3].upper()
    return token if token else "UNK"


def _component_name_tag(
    desc_value: str,
    root: ET.Element | None = None,
    report_source: str | None = None,
    fallbacks: dict[str, dict[str, dict[str, object]]] | None = None,
) -> str | None:
    """Build a bracket annotation tag from a component-style description.

    Two paths, both producing the same [...] shape:

      Strict — Size: N + Grade: A-D + Class: <recognised> → "[CLASS-Sx-grade]"
        e.g. "Size: 1\nGrade: A\nClass: Military"  →  "[MIL-S1-A]"
        Ship components (shield, cooler, powerplant, qdrive, radar) all
        author this trio. Preserved from the original implementation.

      Fallback — Size: N (accepts "S" prefix) + Item Type or Grade, no Class:
        → "[TYPE-Sx-grade]"  (Item Type maps to abbrev, Grade present)
        → "[TYPE-Sx]"        (Item Type only)
        → "[Sx-grade]"       (Grade only, unknown type)

    Requiring at least one of {type_abbrev, grade_m} on the fallback path
    keeps a bare [Sx] from leaking onto anything that happens to have
    a Size: line (consumables, ammo containers, etc.).

    Returns None when Size: itself is missing OR when the fallback's
    minimum-information bar isn't met.
    """
    # Strict path — original behaviour unchanged.
    size_m = re.search(r"(?:^|\\n|\n)Size:\s*(\d+)", desc_value)
    grade_m = re.search(r"Grade:\s*([A-D])", desc_value)
    class_m = re.search(r"Class:\s*(\w+)", desc_value)
    if size_m and grade_m and class_m:
        class_name = class_m.group(1).strip()
        abbrev = _CLASS_ABBREV.get(class_name)
        if abbrev is None:
            abbrev = _derive_tag_token(class_name)
            if fallbacks is not None:
                _record_tag_fallback(fallbacks, "class", class_name, abbrev, report_source)
        return f"[{abbrev}-S{size_m.group(1)}-{grade_m.group(1)}]"

    # Fallback path — mining heads / lasers write "Size: S0" / "Size: S00";
    # accept an optional leading 'S' on the digit.
    size_fb = re.search(r"(?:^|\\n|\n)Size:\s*S?(\d+)", desc_value)
    if not size_fb:
        return None
    size_str = size_fb.group(1)
    type_m = re.search(r"Item Type:\s*([^\\\n]+)", desc_value)
    type_name = type_m.group(1).strip() if type_m else ""
    type_abbrev = _ITEM_TYPE_ABBREV.get(type_name)
    if type_abbrev is None and type_name:
        type_abbrev = _derive_tag_token(type_name)
        if fallbacks is not None:
            _record_tag_fallback(fallbacks, "item_type", type_name, type_abbrev, report_source)
    # Re-use grade_m from the strict path (pattern unchanged).
    if type_abbrev and grade_m:
        return f"[{type_abbrev}-S{size_str}-{grade_m.group(1)}]"
    if type_abbrev:
        return f"[{type_abbrev}-S{size_str}]"
    if grade_m:
        return f"[S{size_str}-{grade_m.group(1)}]"
    return None


# CIG's internal trackingSignalType values → in-game community shorthand.
_MISSILE_TRACKING_ABBREV = {
    "CrossSection": "CS",
    "Electromagnetic": "EM",
    "Infrared": "IR",
}


def _missile_name_tag(desc_value: str, root: ET.Element | None = None) -> str | None:
    """Extract [S{size}-{seeker}] tag for guided missiles (e.g. [S1-CS]).

    Prefers the XML's ``trackingSignalType`` attribute (on ``<targetingParams>``)
    over the loc-text "Tracking Signal: …" line so we stay correct even if a
    description is edited or translated. Bombs (no guidance) fall through to a
    plain [S{size}] tag.
    """
    size_m = re.search(r"Size:\s*(\d+)", desc_value)
    if not size_m:
        return None
    size = size_m.group(1)

    seeker_abbrev = None
    if root is not None:
        for el in root.iter():
            if el.tag.endswith("targetingParams") or el.tag.endswith("TargetingParams"):
                raw = el.get("trackingSignalType")
                if raw and raw in _MISSILE_TRACKING_ABBREV:
                    seeker_abbrev = _MISSILE_TRACKING_ABBREV[raw]
                    break
    if seeker_abbrev is None:
        m = re.search(r"Tracking Signal:\s*([A-Za-z ]+?)(?:\\n|\n|$)", desc_value)
        if m:
            normalized = m.group(1).replace(" ", "")
            for raw, abbrev in _MISSILE_TRACKING_ABBREV.items():
                if normalized.lower() == raw.lower():
                    seeker_abbrev = abbrev
                    break

    # Guided missiles get just the seeker abbreviation ([CS]/[EM]/[IR]) so
    # the tag stays compact in-game — the size is already encoded in the
    # missile's display name. Bombs (no seeker) keep [S{size}] since that's
    # the only differentiator they have.
    if seeker_abbrev:
        return f"[{seeker_abbrev}]"
    return f"[S{size}]"


def _mission_loc_key(root: ET.Element) -> str | None:
    """Extract the mission description localization key from MissionBrokerEntry XML.

    Missions store the localization key in the 'description' attribute of the root element.
    """
    desc = root.get("description", "")
    if desc.startswith("@") and not _is_sentinel_loc_ref(desc):
        return desc.lstrip("@")
    return None


_MISSION_COOLDOWN_LABELS = ("Personal cooldown after success", "Abandoned cooldown")
_MISSION_COOLDOWN_OVERRIDE_PARAMS = (
    (
        "boolParamOverrides",
        "ContractBoolParam",
        {
            "HasPersonalCooldown": "hasPersonalCooldown",
            "CanReacceptAfterAbandoning": "canReacceptAfterAbandoning",
            "CanReacceptAfterFailing": "canReacceptAfterFailing",
        },
    ),
    (
        "intParamOverrides",
        "ContractIntParam",
        {
            "PersonalCooldownTime": "personalCooldownTime",
            "PersonalCooldownTimeVariation": "personalCooldownTimeVariation",
            "AbandonedCooldownTime": "abandonedCooldownTime",
            "AbandonedCooldownTimeVariation": "abandonedCooldownTimeVariation",
        },
    ),
)


def _record_mission_cooldowns(
    cooldowns_by_key: dict[str, dict[str, set[str | None]]],
    desc_key: str,
    availability: ET.Element | None,
) -> None:
    details = cooldowns_by_key.setdefault(desc_key, {label: set() for label in _MISSION_COOLDOWN_LABELS})
    record_details = _enh_formatters._mission_cooldown_details(availability) if availability is not None else {}
    for label in _MISSION_COOLDOWN_LABELS:
        details[label].add(record_details.get(label))


def _contract_description_override(element: ET.Element) -> str:
    for path in (
        "./ContractStringParam[@param='Description']",
        "./stringParamOverrides/ContractStringParam[@param='Description']",
    ):
        parameter = element.find(path)
        if parameter is not None:
            value = parameter.get("value", "").lstrip("@")
            if value and value not in _SENTINEL_LOC_KEYS:
                return value
    return ""


def _contract_mission_cooldown_variants(
    contract: ET.Element,
    availability: ET.Element | None,
    description_key: str,
) -> list[tuple[str, ET.Element]]:
    variants = []
    default_attributes = dict(availability.attrib) if availability is not None else {}

    def collect(element: ET.Element, inherited_attributes: dict[str, str], inherited_description: str) -> None:
        effective_description = _contract_description_override(element) or inherited_description
        attributes = inherited_attributes.copy()
        override_roots = [element]
        param_overrides = element.find("paramOverrides")
        if param_overrides is not None:
            override_roots.append(param_overrides)
        for override_root in override_roots:
            for container, param_tag, attribute_names in _MISSION_COOLDOWN_OVERRIDE_PARAMS:
                for override in override_root.findall(f"./{container}/{param_tag}"):
                    attribute = attribute_names.get(override.get("param", ""))
                    value = override.get("value")
                    if attribute is not None and value is not None:
                        attributes[attribute] = value

        subcontracts = element.findall("./subContracts/SubContract")
        if subcontracts:
            for subcontract in subcontracts:
                collect(subcontract, attributes, effective_description)
        else:
            variants.append((effective_description, ET.Element("defaultAvailability", attributes)))

    collect(contract, default_attributes, description_key)
    return variants


def _append_mission_cooldowns(
    out: dict[str, str],
    mission_dir: Path,
    loc: dict[str, str],
    cooldowns_by_key: dict[str, dict[str, set[str | None]]] | None = None,
) -> None:
    if cooldowns_by_key is None:
        cooldowns_by_key = {}
    if mission_dir.exists():
        for xml_file in mission_dir.rglob("*.xml"):
            try:
                root = ET.parse(xml_file).getroot()
            except ET.ParseError:
                continue
            desc_key = _mission_loc_key(root)
            if desc_key:
                _record_mission_cooldowns(cooldowns_by_key, desc_key, root)

    for desc_key, details in cooldowns_by_key.items():
        base_value = out.get(desc_key, loc.get(desc_key))
        if base_value is None:
            continue

        cooldown_lines = []
        for label, values in details.items():
            present_values = sorted(value for value in values if value is not None)
            if not present_values:
                continue
            varies = len(values) > 1
            display_label = f"{label} (varies by variant)" if varies else label
            value_text = "; ".join(present_values)
            if None in values:
                value_text += "; not enabled for some variants"
            cooldown_lines.append(f"<EM4>{display_label}:</EM4> {value_text}")

        if cooldown_lines:
            section = "<EM3>MISSION COOLDOWNS</EM3>\\n" + "\\n".join(cooldown_lines)
            out[desc_key] = f"{base_value}\\n\\n{section}"


def _build_mission_locality_lookup(records_dir: Path, loc: dict[str, str]) -> dict[str, tuple[str, ...]]:
    if not loc:
        return {}

    location_names: dict[str, str] = {}
    starmap_dir = records_dir / "starmap"
    if starmap_dir.exists():
        for xml_file in sorted(starmap_dir.rglob("*.xml")):
            try:
                root = ET.parse(xml_file).getroot()
            except ET.ParseError:
                continue
            location_ref = root.get("__ref", "")
            name_ref = root.get("name", "")
            name_key = name_ref.lstrip("@")
            if not location_ref or _is_sentinel_loc_ref(name_ref) or name_key.lower().startswith("generic_"):
                continue
            name = loc.get(name_key, "").strip()
            if name and not _is_placeholder_text(name):
                location_names[location_ref] = name

    locality_lookup: dict[str, tuple[str, ...]] = {}
    localities_dir = records_dir / "missiondata" / "pu_missionlocality"
    if localities_dir.exists():
        for xml_file in sorted(localities_dir.rglob("*.xml")):
            try:
                root = ET.parse(xml_file).getroot()
            except ET.ParseError:
                continue
            locality_ref = root.get("__ref", "")
            if not locality_ref:
                continue
            names = {
                location_names[reference.get("value", "")]
                for reference in root.findall(".//availableLocations/Reference")
                if reference.get("value", "") in location_names
            }
            if names:
                locality_lookup[locality_ref] = tuple(sorted(names))

    return locality_lookup


def _mission_locality_refs(element: ET.Element | None) -> list[str]:
    if element is None:
        return []

    references: list[str] = []

    def visit(node: ET.Element) -> None:
        for child in node:
            if child.tag in {"subContracts", "SubContract"}:
                continue
            if child.tag == "ContractPrerequisite_Locality":
                reference = child.get("localityAvailable", "")
                if reference:
                    references.append(reference)
            else:
                visit(child)

    if element.tag == "ContractPrerequisite_Locality":
        reference = element.get("localityAvailable", "")
        return [reference] if reference else []
    visit(element)
    return references


def _contract_mission_locality_variants(
    contract: ET.Element,
    availability: ET.Element | None,
    handler_name: str,
    locality_lookup: dict[str, tuple[str, ...]],
    description_key: str,
) -> list[tuple[str, str, tuple[str, ...]]]:
    variants: list[tuple[str, str, tuple[str, ...]]] = []
    default_references = _mission_locality_refs(availability)

    def collect(
        element: ET.Element,
        inherited_references: list[str],
        labels: tuple[str, ...],
        inherited_description: str,
    ) -> None:
        effective_description = _contract_description_override(element) or inherited_description
        references = inherited_references + _mission_locality_refs(element)
        subcontracts = element.findall("./subContracts/SubContract")
        if subcontracts:
            for subcontract in subcontracts:
                subcontract_name = subcontract.get("debugName", "")
                next_labels = labels + ((subcontract_name,) if subcontract_name else ())
                collect(subcontract, references, next_labels, effective_description)
            return

        names = tuple(sorted({name for reference in references for name in locality_lookup.get(reference, ())}))
        label = " / ".join(dict.fromkeys(labels)) or "Contract variant"
        variants.append((effective_description, label, names))

    contract_name = contract.get("debugName", "")
    labels = tuple(name for name in (handler_name, contract_name) if name)
    collect(contract, default_references, labels, description_key)
    return variants


def _append_mission_locations(
    out: dict[str, str],
    loc: dict[str, str],
    locations_by_key: dict[str, list[tuple[str, tuple[str, ...]]]],
) -> None:
    for desc_key, variants in locations_by_key.items():
        base_value = out.get(desc_key, loc.get(desc_key))
        if base_value is None:
            continue

        grouped: dict[tuple[str, ...], list[str]] = {}
        for label, names in variants:
            grouped.setdefault(names, []).append(label)
        if not any(names for names in grouped):
            continue

        location_sets = [names for names in grouped if names]
        variant_specific = len(grouped) > 1
        if not variant_specific:
            location_line = ", ".join(location_sets[0])
            section = f"<EM3>MISSION AVAILABILITY</EM3>\\n<EM4>Static availability locations:</EM4> {location_line}"
        else:
            lines = []
            for names, labels in sorted(grouped.items(), key=lambda item: (item[0], item[1])):
                variant_label = ", ".join(sorted(set(labels)))
                location_text = ", ".join(names) if names else "No specific static locality resolved"
                lines.append(f"<EM4>{variant_label}:</EM4> {location_text}")
            section = "<EM3>MISSION AVAILABILITY (VARIANT-SPECIFIC)</EM3>\\n" + "\\n".join(lines)

        out[desc_key] = f"{base_value}\\n\\n{section}"


def _build_mission_tag_lookup(records_dir: Path) -> dict[str, str]:
    tag_names: dict[str, str] = {}
    tag_dir = records_dir / "tagdatabase"
    if not tag_dir.exists():
        return tag_names

    for xml_file in sorted(tag_dir.rglob("*.xml")):
        try:
            root = ET.parse(xml_file).getroot()
        except ET.ParseError:
            continue
        tag_ref = root.get("__ref", "")
        tag_name = root.get("tagName", "").strip()
        if tag_ref and tag_name:
            tag_names[tag_ref] = tag_name
    return tag_names


def _build_mission_location_name_lookup(records_dir: Path, loc: dict[str, str]) -> dict[str, str]:
    location_names: dict[str, str] = {}
    starmap_dir = records_dir / "starmap"
    if not starmap_dir.exists():
        return location_names

    for xml_file in sorted(starmap_dir.rglob("*.xml")):
        try:
            root = ET.parse(xml_file).getroot()
        except ET.ParseError:
            continue
        location_ref = root.get("__ref", "")
        name_ref = root.get("name", "")
        name_key = name_ref.lstrip("@")
        if not location_ref or _is_sentinel_loc_ref(name_ref) or name_key.lower().startswith("generic_"):
            continue
        name = loc.get(name_key, "").strip()
        if name and not _is_placeholder_text(name):
            location_names[location_ref] = name
    return location_names


def _mission_property_branches(
    handler: ET.Element,
    contract: ET.Element,
    description_key: str,
    template_properties: dict[str, dict[str, ET.Element]] | None = None,
) -> list[tuple[str, str, tuple[ET.Element, ...]]]:
    def direct_properties(element: ET.Element) -> list[ET.Element]:
        properties: list[ET.Element] = []

        def visit(node: ET.Element) -> None:
            for child in node:
                if child.tag in {"Contract", "CareerContract", "SubContract"}:
                    continue
                if child.tag == "MissionProperty":
                    properties.append(child)
                visit(child)

        visit(element)
        return properties

    shared_properties = {prop.get("missionVariableName", ""): prop for prop in direct_properties(handler)}
    branches: list[tuple[str, str, tuple[ET.Element, ...]]] = []
    labels = [handler.get("debugName", ""), contract.get("debugName", "")]

    def collect(
        element: ET.Element,
        inherited: dict[str, ET.Element],
        variant_labels: tuple[str, ...],
        inherited_description: str,
    ) -> None:
        effective_description = _contract_description_override(element) or inherited_description
        properties = inherited.copy()
        properties.update({prop.get("missionVariableName", ""): prop for prop in direct_properties(element)})
        # Template properties are the lowest-precedence base: they only fill names the chain left unset.
        for name, prop in (template_properties or {}).get(element.get("template", ""), {}).items():
            properties.setdefault(name, prop)
        subcontracts = element.findall("./subContracts/SubContract")
        if subcontracts:
            for subcontract in subcontracts:
                subcontract_name = subcontract.get("debugName", "")
                next_labels = variant_labels + ((subcontract_name,) if subcontract_name else ())
                collect(subcontract, properties, next_labels, effective_description)
            return
        label = " / ".join(dict.fromkeys(name for name in variant_labels if name)) or "Contract variant"
        branches.append((effective_description, label, tuple(properties.values())))

    collect(contract, shared_properties, tuple(labels), description_key)
    return branches


def _mission_requirement_lines(
    requirements: list[tuple[str, str, str | None, str | None, bool, bool, tuple[str, ...]]],
) -> list[str]:
    lines = []
    rank_specs = {(req[4], req[2], req[5], req[3]) for req in requirements}
    if len(rank_specs) == 1 and any(next(iter(rank_specs))):
        has_minimum, minimum, has_maximum, maximum = next(iter(rank_specs))
        if has_minimum:
            lines.append(f"<EM4>Minimum Standing:</EM4> {minimum or 'Unknown'}")
        if has_maximum:
            lines.append(f"<EM4>Maximum Standing:</EM4> {maximum or 'Unknown'}")
    elif any(req[4] or req[5] for req in requirements):
        rank_by_variant = []
        for requirement in requirements:
            parts = []
            if requirement[4]:
                parts.append(f"Minimum Standing: {requirement[2] or 'Unknown'}")
            if requirement[5]:
                parts.append(f"Maximum Standing: {requirement[3] or 'Unknown'}")
            label = requirement[1] or requirement[0] or "Variant"
            rank_by_variant.append(f"{label}: {', '.join(parts) or 'No rank requirement'}")
        lines.append("<EM4>Rank Requirements (varies by variant):</EM4> " + "; ".join(dict.fromkeys(rank_by_variant)))

    return lines


def _humanize_mission_tag(tag_name: str) -> str:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", tag_name.replace("_", " "))
    return re.sub(r"\s+", " ", spaced).strip()


def _mission_spawn_group_lines(properties: tuple[ET.Element, ...], tag_names: dict[str, str]) -> tuple[str, ...]:
    lines: list[str] = []
    for prop in properties:
        if prop.get("missionVariableName") != "MissionTargets_BP":
            continue
        for group in prop.findall(".//SpawnDescription_ShipGroup"):
            group_name = group.get("Name", "").strip()
            if not group_name:
                continue

            candidate_filters: set[tuple[tuple[str, ...], tuple[str, ...]]] = set()
            for ship in group.findall(".//SpawnDescription_Ship"):
                positive_tags: set[str] = set()
                positive_tag_container = ship.find("./tags")
                if positive_tag_container is not None:
                    for reference in positive_tag_container.iter("Reference"):
                        tag_name = tag_names.get(reference.get("value", ""))
                        if tag_name:
                            positive_tags.add(_humanize_mission_tag(tag_name))
                negative_tags: set[str] = set()
                for reference in ship.findall(".//negativeTags//Reference"):
                    tag_name = tag_names.get(reference.get("value", ""))
                    if tag_name:
                        negative_tags.add(_humanize_mission_tag(tag_name))
                if positive_tags or negative_tags:
                    candidate_filters.add((tuple(sorted(positive_tags)), tuple(sorted(negative_tags))))

            explicit_ranges: dict[str, int] = {}
            for attribute, value in group.attrib.items():
                key = attribute.lower()
                if not key.startswith(("min", "max")) or not any(
                    token in key for token in ("ship", "spawn", "count", "amount", "concurrent")
                ):
                    continue
                try:
                    explicit_ranges[key[:3]] = int(value)
                except ValueError:
                    continue

            group_range = _ship_group_range(group)
            has_ships = group_range.maximum > 0
            minimum = explicit_ranges.get("min", group_range.minimum if has_ships else None)
            maximum = explicit_ranges.get("max", group_range.maximum if has_ships else None)
            if minimum is None and maximum is None:
                continue
            if minimum is None:
                minimum = maximum
            if maximum is None:
                maximum = minimum
            if minimum == maximum == 1:
                count_text = "1 ship"
            elif minimum == maximum:
                count_text = f"{minimum} ships"
            else:
                count_text = f"{minimum}-{maximum} ships"

            details = [count_text]
            candidate_filters = {
                (tuple(tag for tag in positive if tag != _humanize_mission_tag(group_name)), negative)
                for positive, negative in candidate_filters
            }
            candidate_filters = {
                (positive, negative) for positive, negative in candidate_filters if positive or negative
            }
            if len(candidate_filters) == 1:
                positive, negative = next(iter(candidate_filters))
                if positive:
                    details.append(f"filters: {', '.join(positive)}")
                if negative:
                    details.append(f"excludes: {', '.join(negative)}")
            elif candidate_filters:
                candidates = []
                for positive, negative in sorted(candidate_filters):
                    candidate = " + ".join(positive) or "unresolved positive tags"
                    if negative:
                        candidate += f" (excludes: {', '.join(negative)})"
                    candidates.append(candidate)
                details.append(f"candidate filters: {' / '.join(candidates)}")
            line = f"{group_name} ({'; '.join(details)})"
            if line not in lines:
                lines.append(line)
    return tuple(lines)


def _mission_destination_label(prop: ET.Element) -> str:
    variable = prop.get("missionVariableName", "")
    order = re.search(r"BP(\d+)", variable, re.IGNORECASE)
    label = re.sub(r"_?BP\d+", "", variable, flags=re.IGNORECASE)
    label = re.sub(r"(Location|Destination)$", "", label, flags=re.IGNORECASE)
    label = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", label.replace("_", " ")).strip()
    if not label:
        label = prop.get("extendedTextToken", "Location").strip()
    if order:
        label = f"{label} (order {order.group(1)})"
    return label


def _mission_destination_lines(
    properties: tuple[ET.Element, ...],
    tag_names: dict[str, str],
    location_names: dict[str, str],
) -> tuple[str, ...]:
    lines: list[str] = []
    for prop in properties:
        extended_token = prop.get("extendedTextToken", "")
        if extended_token not in {"Location", "Destination"}:
            continue
        for value in prop.findall(".//MissionPropertyValue_Location"):
            tag_search_references = {
                reference.get("value", "")
                for reference in value.findall(".//DataSetMatchCondition_TagSearch//Reference")
            }
            named_locations = {
                location_names[reference.get("value", "")]
                for reference in value.findall(".//Reference")
                if reference.get("value", "") not in tag_search_references
                and reference.get("value", "") in location_names
            }
            criteria: list[str] = []
            for tag_search in value.findall(".//DataSetMatchCondition_TagSearch"):
                terms = []
                for term in tag_search.findall("./tagSearch/TagSearchTerm"):
                    positive = sorted(
                        {
                            _humanize_mission_tag(tag_names[reference.get("value", "")])
                            for reference in term.findall("./positiveTags//Reference")
                            if reference.get("value", "") in tag_names
                        }
                    )
                    negative = sorted(
                        {
                            _humanize_mission_tag(tag_names[reference.get("value", "")])
                            for reference in term.findall("./negativeTags//Reference")
                            if reference.get("value", "") in tag_names
                        }
                    )
                    term_text = " + ".join(positive)
                    if negative:
                        term_text += ("; " if term_text else "") + f"excluding {', '.join(negative)}"
                    if term_text:
                        terms.append(term_text)
                if terms:
                    criteria.append(" or ".join(terms))

            details = []
            if named_locations:
                details.append(", ".join(sorted(named_locations)))
            if criteria:
                details.append("criteria: " + "; ".join(criteria))
            if value.find(".//DataSetMatchCondition_ExcludeProperty") is not None:
                details.append("excluding the selected location")
            if not details:
                continue
            pool_label = _mission_destination_label(prop)
            line = f"Possible {pool_label} pool: {'; '.join(details)}"
            if line not in lines:
                lines.append(line)
    return tuple(lines)


def _append_mission_detail_variants(
    out: dict[str, str],
    loc: dict[str, str],
    details_by_key: dict[str, list[tuple[str, tuple[str, ...]]]],
    section_heading: str,
) -> None:
    for desc_key, variants in details_by_key.items():
        base_value = out.get(desc_key, loc.get(desc_key))
        if base_value is None:
            continue
        grouped: dict[tuple[str, ...], list[str]] = {}
        for label, details in variants:
            if details:
                grouped.setdefault(details, []).append(label)
        if not grouped:
            continue
        if len(grouped) == 1:
            detail_lines = next(iter(grouped))
            section = f"<EM3>{section_heading}</EM3>\\n" + "\\n".join(f"<EM4>{line}</EM4>" for line in detail_lines)
        else:
            lines = []
            for details, labels in sorted(grouped.items()):
                variant_label = ", ".join(sorted(set(labels)))
                lines.append(f"<EM4>{variant_label}:</EM4> {'; '.join(details)}")
            section = f"<EM3>{section_heading} (VARIANT-SPECIFIC)</EM3>\\n" + "\\n".join(lines)
        out[desc_key] = f"{base_value}\\n\\n{section}"


_FPS_TOKENS = (
    "_fps",
    "fps_",
    "_onfoot",
    "onfoot_",
    "_ugf",
    "ugf_",
)
_FPS_PLUS_SHIP_TOKENS = (
    "cargo",
    "recover",
    "salvage",
    "freight",
    "hauling",
)


def _classify_mission_engagement(loc_key: str | None) -> str:
    """Classify a mission as FPS, Ship, or FPS & Ship from its loc_key.

    Uses CIG's own naming convention: FPS-themed missions embed tokens like
    ``_fps_``, ``_ugf_``, or ``_onfoot_`` in the loc_key. Missions that also
    involve a transport/cargo phase get the combined "FPS & Ship" label.

    Returns:
        "FPS", "Ship", or "FPS & Ship"
    """
    if not loc_key:
        return "Ship"
    key = loc_key.lower()
    is_fps = any(t in key for t in _FPS_TOKENS)
    if not is_fps:
        return "Ship"
    has_transport = any(t in key for t in _FPS_PLUS_SHIP_TOKENS)
    return "FPS & Ship" if has_transport else "FPS"


def _fire_rate(root: ET.Element) -> str | None:
    """Return the primary fire rate found in weapon fire actions.

    Searches in priority order:
    1. Default or primary fire mode (if marked)
    2. Highest fire rate if multiple modes exist
    """
    fire_rates = []  # List of (rate_value, is_primary)

    try:
        for el in root.iter():
            if "WeaponActionFire" in el.tag:
                fr = el.get("fireRate")
                if not fr:
                    continue

                try:
                    v = float(fr)
                    if v <= 0:
                        continue

                    # Check if this is marked as default/primary
                    is_default = el.get("default") == "1" or el.get("isDefault") == "true"
                    action_type = el.get("actionType", "")
                    is_primary = is_default or "primary" in action_type.lower()

                    fire_rates.append((v, is_primary))
                except (ValueError, TypeError):
                    pass
    except Exception:
        pass

    if not fire_rates:
        return None

    # Sort by primary first, then by rate (highest)
    fire_rates.sort(key=lambda x: (-int(x[1]), -x[0]))
    return str(fire_rates[0][0])


_FIRE_MODE_LABELS = {
    "rapid": "Auto",
    "single": "Semi-Auto",
    "burst": "Burst",
    "charge": "Charge",
    "shotgun": "Shotgun",
    "slug": "Slug",
}
_FIRE_MODE_LOC_PREFIXES = ("firemode_", "ui_weapons_firemode_")


def _fire_mode_label(el: ET.Element, loc: dict | None) -> str | None:
    # Prefer a clean label from the raw name attribute
    raw_name = (el.get("name") or "").strip()
    label = _FIRE_MODE_LABELS.get(raw_name.lower())
    loc_ref = el.get("localisedName", "").lstrip("@").lower()
    if not label and loc_ref.startswith(_FIRE_MODE_LOC_PREFIXES):
        label = _FIRE_MODE_LABELS.get(loc_ref.rsplit("_", 1)[-1])
    if not label:
        # Sentinel loc-keys (e.g. @LOC_PLACEHOLDER) render as literal ``<= PLACEHOLDER =>`` in-game.
        loc_key = el.get("localisedName", "")
        if _is_sentinel_loc_ref(loc_key):
            return None
        if loc_key.startswith("@") and loc is not None:
            label = (loc.get(loc_key[1:]) or raw_name or "").strip("[] ")
        else:
            label = raw_name or loc_key.strip("[] ")
    if not label or _is_placeholder_text(label):
        return None
    return label


def _fire_modes(root: ET.Element, loc: dict | None = None) -> list[str]:
    names = []
    for el in root.iter():
        if "WeaponActionFire" in el.tag:
            label = _fire_mode_label(el, loc)
            if label and label not in names:
                names.append(label)
    return names


def _positive_float(value: str | None) -> float:
    try:
        return max(float(value or 0), 0.0)
    except ValueError:
        return 0.0


def _mode_fire_rate(mode: ET.Element) -> float:
    if "Sequence" in mode.tag:
        cycle = [
            _positive_float(entry.get("delay"))
            for entry in mode.iter("SWeaponSequenceEntryParams")
            if entry.get("unit") == "RPM"
        ]
        if any(cycle):
            return max(cycle)
    elif "DynamicCondition" in mode.tag:
        default_action = mode.find("defaultWeaponAction")
        if default_action is not None:
            mode = default_action
    return max(
        (_positive_float(el.get("fireRate")) for el in mode.iter() if "WeaponActionFire" in el.tag),
        default=0.0,
    )


def _mode_label(mode: ET.Element, loc: dict | None) -> str:
    if "DynamicCondition" in mode.tag:
        default_action = mode.find("defaultWeaponAction")
        if default_action is not None:
            action = next((el for el in default_action.iter() if "WeaponActionFire" in el.tag), None)
            if action is not None:
                label = _fire_mode_label(action, loc)
                spin_up = _positive_float(action.get("spinUpTime"))
                if label and spin_up > 0:
                    return f"{label} ({spin_up:g} s spin-up)"
                if label:
                    return label
            mode = default_action
    for el in mode.iter():
        if el is mode or "WeaponAction" in el.tag:
            label = _fire_mode_label(el, loc)
            if label:
                return label
    return ""


def _fire_rates_by_mode(root: ET.Element, loc: dict | None = None) -> list[tuple[str, float]]:
    """Return one (label, RPM) pair per player-selectable fire mode.

    Only direct children of ``fireActions`` are modes; actions nested inside
    sequences, parallel groups and conditional actions are steps of that mode.
    """
    rates: list[tuple[str, float]] = []
    for fire_actions in root.iter("fireActions"):
        for mode in fire_actions:
            rate = _mode_fire_rate(mode)
            entry = (_mode_label(mode, loc), rate)
            if rate > 0 and entry not in rates:
                rates.append(entry)
    return rates


def _weapon_heat_lines(root: ET.Element, loc: dict | None = None) -> list[str]:
    heat = root.find(".//SWeaponSimplifiedHeatParams")
    if heat is None:
        return []

    parts = []
    shot_heat = []
    alternate_heat_costs = []
    conditional_heat_lines = []
    overheat = heat.get("overheatTemperature")
    cooling = heat.get("coolingPerSecond")
    cooling_delay = heat.get("timeTillCoolingStarts")

    for fire_actions in root.iter("fireActions"):
        for mode in fire_actions:
            if "DynamicCondition" in mode.tag:
                default_action = mode.find("defaultWeaponAction")
                actions = (
                    [el for el in default_action.iter() if "WeaponActionFire" in el.tag]
                    if default_action is not None
                    else []
                )
                conditionals = mode.findall("./conditionalWeaponActions/SConditionalWeaponAction")
            else:
                actions = [el for el in mode.iter() if "WeaponActionFire" in el.tag]
                conditionals = []

            for action in actions:
                label = _fire_mode_label(action, loc) or "Fire mode"
                heat_per_shot = _positive_float(action.get("heatPerShot"))
                if heat_per_shot > 0:
                    heat_text = _fmt(heat_per_shot, "", 1).removesuffix(".0")
                    detail = f"{label} {heat_text}/shot"
                    if detail not in shot_heat:
                        shot_heat.append(detail)

                launcher = action.find(".//SProjectileLauncher")
                heat_cost = _positive_float(launcher.get("heatCost") if launcher is not None else None)
                if heat_cost > 0:
                    detail = f"{label} {_fmt(heat_cost)}/shot"
                    if detail not in alternate_heat_costs:
                        alternate_heat_costs.append(detail)

            for conditional in conditionals:
                comparer = conditional.find("./condition/SWeaponConditionHeatLevel/comparer")
                conditional_action: ET.Element | None = None
                for el in conditional.iter():
                    if "WeaponActionFire" in el.tag:
                        conditional_action = el
                        break
                if comparer is None or conditional_action is None:
                    continue
                operators = {
                    "Greater": ">",
                    "GreaterEqual": ">=",
                    "Less": "<",
                    "LessEqual": "<=",
                    "Equal": "=",
                }
                operator = operators.get(comparer.get("mode") or "")
                threshold = comparer.get("value")
                if operator is None or threshold is None:
                    continue

                try:
                    rate = float(conditional_action.get("fireRate", "0"))
                    threshold_value = float(threshold)
                except ValueError:
                    continue
                launcher = conditional_action.find(".//SProjectileLauncher")
                heat_cost = _positive_float(launcher.get("heatCost") if launcher is not None else None)
                detail = f"Heat-gated fire: {_fmt(rate)} RPM when heat level {operator} {threshold_value:g}"
                if heat_cost > 0:
                    detail += f"; {_fmt(heat_cost)} heat/shot"
                if detail not in conditional_heat_lines:
                    conditional_heat_lines.append(detail)

    if shot_heat:
        parts.append(" / ".join(shot_heat))
    if overheat is not None:
        parts.append(f"Overheat: {_fmt(overheat)}")
    if cooling is not None:
        detail = f"Cooling: {_fmt(cooling)}/s"
        if cooling_delay is not None:
            detail += f" after {_fmt(cooling_delay, 's', 1)}"
        parts.append(detail)

    lines = ["Heat: " + "  |  ".join(parts)] if parts else []
    if alternate_heat_costs:
        lines.append("Heat Cost: " + " / ".join(alternate_heat_costs))
    lines.extend(conditional_heat_lines)
    return lines


_DAMAGE_TYPES = (
    "DamagePhysical",
    "DamageEnergy",
    "DamageDistortion",
    "DamageThermal",
    "DamageBiochemical",
    "DamageStun",
)
_DAMAGE_LABELS = {
    "DamagePhysical": "Phys",
    "DamageEnergy": "Energy",
    "DamageDistortion": "Distort",
    "DamageThermal": "Thermal",
    "DamageBiochemical": "Bio",
    "DamageStun": "Stun",
}


def _ammo_damage(ammo_root: ET.Element) -> float:
    """Sum all damage types from the ammo's DamageInfo element."""
    total = 0.0
    for info in ammo_root.iter("DamageInfo"):
        for attr in _DAMAGE_TYPES:
            try:
                total += float(info.get(attr, 0))
            except ValueError:
                pass
    return total


def _ammo_damage_breakdown(ammo_root: ET.Element) -> tuple[float, dict]:
    """Return (total_damage, {label: amount}) for non-zero damage types.

    Only reads the primary <damage> element, not damage drop-off values.
    """
    totals: dict[str, float] = {}
    # Find the primary damage element (direct child of projectile params, not drop-off)
    damage_elem = ammo_root.find(".//damage")
    if damage_elem is not None:
        for info in damage_elem.iter("DamageInfo"):
            for attr in _DAMAGE_TYPES:
                try:
                    v = float(info.get(attr, 0))
                    if v:
                        lbl = _DAMAGE_LABELS[attr]
                        totals[lbl] = totals.get(lbl, 0.0) + v
                except ValueError:
                    pass
    else:
        # Fallback: look for DamageInfo that's NOT inside damageDropParams
        for info in ammo_root.iter("DamageInfo"):
            # ElementTree doesn't support parent traversal - just use first DamageInfo
            for attr in _DAMAGE_TYPES:
                try:
                    v = float(info.get(attr, 0))
                    if v:
                        lbl = _DAMAGE_LABELS[attr]
                        totals[lbl] = totals.get(lbl, 0.0) + v
                except ValueError:
                    pass
            break  # Only use the first DamageInfo found
    return sum(totals.values()), totals


# ── Per-type stat generators ──────────────────────────────────────────────────


def _extract_mission_xp(root: ET.Element, reputation_lookup: dict[str, int] | None = None) -> int:
    """Extract mission success XP from primary reputation scope only.

    Gets the first (success outcome) reputation rewards, but only sums from the PRIMARY faction.
    Ignores bonus reputation for secondary factions/scopes. This matches SCMDB mission XP values
    which show only the primary faction reward, not bonuses.
    """
    reputation_lookup = reputation_lookup or {}
    total_rep_xp = 0

    # Only process the first SReputationAmountListParams (the success outcome)
    rep_lists = root.findall(".//missionResultReputationRewards/SReputationAmountListParams")
    if rep_lists:
        first_outcome = rep_lists[0]
        rep_amounts = first_outcome.findall(".//SReputationAmountParams")

        # Only count the FIRST reputation scope (primary faction)
        # Skip bonus reputation for secondary factions/scopes
        if rep_amounts:
            primary_scope = rep_amounts[0].get("reputationScope")
            for rep_amount in rep_amounts:
                # Only count rewards from the primary reputation scope
                if rep_amount.get("reputationScope") == primary_scope:
                    reward_uuid = rep_amount.get("reward")
                    if reward_uuid and reward_uuid in reputation_lookup:
                        xp_val = reputation_lookup[reward_uuid]
                        total_rep_xp += xp_val

    return total_rep_xp


_SPAWN_HOSTILE_TOKENS = (
    "hostile",
    "enem",
    "target",
    "reinforcement",
    "interdiction",
    "wave",
    "acepilot",
    "bomber",
    "pirate",
    "bandit",
    "boss",
    "killship",
    "eliminate",
    "attacker",
    "ambush",
    "defendingships",
    "supportships",
    "scout",
    "hijack",
    "ambuscade",
)
_SPAWN_FRIENDLY_VARIABLE_TOKENS = (
    "cargoship",
    "recipient",
    "escortship",
    "attackedship",
    "allied",
    "friendly",
    "salvage",
    "decoy",
    "fake",
    "heist",
    "civ",
)
_SPAWN_FRIENDLY_NAME_TOKENS = (*_SPAWN_FRIENDLY_VARIABLE_TOKENS, "shiptodefend", "escort", "hostage")
_NPC_COMBAT_ROLE_PATTERN = re.compile(r"soldier|cqc|sniper|jugger|grunt|\btech", re.IGNORECASE)


def _spawn_hostility(text: str, friendly_tokens: tuple[str, ...]) -> bool | None:
    normalized = text.lower().replace("_", "").replace(" ", "")
    if any(token in normalized for token in _SPAWN_HOSTILE_TOKENS):
        return True
    if any(token in normalized for token in friendly_tokens):
        return False
    return None


def _int_attr(element: ET.Element, name: str) -> int:
    try:
        return int(element.get(name, "0"))
    except ValueError:
        return 0


def _ship_group_range(group: ET.Element) -> CountRange:
    """Sum each ship slot; options within a ``SpawnDescription_ShipOptions`` slot are alternatives."""
    slots: list[CountRange] = []

    def visit(node: ET.Element) -> None:
        for child in node:
            if child.tag == "SpawnDescription_ShipOptions":
                amounts = [_int_attr(ship, "concurrentAmount") for ship in child.iter("SpawnDescription_Ship")]
                if amounts:
                    slots.append(CountRange(min(amounts), max(amounts)))
            elif child.tag == "SpawnDescription_Ship":
                amount = _int_attr(child, "concurrentAmount")
                slots.append(CountRange(amount, amount))
            else:
                visit(child)

    visit(group)
    return sum(slots, CountRange())


def _npc_group_range(group: ET.Element) -> CountRange:
    """Range across alternative NPC options; respawning options (``maxSpawns=-1``) are open-ended."""
    option_ranges: list[CountRange] = []
    for option in group.findall(".//SpawnDescription_NPCOption") or [group]:
        settings = option.find(".//autoSpawnSettings")
        if settings is None:
            continue
        max_spawns = _int_attr(settings, "maxSpawns")
        max_group = _int_attr(settings, "maxGroupSize")
        if max_spawns == -1:
            count = max(_int_attr(settings, "maxConcurrentSpawns"), max_group)
        else:
            count = max(max_spawns, max_group)
        if count > 0:
            option_ranges.append(CountRange(count, count, max_spawns == -1))
    if option_ranges:
        return CountRange.spanning(option_ranges)
    match = re.search(r"x\s*(\d+)", group.get("Name", ""))
    if match:
        count = int(match.group(1))
        return CountRange(count, count)
    return CountRange()


def _extract_spawn_counts(element: ET.Element) -> SpawnCounts:
    """Count hostile and non-hostile ships and NPCs spawned within *element*.

    Each group is classified by its enclosing MissionProperty's
    ``missionVariableName`` first, then by the group name. NPC groups with an
    allied marker are non-hostile; otherwise a combat role such as Soldier or
    Sniper identifies an unlabelled group as hostile. Groups without a
    hostility signal are excluded. Turret ship groups are reported separately by
    ``_extract_turret_info``.
    """
    counts: dict[str, list[CountRange]] = {
        "hostile_ships": [],
        "hostile_npcs": [],
        "non_hostile_ships": [],
        "non_hostile_npcs": [],
    }

    def classify(group: ET.Element, variable: str) -> bool | None:
        hostile = _spawn_hostility(variable, _SPAWN_FRIENDLY_VARIABLE_TOKENS)
        if hostile is None:
            hostile = _spawn_hostility(group.get("Name", ""), _SPAWN_FRIENDLY_NAME_TOKENS)
        return hostile

    def visit(node: ET.Element, variable: str) -> None:
        if node.tag == "MissionProperty":
            variable = node.get("missionVariableName", "")
        if node.tag == "SpawnDescription_ShipGroup":
            if "turret" in node.get("Name", "").lower():
                return
            hostile = classify(node, variable)
            if hostile is not None:
                counts["hostile_ships" if hostile else "non_hostile_ships"].append(_ship_group_range(node))
            return
        if node.tag == "SpawnDescription_NPC_Group":
            if any(s.get("missionAlliedMarker") == "1" for s in node.iter("autoSpawnSettings")):
                hostile = False
            else:
                hostile = classify(node, variable)
            if hostile is None and _NPC_COMBAT_ROLE_PATTERN.search(node.get("Name", "")):
                hostile = True
            if hostile is not None:
                counts["hostile_npcs" if hostile else "non_hostile_npcs"].append(_npc_group_range(node))
            return
        for child in node:
            visit(child, variable)

    visit(element, "")
    return SpawnCounts(**{name: sum(ranges, CountRange()) for name, ranges in counts.items()})


def _extract_turret_info(root: ET.Element) -> str | None:
    """Return a formatted ``count (hostility)`` string for mission turrets, or None.

    Two CIG signal sources used together:

    1. ``SpawnDescription_ShipGroup Name="Turrets"`` — the mission spawns
       turrets via spawn data.  ``concurrentAmount`` on each child
       ``SpawnDescription_Ship`` gives the count.
    2. ``MissionProperty missionVariableName="OverrideTurretHosility_BP"``
       (note the CIG typo: "Hosility") — explicit hostility override;
       value="1" = hostile, value="0" = friendly.

    Hostility defaults to "hostile" when no explicit override is present,
    matching the live data where all 8 override-bearing missions set value=1.
    """
    turret_count = 0
    for sg in root.findall(".//SpawnDescription_ShipGroup"):
        if "turret" not in sg.get("Name", "").lower():
            continue
        ships = sg.findall(".//SpawnDescription_Ship")
        turret_count += sum(int(s.get("concurrentAmount", "0")) for s in ships)

    explicit_hostility: bool | None = None
    for prop in root.findall(".//MissionProperty"):
        if prop.get("missionVariableName") == "OverrideTurretHosility_BP":
            val_el = prop.find(".//MissionPropertyValue_Boolean")
            if val_el is not None:
                explicit_hostility = val_el.get("value") == "1"
            break

    if turret_count == 0 and explicit_hostility is None:
        return None

    hostility = "hostile" if (explicit_hostility is None or explicit_hostility) else "friendly"
    if turret_count > 0:
        return f"{turret_count} ({hostility})"
    return f"present ({hostility})"


def _parse_difficulty_rating(value: str) -> int:
    """Extract the trailing numeric rating from a difficulty attribute value.

    Example: 'Hard_PvE_or_Easy_PvP_action_5' → 5
    """
    if not value:
        return 0
    parts = value.rsplit("_", 1)
    if len(parts) == 2 and parts[1].isdigit():
        return int(parts[1])
    return 0


def _extract_difficulty(element: ET.Element) -> str:
    """Extract difficulty rating from a ContractDifficulty element or missionDifficulty attribute.

    For contract generators: parses the 4-axis ContractDifficulty element.
    For pu_missions: falls back to the simple missionDifficulty integer attribute.

    Returns a formatted difficulty string, or empty string if not available.
    """
    # Try ContractDifficulty element first (contract generators)
    diff_elem = element.find(".//ContractDifficulty")
    if diff_elem is not None:
        combat = _parse_difficulty_rating(diff_elem.get("mechanicalSkill", ""))
        complexity = _parse_difficulty_rating(diff_elem.get("mentalLoad", ""))
        risk = _parse_difficulty_rating(diff_elem.get("riskOfLoss", ""))
        knowledge = _parse_difficulty_rating(diff_elem.get("gameKnowledge", ""))
        if any([combat, complexity, risk, knowledge]):
            parts = []
            if combat:
                parts.append(f"Combat {combat}/7")
            if complexity:
                parts.append(f"Complexity {complexity}/7")
            if risk:
                parts.append(f"Risk {risk}/7")
            if knowledge:
                parts.append(f"Knowledge {knowledge}/7")
            return " | ".join(parts)

    # Fallback: simple missionDifficulty attribute (pu_missions)
    diff_val = element.get("missionDifficulty", "-1")
    if diff_val and diff_val != "-1":
        try:
            return f"{int(diff_val)}/7"
        except ValueError:
            pass

    return ""


def _extract_mission_flags(root: ET.Element) -> list[str]:
    """Extract boolean mission flags from a MissionBrokerEntry XML root.

    Returns list of flag strings like 'Chain', 'Starter', 'Unique'.
    """
    flags = []

    linked = root.get("linkedMission", NULL_UUID)
    if linked != NULL_UUID:
        flags.append("Chain")

    if root.get("tutorial") == "1":
        flags.append("Starter")

    if root.get("onceOnly") == "1":
        flags.append("Unique")

    return flags


def _name_from_blueprint_filename(bp_xml: Path) -> str:
    """Best-effort fallback display name from a blueprint XML's filename.

    Used when the blueprint's entityClass UUID isn't resolvable in the
    entity_names lookup (CIG sometimes ships blueprint references ahead
    of the entity definitions in PTU patches). The result isn't pretty
    but it's recognisable enough for users to know what reward category
    a mission pays — much better than dropping the whole BP tag.

    Examples:
        bp_craft_nozzle_fuelgiver_grin_nozzlefast.xml
            → "Nozzle Fuelgiver Grin Nozzlefast"
        bp_craft_salvage_modifier_scraper_large.xml
            → "Salvage Modifier Scraper Large"
        bp_rewards_eckhartsecuritykillnpcboss.xml
            → "Eckhartsecuritykillnpcboss"
    """
    stem = bp_xml.stem
    # Strip common prefixes — bp_craft_, bp_rewards_, bp_ — so the
    # surfaced part is the descriptive tail.
    for prefix in ("bp_craft_", "bp_rewards_", "bp_"):
        if stem.startswith(prefix):
            stem = stem[len(prefix) :]
            break
    # Replace separators with spaces and title-case.
    return stem.replace("_", " ").replace("-", " ").title()


# Matches a leading CIG-baked size designator in an entity display name —
# "S0 Helix", "S00 Hofstede", "S1 …" etc. Mining heads and a handful of
# other entity classes carry the size as a prefix on the loc-name attribute
# itself (rather than in the description's Size: header field that the tagger
# reads). Anchored on a word boundary + required digits so names starting
# with 'S' + letters (Sasquatch, Slicer) are left alone.
_CIG_SIZE_PREFIX_RE = re.compile(r"^S\d+\s+", re.IGNORECASE)


def _strip_cig_size_prefix(name: str) -> str:
    """Remove a leading 'S0 ' / 'S00 ' / 'S1 ' size prefix from a display name."""
    return _CIG_SIZE_PREFIX_RE.sub("", name, count=1)


# Pool rank label — Shubin and similar families name their progression-
# gated pools with a RankN or RankNtoM suffix (e.g. bp_rewards_shubinrank0to1
# / shubinrank2to3 / shubinrank4). Surfacing those as a sub-section label
# in POTENTIAL BLUEPRINTS lets a player tell at a glance which rewards
# correspond to which reputation tier.
#
# Two patterns to recognise:
#   RankNtoM → "Rank N–M"   (e.g. Rank0to1 → "Rank 0–1")
#   RankN    → "Rank N"     (e.g. Rank4 → "Rank 4")
_POOL_RANK_RANGE_RE = re.compile(r"rank(\d+)to(\d+)", re.IGNORECASE)
_POOL_RANK_SINGLE_RE = re.compile(r"rank(\d+)", re.IGNORECASE)


def _pool_rank_label(stem: str) -> str:
    """Derive a human-readable rank-tier label from a blueprint pool's filename.

    Examples:
      "bp_rewards_shubinrank0to1"  → "Rank 0–1"
      "bp_rewards_shubinrank4"     → "Rank 4"
      "bp_rewards_shubinrank2to3"  → "Rank 2–3"
      "bp_rewards_headhuntersmercenaryshipregionc" → ""  (region, not rank)

    Returns empty string when no rank token matches — callers should
    treat that as "no label" and render the sub-section header without
    a rank suffix.
    """
    if not stem:
        return ""
    m_range = _POOL_RANK_RANGE_RE.search(stem)
    if m_range:
        return f"Rank {m_range.group(1)}\u2013{m_range.group(2)}"
    m_single = _POOL_RANK_SINGLE_RE.search(stem)
    if m_single:
        return f"Rank {m_single.group(1)}"
    return ""


def build_blueprint_pool_lookup(
    pool_dir: Path,
    bp_dir: Path,
    entity_names: dict[str, str],
    entity_names_by_filename: dict[str, str] | None = None,
    entity_name_tags: dict[str, str] | None = None,
) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Build mapping of blueprint pool UUID → list of craftable item display names.

    Args:
        pool_dir: Directory containing BlueprintPoolRecord XMLs (blueprintmissionpools)
        bp_dir: Directory containing CraftingBlueprintRecord XMLs (blueprints/crafting)
        entity_names: UUID → display name lookup for resolving crafted item entities
        entity_names_by_filename: xml_file.stem.lower() → display name, second-tier
            fallback for blueprints whose entityClass UUID is absent from entity_names.
            Pass None to skip this tier (e.g. when called outside the main pipeline).
        entity_name_tags: UUID → "[CLASS-Sx-grade]" tag built by build_scitem_lookups.
            When supplied AND the tier-1 (UUID) match hits, the tag is appended to the
            display name. Tier-2/3 paths skip the tag. Pass None to omit annotation
            (pre-1.4.0 behaviour).

    Returns:
        Tuple of:
          - pool_items: {pool __ref UUID: sorted list of item display names}
          - pool_names: {pool __ref UUID: filename stem}. The stem is the
            CIG-authored filename minus the bp_rewards_ / bp_ prefix
            (e.g. shubinrank0to1). Downstream uses this to derive
            sub-section labels via _pool_rank_label.
    """
    if not pool_dir.exists() or not bp_dir.exists():
        return {}, {}

    # Index all blueprint files by __ref UUID → (entityClass UUID, fallback name).
    # Fallback name is derived from the blueprint XML filename so that pools
    # whose entityClass UUIDs CIG hasn't shipped yet (common in PTU — the
    # blueprint refs land before the entity definitions in some patches,
    # e.g. 4.8 fuel-nozzle blueprints reference UUIDs that aren't __ref'd
    # anywhere in the extracted cache) can still produce a readable name
    # for the POTENTIAL BLUEPRINTS block. Without the fallback the entire
    # pool was silently dropped, the contract-gen scan saw "pool not in
    # blueprint_pools dict", and the mission's [BP?] tag never fired.
    entity_names_by_filename = entity_names_by_filename or {}
    bp_entity: dict[str, tuple[str, str, str]] = {}
    for xml_file in bp_dir.rglob("*.xml"):
        try:
            root = ET.parse(xml_file).getroot()
            if not _is_record_type(root, "CraftingBlueprintRecord"):
                continue
            ref = root.get("__ref", "")
            if not ref:
                continue
            entity_class = ""
            for elem in root.iter():
                if _poly_type(elem) == "CraftingProcess_Creation":
                    entity_class = elem.get("entityClass", "")
                    break
            stem_key = _record_stem(root, xml_file).lower()
            bp_entity[ref] = (
                entity_class,
                stem_key,
                _name_from_blueprint_filename(Path(_record_stem(root, xml_file) + ".xml")),
            )
        except ET.ParseError:
            continue

    entity_name_tags = entity_name_tags or {}

    # Build pool UUID → item names and UUID → filename stem
    pool_items: dict[str, list[str]] = {}
    pool_names: dict[str, str] = {}
    for xml_file in pool_dir.rglob("*.xml"):
        try:
            root = ET.parse(xml_file).getroot()
            if not _is_record_type(root, "BlueprintPoolRecord"):
                continue
            pool_uuid = root.get("__ref", "")
            if not pool_uuid:
                continue
            # Derive the stem without the bp_rewards_ / bp_ prefix so
            # _pool_rank_label can parse RankN/RankNtoM tokens from it.
            raw_stem = _record_stem(root, xml_file)
            for pfx in ("bp_rewards_", "bp_"):
                if raw_stem.startswith(pfx):
                    raw_stem = raw_stem[len(pfx) :]
                    break
            names = []
            for elem in root.iter("BlueprintReward"):
                bp_ref = elem.get("blueprintRecord", "")
                if bp_ref and bp_ref in bp_entity:
                    entity_ref, stem_key, fallback_name = bp_entity[bp_ref]
                    if entity_ref in entity_names:
                        # Tier 1 — UUID match via entityClass attribute.
                        # Strip CIG-baked size prefix then optionally annotate.
                        name = _strip_cig_size_prefix(entity_names[entity_ref])
                        tag = entity_name_tags.get(entity_ref)
                        if tag:
                            name = f"{name} {tag}"
                    elif stem_key in entity_names_by_filename:
                        # Tier 2 — filename stem match. Handles cases where
                        # CIG ships a blueprint XML whose entityClass UUID
                        # isn't in entity_names (e.g. late-arriving entity
                        # defs in PTU), but whose XML stem is already
                        # indexed by build_scitem_lookups. More reliable
                        # than the filename-derived title fallback below
                        # because this still uses the real localised name.
                        name = _strip_cig_size_prefix(entity_names_by_filename[stem_key])
                    else:
                        # Tier 3 — filename-derived fallback (title-cased
                        # stem). Least accurate but ensures the pool still
                        # resolves to *something* readable rather than being
                        # silently dropped.
                        name = fallback_name
                    if name and name not in names:
                        names.append(name)
            if names:
                pool_items[pool_uuid] = sorted(names)
                pool_names[pool_uuid] = raw_stem
        except ET.ParseError:
            continue

    logger.info(f"Blueprint pool lookup: {len(pool_items)} pools with items")
    return pool_items, pool_names


def _build_template_lookup(
    templates_dir: Path,
) -> tuple[dict[str, tuple[str, str]], dict[str, dict[str, ET.Element]]]:
    """Build mappings of contract template UUID → (title_loc_key, desc_loc_key) and → MissionProperties.

    Some contracts don't have inline ContractStringParam elements and instead
    inherit title/description from their template via LocID elements.
    """
    lookup: dict[str, tuple[str, str]] = {}
    template_properties: dict[str, dict[str, ET.Element]] = {}
    if not templates_dir.exists():
        return lookup, template_properties

    for xml_file in templates_dir.rglob("*.xml"):
        try:
            root = ET.parse(xml_file).getroot()
            ref = root.get("__ref", "")
            if not ref:
                continue
            properties = {prop.get("missionVariableName", ""): prop for prop in root.iter("MissionProperty")}
            if properties:
                template_properties[ref] = properties
            title_key = ""
            desc_key = ""
            for lid in root.findall(".//LocID"):
                val = lid.get("value", "")
                if not val or not val.startswith("@") or "LOC_EMPTY" in val or "UNINITIALIZED" in val:
                    continue
                key = val.lstrip("@")
                normalized_key = key.lower()
                if ("_title" in normalized_key or normalized_key.endswith("missiontitle")) and not title_key:
                    title_key = key
                elif ("_desc" in normalized_key or normalized_key.endswith("missiondesc")) and not desc_key:
                    desc_key = key
            if title_key:
                lookup[ref] = (title_key, desc_key)
        except ET.ParseError:
            continue

    logger.info(f"Contract template lookup: {len(lookup)} templates with titles")
    return lookup, template_properties


_KNOWN_MISSION_SYSTEMS = frozenset({"Stanton", "Pyro", "Nyx", "Desert", "ArcCorp", "Crusader"})


def _variant_label_short(debug_name: str) -> str:
    """Extract a short, human-readable variant label from a contract debugName.

    Strips common family prefixes (Bounty Hunters Guild career / bounties /
    elimination) so the region or distinguishing token becomes the label:
      BountyHuntersGuild_Bounties_Nyx_Career     → Nyx
      BountyHuntersGuild_Bounty_Stanton_Easy     → Stanton
      BountyHuntersGuild_PAF_EliminateSpecific   → PAF
      BountyHuntersGuild_FPS_Nyx                 → FPS
    Falls back to the final underscore-separated token when no known family
    prefix matches, preserving the previous behavior for unfamiliar contracts.
    """
    if not debug_name:
        return ""
    for prefix in (
        "BountyHuntersGuild_Bounties_",
        "BountyHuntersGuild_Bounty_",
        "BountyHuntersGuild_",
    ):
        if debug_name.startswith(prefix):
            tail = debug_name[len(prefix) :]
            return tail.split("_", 1)[0]
    return debug_name.rsplit("_", 1)[-1]


def _build_mission_requirement_lookups(
    contractgen_dir: Path,
    records_dir: Path,
    loc: dict[str, str],
) -> tuple[dict[str, str], dict[str, str]]:
    if not loc:
        return {}, {}

    completion_titles: dict[str, set[str]] = {}
    for xml_file in contractgen_dir.rglob("*.xml"):
        try:
            root = ET.parse(xml_file).getroot()
        except ET.ParseError:
            continue
        for contract in root.iter():
            if contract.tag not in {"CareerContract", "Contract"}:
                continue
            title_param = contract.find(".//ContractStringParam[@param='Title']")
            title_key = title_param.get("value", "").lstrip("@") if title_param is not None else ""
            if not title_key:
                continue
            for result in contract.findall(".//ContractResult_CompletionTag"):
                tag = result.get("tag", "")
                if tag:
                    completion_titles.setdefault(tag, set()).add(title_key)

    completion_names = {
        tag: loc[next(iter(title_keys))]
        for tag, title_keys in completion_titles.items()
        if len(title_keys) == 1 and loc.get(next(iter(title_keys)))
    }

    standing_names: dict[str, str] = {}
    standings_dir = records_dir / "reputation" / "standings"
    if standings_dir.exists():
        for xml_file in standings_dir.rglob("*.xml"):
            try:
                root = ET.parse(xml_file).getroot()
            except ET.ParseError:
                continue
            standing_ref = root.get("__ref", "")
            display_key = root.get("displayName", "").lstrip("@")
            if standing_ref and display_key and loc.get(display_key):
                standing_names[standing_ref] = loc[display_key]

    return standing_names, completion_names


def _contract_mission_nested_requirements(
    handler: ET.Element,
    contract: ET.Element,
    description_key: str,
) -> list[tuple[str, str, str, str, tuple[str, ...]]]:
    variants = []

    def prerequisite_tags(element: ET.Element) -> tuple[str, ...]:
        tags = []

        def visit(node: ET.Element) -> None:
            for child in node:
                if child.tag in {"Contract", "CareerContract", "SubContract", "subContracts"}:
                    continue
                if child.tag == "ContractPrerequisite_CompletedContractTags":
                    for reference in child.findall("./requiredCompletedContractTags/tags/Reference"):
                        tag = (reference.text or reference.get("value") or reference.get("ref") or "").strip()
                        if tag and tag not in tags:
                            tags.append(tag)
                else:
                    visit(child)

        visit(element)
        return tuple(tags)

    def collect(
        element: ET.Element,
        inherited_description: str,
        minimum_standing: str,
        maximum_standing: str,
        inherited_tags: tuple[str, ...],
        labels: tuple[str, ...],
        nested: bool,
    ) -> None:
        effective_description = _contract_description_override(element) or inherited_description
        minimum = element.get("minStanding", minimum_standing)
        maximum = element.get("maxStanding", maximum_standing)
        tags = inherited_tags + tuple(tag for tag in prerequisite_tags(element) if tag not in inherited_tags)
        subcontracts = element.findall("./subContracts/SubContract")
        if subcontracts:
            for subcontract in subcontracts:
                name = subcontract.get("debugName", "")
                collect(
                    subcontract,
                    effective_description,
                    minimum,
                    maximum,
                    tags,
                    labels + ((name,) if name else ()),
                    True,
                )
        elif nested and effective_description:
            label = " / ".join(dict.fromkeys(labels)) or "Contract variant"
            variants.append((effective_description, label, minimum, maximum, tags))

    handler_minimum = handler.get("minStanding", "")
    handler_maximum = handler.get("maxStanding", "")
    handler_tags = prerequisite_tags(handler)
    labels = tuple(name for name in (handler.get("debugName", ""), contract.get("debugName", "")) if name)
    collect(contract, description_key, handler_minimum, handler_maximum, handler_tags, labels, False)
    return variants


def scan_contract_generators(
    contractgen_dir: Path,
    reputation_lookup: dict[str, int] | None = None,
    blueprint_pools: dict[str, list[str]] | None = None,
    entity_names: dict[str, str] | None = None,
    pool_names: dict[str, str] | None = None,
    *,
    temporary_blueprints: dict | None = None,
    vehicle_rentals: dict | None = None,
    mission_cooldowns: dict[str, dict[str, set[str | None]]] | None = None,
    mission_locations: dict[str, list[tuple[str, tuple[str, ...]]]] | None = None,
    mission_combat_encounters: dict[str, list[tuple[str, tuple[str, ...]]]] | None = None,
    mission_destinations: dict[str, list[tuple[str, tuple[str, ...]]]] | None = None,
    loc: dict[str, str] | None = None,
    mission_requirements: dict[str, list[tuple[str, str, str | None, str | None, bool, bool, tuple[str, ...]]]]
    | None = None,
    mission_nested_requirements: dict[str, list[tuple[str, str, str | None, str | None, bool, bool, tuple[str, ...]]]]
    | None = None,
):
    """Scan contract generator XMLs for mission variants with different systems.

    Returns tuple of:
        - missions: dict mapping title_key → [(system_name, success_xp, failure_xp, desc_key, flags, spawn_counts, difficulty, has_bp, bp_chance, bp_variant), ...]
        - mission_blueprints: dict title_key → dict system_name → dict pool_label → list of craftable item display names.
          The pool_label dimension preserves rank-tier sub-grouping derived from the
          pool filename (e.g. Rank 0–1 / Rank 2–3 / Rank 4 from Shubin progression
          pools). Empty string label is used for pools whose names don’t encode a
          rank — those render with the original system-only header.
          Multiple system entries indicate per-region pools (e.g. Stanton vs Pyro
          Shubin HandMining); multiple label entries within a system indicate
          rank-tiered pools the same contract pulls from at different ranks.
        - mission_bp_chance: dict mapping title_key → float
        - mission_items: dict mapping title_key → list of reward item display names
    Sorted by system name for consistent output.
    """
    if not contractgen_dir.exists():
        return {}, {}, {}, {}

    reputation_lookup = reputation_lookup or {}
    blueprint_pools = blueprint_pools or {}
    entity_names = entity_names or {}
    pool_names = pool_names or {}
    loc = loc or {}
    records_dir = contractgen_dir.parent.parent
    locality_lookup = _build_mission_locality_lookup(records_dir, loc) if mission_locations is not None else {}
    tag_names = (
        _build_mission_tag_lookup(records_dir)
        if mission_combat_encounters is not None or mission_destinations is not None
        else {}
    )
    location_name_lookup = (
        _build_mission_location_name_lookup(records_dir, loc) if mission_destinations is not None else {}
    )
    standing_names, completion_names = _build_mission_requirement_lookups(
        contractgen_dir,
        records_dir,
        loc,
    )
    # Variant tuple: (system_name, success_xp, failure_xp, desc_key, flags, spawn_counts, difficulty, has_bp, bp_chance, bp_variant)
    missions: dict[str, list[tuple[str, int, int, str, list[str], SpawnCounts, str, bool, float, str]]] = {}
    # Per-system, per-pool-label item lists. The extra label dimension keeps
    # items from different rank-tier pools separate inside one system so the
    # renderer can label each tier (e.g. "[Stanton, Rank 0-1]").
    mission_blueprints: dict[str, dict[str, dict[str, list[str]]]] = {}
    mission_bp_chance: dict[str, float] = {}
    mission_items: dict[str, list[str]] = {}

    # Build template lookup for contracts that inherit title/desc from templates
    templates_dir = contractgen_dir.parent / "contracttemplates"
    template_lookup, template_properties = _build_template_lookup(templates_dir)

    known_systems = _KNOWN_MISSION_SYSTEMS
    # Intra-system region markers used by Headhunters / CFP / etc.
    # to partition contracts within a single system (different pools
    # per region). Matches ``RegionA``, ``RegionB1``, etc.
    _region_token_re = re.compile(r"^Region[A-Z][0-9]*$")

    def _extract_system(name: str, fallback: str) -> str:
        """Pick system token(s) from *name*, else *fallback*.

        Splits on both ``_`` and ``/`` to handle dual-system contract
        debugNames like ``Shubin_RG_Discovery_ShipMining_Nyx/Stanton_Stileron``
        (tokens = ..., ``Nyx/Stanton``, ...). When an intra-system
        ``Region<X>`` token follows the system, append it so pools
        that differ within a single system (e.g. Pyro RegionA vs
        RegionC Headhunters contracts) get separate labels.
        """
        if not name:
            return fallback
        sys_token = None
        region_token = None
        for token in name.split("_"):
            sub = token.split("/")
            if sub and all(s in known_systems for s in sub):
                sys_token = token
                region_token = None  # reset — a later system wins
            elif sys_token and _region_token_re.match(token):
                region_token = token
        if sys_token is None:
            return fallback
        return f"{sys_token} {region_token}" if region_token else sys_token

    def _contract_system(handler: ET.Element, contract: ET.Element) -> str | None:
        systems: set[str] = set()
        property_paths = (
            (handler, "./contractParams/propertyOverrides/MissionProperty"),
            (contract, "./paramOverrides/propertyOverrides/MissionProperty"),
        )
        for owner, property_path in property_paths:
            for prop in owner.findall(property_path):
                if prop.get("extendedTextToken") != "System" and prop.get("missionVariableName") != "System":
                    continue
                values = [
                    option.get("value", "").strip()
                    for option in prop.findall(".//MissionPropertyValueOption_StringHash")
                ]
                values.extend(
                    value.get("value", "").strip() for value in prop.findall(".//MissionPropertyValue_StringHash")
                )
                systems.update(value for value in values if value in known_systems)
        return next(iter(systems)) if len(systems) == 1 else None

    try:
        for xml_file in contractgen_dir.rglob("*.xml"):
            try:
                root = ET.parse(xml_file).getroot()
            except ET.ParseError:
                continue

            # Process handlers whose children use a supported contract shape.
            handler_configs = [
                (".//ContractGeneratorHandler_Career", ".//CareerContract"),
                (".//ContractGeneratorHandler_Career", ".//introContracts/Contract"),
                (".//ContractGeneratorHandler_List", ".//Contract"),
                (".//ContractGeneratorHandler_LinearSeries", ".//contracts/Contract"),
                (".//ContractGeneratorHandler_PVPBountyDef", ".//PVPBountyContract/Contract"),
                (".//ContractGeneratorHandler_TutorialSeriesDef", ".//contracts/Contract"),
            ]

            for handler_xpath, contract_xpath in handler_configs:
                for handler in root.findall(handler_xpath):
                    debug_name = handler.get("debugName", "")

                    handler_system_name = _extract_system(debug_name, debug_name or "Unknown")

                    # Extract handler-level flags from defaultAvailability
                    handler_flags = []
                    da = handler.find(".//defaultAvailability")
                    if da is not None:
                        if da.get("onceOnly") == "1":
                            handler_flags.append("Unique")
                    # Chain detection: has prerequisite completed contract tags
                    has_chain_prereqs = len(handler.findall(".//ContractPrerequisite_CompletedContractTags")) > 0
                    if has_chain_prereqs:
                        handler_flags.append("Chain")

                    contracts = handler.findall(contract_xpath)

                    for contract in contracts:
                        try:
                            # Prefer the contract's own debugName when picking
                            # a system token — one handler can host contracts
                            # for multiple systems (Shubin Rank0 has Stanton &
                            # Pyro Intro siblings) and the handler name carries
                            # rank info, not region.
                            contract_name = contract.get("debugName", "")
                            system_name = _contract_system(handler, contract) or _extract_system(
                                contract_name, handler_system_name
                            )
                            # Extract title and description keys
                            title_param = contract.find(".//ContractStringParam[@param='Title']")
                            desc_param = contract.find(".//ContractStringParam[@param='Description']")

                            title_key = ""
                            desc_key = ""

                            if title_param is not None:
                                title_key = title_param.get("value", "").lstrip("@")
                            if desc_param is not None:
                                desc_key = desc_param.get("value", "").lstrip("@")

                            handler_string_params = handler.findall(
                                "./contractParams/stringParamOverrides/ContractStringParam"
                            )
                            if not title_key:
                                title_key = next(
                                    (
                                        param.get("value", "").lstrip("@")
                                        for param in handler_string_params
                                        if param.get("param") == "Title"
                                    ),
                                    "",
                                )
                            if not desc_key:
                                desc_key = next(
                                    (
                                        param.get("value", "").lstrip("@")
                                        for param in handler_string_params
                                        if param.get("param") == "Description"
                                    ),
                                    "",
                                )

                            # Resolve either key from the contract template when
                            # the inline ContractStringParam is missing. The
                            # previous version only triggered this fallback when
                            # *title* was missing — so a contract with a title
                            # but no desc_param silently dropped its description
                            # path, and its title_key never appeared in
                            # unique_desc_keys. That meant no BP / stats block
                            # ever got written for that mission's desc (e.g.
                            # Jorrit Dossier P2M4 "Updated Power Usage Data" in
                            # 4.7.177's output).
                            if not title_key or not desc_key:
                                tmpl_uuid = contract.get("template", "")
                                if tmpl_uuid and tmpl_uuid in template_lookup:
                                    tmpl_title, tmpl_desc = template_lookup[tmpl_uuid]
                                    if not title_key:
                                        title_key = tmpl_title
                                    if not desc_key:
                                        desc_key = tmpl_desc

                            # Reject CIG's system-sentinel loc-keys — a few
                            # contracts (e.g. citizensforprosperity_destroyitems,
                            # thecollector) have ``Title`` or ``Description``
                            # set to ``@LOC_UNINITIALIZED`` / ``@LOC_EMPTY`` /
                            # ``@LOC_PLACEHOLDER``. These resolve at runtime
                            # to literal strings like ``<= UNINITIALIZED =>``
                            # that the game renders anywhere a reference fails
                            # to bind. If we let them enter ``missions`` /
                            # ``mission_blueprints``, the augmentation
                            # machinery writes the full POTENTIAL BLUEPRINTS
                            # / ITEM REWARDS / MISSION DETAILS block into
                            # the sentinel itself, corrupting *every* UI
                            # surface in-game that falls back to that
                            # sentinel (most visibly, the Primary Objectives
                            # panel for hauling contracts whose item entity
                            # class has no loc-name).
                            if title_key in _SENTINEL_LOC_KEYS:
                                title_key = ""
                            if desc_key in _SENTINEL_LOC_KEYS:
                                desc_key = ""

                            if mission_cooldowns is not None and desc_key:
                                for variant_desc_key, availability in _contract_mission_cooldown_variants(
                                    contract,
                                    da,
                                    desc_key,
                                ):
                                    for target_desc_key in dict.fromkeys((desc_key, variant_desc_key)):
                                        if target_desc_key:
                                            _record_mission_cooldowns(
                                                mission_cooldowns,
                                                target_desc_key,
                                                availability,
                                            )
                            if mission_locations is not None and desc_key:
                                for variant_desc_key, label, names in _contract_mission_locality_variants(
                                    contract,
                                    da,
                                    debug_name,
                                    locality_lookup,
                                    desc_key,
                                ):
                                    for target_desc_key in dict.fromkeys((desc_key, variant_desc_key)):
                                        if target_desc_key:
                                            mission_locations.setdefault(target_desc_key, []).append((label, names))
                            if mission_nested_requirements is not None and desc_key:
                                for (
                                    variant_desc_key,
                                    label,
                                    minimum_ref,
                                    maximum_ref,
                                    prerequisite_tags,
                                ) in _contract_mission_nested_requirements(handler, contract, desc_key):
                                    named_prerequisites = tuple(
                                        dict.fromkeys(
                                            completion_names[tag]
                                            for tag in prerequisite_tags
                                            if tag in completion_names
                                        )
                                    )
                                    requirement = (
                                        system_name,
                                        label,
                                        standing_names.get(minimum_ref),
                                        standing_names.get(maximum_ref),
                                        bool(minimum_ref),
                                        bool(maximum_ref),
                                        named_prerequisites,
                                    )
                                    for target_desc_key in dict.fromkeys((desc_key, variant_desc_key)):
                                        nested_requirements = mission_nested_requirements.setdefault(
                                            target_desc_key, []
                                        )
                                        if requirement not in nested_requirements:
                                            nested_requirements.append(requirement)
                            property_branches = _mission_property_branches(handler, contract, desc_key)
                            spawn_property_branches = _mission_property_branches(
                                handler, contract, desc_key, template_properties
                            )
                            if desc_key and (mission_combat_encounters is not None or mission_destinations is not None):
                                for (variant_desc_key, branch_label, properties), (_, _, spawn_properties) in zip(
                                    property_branches, spawn_property_branches, strict=True
                                ):
                                    if not variant_desc_key:
                                        continue
                                    target_desc_keys = dict.fromkeys((desc_key, variant_desc_key))
                                    if mission_combat_encounters is not None:
                                        encounter_lines = _mission_spawn_group_lines(spawn_properties, tag_names)
                                        if encounter_lines:
                                            for target_desc_key in target_desc_keys:
                                                mission_combat_encounters.setdefault(target_desc_key, []).append(
                                                    (branch_label, encounter_lines)
                                                )
                                    if mission_destinations is not None:
                                        destination_lines = _mission_destination_lines(
                                            properties,
                                            tag_names,
                                            location_name_lookup,
                                        )
                                        if destination_lines:
                                            for target_desc_key in target_desc_keys:
                                                mission_destinations.setdefault(target_desc_key, []).append(
                                                    (branch_label, destination_lines)
                                                )

                            if not title_key:
                                continue

                            # Extract blueprint pool UUID and drop chance if present.
                            # Record the pool under the variant's system_name
                            # so the main loop can emit per-region sub-sections
                            # when a title_key spans multiple systems with
                            # distinct pools (e.g. Shubin FPSMine Stanton vs
                            # Pyro Intro both use
                            # Shubin_Industrial_HandMining_Intro_Local_Desc_001
                            # but award different pools).
                            contract_has_bp = False
                            contract_bp_chance = 0.0
                            contract_bp_variant = contract.get("debugName", "")
                            for bp_elem in contract.iter("BlueprintRewards"):
                                pool_uuid = bp_elem.get("blueprintPool", "")
                                if pool_uuid and pool_uuid != NULL_UUID and pool_uuid in blueprint_pools:
                                    contract_has_bp = True
                                    pool_items = blueprint_pools[pool_uuid]
                                    # Derive the rank-tier label from the pool's
                                    # filename. Pools without a rank token (most
                                    # one-off pools, plus region-based pools whose
                                    # geographic label is already covered by the
                                    # system_name dimension) produce empty string,
                                    # which keeps their sub-section header at the
                                    # bare [system_name] shape.
                                    pool_label = _pool_rank_label(pool_names.get(pool_uuid, ""))
                                    per_system = mission_blueprints.setdefault(title_key, {})
                                    per_label = per_system.setdefault(system_name, {})
                                    existing_items = per_label.setdefault(pool_label, [])
                                    for item in pool_items:
                                        if item not in existing_items:
                                            existing_items.append(item)
                                    try:
                                        contract_bp_chance = float(bp_elem.get("chance", "1"))
                                    except (ValueError, TypeError):
                                        contract_bp_chance = 1.0
                                    if title_key not in mission_bp_chance:
                                        mission_bp_chance[title_key] = contract_bp_chance

                            if temporary_blueprints is not None:
                                for modifier in contract.findall(
                                    "./paramOverrides/modifierOverrides/MissionModifier_TemporaryBlueprint"
                                ):
                                    if modifier.get("enabled") != "1":
                                        continue
                                    pool_uuid = modifier.get("blueprintPool", "")
                                    pool_items = blueprint_pools.get(pool_uuid, [])
                                    if not pool_items:
                                        logger.warning(
                                            "Unresolved temporary blueprint pool for %s: %s", title_key, pool_uuid
                                        )
                                        continue
                                    pool_label = _pool_rank_label(pool_names.get(pool_uuid, ""))
                                    existing_items = (
                                        temporary_blueprints.setdefault(title_key, {})
                                        .setdefault(desc_key, {})
                                        .setdefault(system_name, {})
                                        .setdefault(pool_label, [])
                                    )
                                    for item in pool_items:
                                        if item not in existing_items:
                                            existing_items.append(item)

                            if vehicle_rentals is not None:
                                for rental in contract.findall(
                                    "./contractResults/contractResults/ContractResult_VehicleRental"
                                ):
                                    success = rental.find("./missionResults/Bool")
                                    if success is None or success.get("value") != "1":
                                        continue
                                    vehicle_ref = rental.get("vehicleEntityClass", "")
                                    name = entity_names.get(vehicle_ref)
                                    if not name:
                                        logger.warning("Unresolved vehicle rental for %s: %s", title_key, vehicle_ref)
                                        continue
                                    duration = ""
                                    try:
                                        minutes = float(rental.get("durationMinutes", ""))
                                        if math.isfinite(minutes) and minutes > 0:
                                            hours = minutes / MINUTES_PER_HOUR
                                            duration = f" ({hours:g} {'hour' if hours == 1 else 'hours'})"
                                    except (ValueError, TypeError):
                                        pass
                                    rental_names = (
                                        vehicle_rentals.setdefault(title_key, {})
                                        .setdefault(desc_key, {})
                                        .setdefault(system_name, [])
                                    )
                                    rental_name = name + duration
                                    if rental_name not in rental_names:
                                        rental_names.append(rental_name)

                            # Extract item rewards
                            if entity_names:
                                item_names = []
                                for item_elem in contract.findall(".//ContractResult_Item"):
                                    ec = item_elem.get("entityClass", "")
                                    if ec and ec != NULL_UUID and ec in entity_names:
                                        name = entity_names[ec]
                                        if name not in item_names:
                                            item_names.append(name)
                                for weighted_elem in contract.findall(".//ItemAwardEntityClass"):
                                    ec = weighted_elem.get("entityClass", "")
                                    if ec and ec != NULL_UUID and ec in entity_names:
                                        name = entity_names[ec]
                                        if name not in item_names:
                                            item_names.append(name)
                                if item_names and title_key not in mission_items:
                                    mission_items[title_key] = item_names

                            # Extract XP from ContractResult_LegacyReputation blocks
                            # First block with positive XP = success, first with negative = failure
                            legacy_reps = contract.findall(".//ContractResult_LegacyReputation")
                            success_xp = 0
                            failure_xp = 0

                            for legacy_rep in legacy_reps:
                                rep_amount = legacy_rep.find("contractResultReputationAmounts")
                                if rep_amount is not None:
                                    reward_uuid = rep_amount.get("reward")
                                    if reward_uuid and reward_uuid in reputation_lookup:
                                        val = reputation_lookup[reward_uuid]
                                        if val > 0 and success_xp == 0:
                                            success_xp = val
                                        elif val < 0 and failure_xp == 0:
                                            failure_xp = val

                            # Fallback: some contracts (e.g. CleanAir bulk hauls)
                            # use ContractResult_ScenarioProgress with a flat
                            # PointsToAward attribute instead of LegacyReputation.
                            # First missionResults Bool="1" marks it as the
                            # success-outcome reward.
                            if success_xp == 0:
                                for sp in contract.findall(".//ContractResult_ScenarioProgress"):
                                    points = sp.get("PointsToAward", "")
                                    if not points:
                                        continue
                                    first_result = sp.find("./missionResults/Bool")
                                    if first_result is None or first_result.get("value") != "1":
                                        continue
                                    try:
                                        val = int(float(points))
                                    except (ValueError, TypeError):
                                        continue
                                    if val > 0:
                                        success_xp = val
                                        break

                            # Extract per-contract flags (starter = no minStanding requirement)
                            contract_flags = list(handler_flags)  # inherit handler flags
                            min_standing = contract.get("minStanding", "")
                            max_standing = contract.get("maxStanding", "")
                            # A contract with no standing requirement at handler intro level is a starter
                            # (detected by debugName containing "Intro" or being first in a career chain)
                            contract_debug = contract.get("debugName", "")
                            if "Intro" in contract_debug or "intro" in contract_debug:
                                if "Starter" not in contract_flags:
                                    contract_flags.append("Starter")

                            # Count spawns from each branch's effective properties so
                            # sibling contracts in the same handler don't leak in.
                            spawn_counts = SpawnCounts.spanning(
                                sum((_extract_spawn_counts(prop) for prop in properties), SpawnCounts())
                                for _, _, properties in spawn_property_branches
                            )

                            # Extract per-contract difficulty
                            contract_difficulty = _extract_difficulty(contract)

                            # Add all missions (not just those with XP/blueprint data)
                            if title_key not in missions:
                                missions[title_key] = []
                            missions[title_key].append(
                                (
                                    system_name,
                                    success_xp,
                                    failure_xp,
                                    desc_key,
                                    contract_flags,
                                    spawn_counts,
                                    contract_difficulty,
                                    contract_has_bp,
                                    contract_bp_chance,
                                    contract_bp_variant,
                                )
                            )
                            if mission_requirements is not None:
                                prerequisites = []
                                for ref in contract.findall(
                                    ".//ContractPrerequisite_CompletedContractTags/"
                                    "requiredCompletedContractTags/tags/Reference"
                                ):
                                    tag = (ref.text or ref.get("value") or ref.get("ref") or "").strip()
                                    name = completion_names.get(tag)
                                    if name and name not in prerequisites:
                                        prerequisites.append(name)
                                mission_requirements.setdefault(title_key, []).append(
                                    (
                                        system_name,
                                        contract_debug,
                                        standing_names.get(min_standing),
                                        standing_names.get(max_standing),
                                        bool(min_standing),
                                        bool(max_standing),
                                        tuple(prerequisites),
                                    )
                                )
                        except Exception:
                            pass

        # Sort variants by system name for consistent output (Stanton first, then others alphabetically)
        for title_key in missions:
            missions[title_key].sort(key=lambda v: (v[0] != "Stanton", v[0]))
            if mission_requirements is not None and title_key in mission_requirements:
                mission_requirements[title_key].sort(key=lambda v: (v[0] != "Stanton", v[0]))

    except Exception as e:
        logger.warning(f"Error scanning contract generators: {e}")

    logger.info(
        f"Contract generators: {len(missions)} missions, {len(mission_blueprints)} with blueprints, {len(mission_items)} with items"
    )
    return missions, mission_blueprints, mission_bp_chance, mission_items


def _resolve_resource_uuids(bp_dir: Path) -> set[str]:
    """Collect all CraftingCost_Resource UUIDs referenced in blueprint XMLs."""
    uuids: set[str] = set()
    if not bp_dir.exists():
        return uuids
    for xml_file in bp_dir.rglob("*.xml"):
        try:
            root = ET.parse(xml_file).getroot()
            if not _is_record_type(root, "CraftingBlueprintRecord"):
                continue
            for elem in root.iter():
                if _poly_type(elem) == "CraftingCost_Resource":
                    r = elem.get("resource", "")
                    if r and r != "00000000-0000-0000-0000-000000000000":
                        uuids.add(r)
        except ET.ParseError:
            pass
    return uuids


def _normalize_commodity_name(raw: str) -> str:
    """Strip ore_/raw-style prefixes and suffixes to get the canonical commodity stem.

    CIG has multiple carryable variants per commodity — refined (``commodity_metal_iron``),
    raw ore (``commodity_metal_ore_iron`` or ``commodity_mineral_hephaestanite_raw``),
    processed, etc. — and the regex used to extract the stem sometimes captures the
    variant prefix/suffix. Normalize everything back to the commodity root so the
    downstream loc-key lookup finds a match.
    """
    n = raw.lower()
    for prefix in ("ore_", "raw_", "processed_", "refined_"):
        if n.startswith(prefix):
            n = n[len(prefix) :]
    for suffix in ("_ore", "_raw", "_processed", "_refined"):
        if n.endswith(suffix):
            n = n[: -len(suffix)]
    return n


def _build_uuid_to_commodity(uuids: set[str], carryables_dir: Path) -> dict[str, str]:
    """Map resource UUIDs to commodity internal names by scanning carryable entity files."""
    uuid_names: dict[str, str] = {}
    if not carryables_dir.exists() or not uuids:
        return uuid_names
    for xml_file in carryables_dir.rglob("*.xml"):
        try:
            content = xml_file.read_text(encoding="utf-8", errors="ignore")
            matched_uuids = [u for u in uuids if u in content]
            if not matched_uuids:
                continue
            root = ET.fromstring(content)
            if not _is_entity_record(root):
                continue
            fname = _record_stem(root, xml_file)
            m = re.search(r"commodity_(?:metal|mineral|minerals|nonmetal|gas)_(\w+?)(?:_[a-d])?$", fname)
            if m:
                commodity = _normalize_commodity_name(m.group(1))
                for uid in matched_uuids:
                    uuid_names[uid] = commodity
        except Exception:
            pass
    return uuid_names


def _discover_commodity_loc_pairs(internal_name: str, loc: dict[str, str]) -> list[tuple[str, str]]:
    """Find every (name_key, desc_key) pair in *loc* for a given commodity stem.

    Scans loc case-insensitively for ``items_commodities_<name>*`` keys and pairs
    each name-style key (refined, _ore, _raw, etc.) with its matching desc key.
    CIG's loc typos mean descs may end in either ``_desc`` or ``_des`` — both are
    accepted. Returning every matching variant means a refined and a raw form
    both get the [CF] tag + BLUEPRINT DATA block.
    """
    # CIG loc data has occasional commodity spelling drift. Keep known aliases
    # here so blueprint-derived stems still map to their loc keys.
    loc_stems = [internal_name.lower()]
    loc_aliases: dict[str, tuple[str, ...]] = {
        "quantanium": ("quantainium",),
    }
    loc_stems.extend(loc_aliases.get(loc_stems[0], ()))

    pairs: list[tuple[str, str]] = []
    for stem in loc_stems:
        prefix = f"items_commodities_{stem}"
        name_keys: list[str] = []
        desc_by_base: dict[str, str] = {}  # lowercase name stem -> actual desc key

        for key in loc:
            klow = key.lower()
            if not klow.startswith(prefix):
                continue
            if klow.endswith("_desc"):
                desc_by_base[klow[:-5]] = key
            elif klow.endswith("_des"):
                desc_by_base.setdefault(klow[:-4], key)
            else:
                name_keys.append(key)

        for name_key in name_keys:
            desc_key = desc_by_base.get(name_key.lower())
            if desc_key:
                pairs.append((name_key, desc_key))

        if pairs:
            return pairs

    return pairs


def _condense_crafted_items(items_list: list[tuple[str, str]]) -> list[str]:
    """Condense crafted items into readable summary lines, grouped by blueprint category."""
    from collections import defaultdict

    by_cat: dict[str, list[str]] = defaultdict(list)
    for cat, name in items_list:
        by_cat[cat].append(name)
    lines = []
    for cat in sorted(by_cat.keys()):
        names = sorted(set(by_cat[cat]))
        parts = cat.split("/")
        if "ammo" in cat:
            ammo_type = parts[-1].title() if len(parts) > 2 else "Ammo"
            lines.append(f"{ammo_type} Ammo")
            continue
        if "weapons" in cat:
            base_names = set()
            for n in names:
                clean = re.sub(r'\s*"[^"]*"\s*', " ", n).strip()
                clean = re.sub(r"\s+", " ", clean)
                base_names.add(clean)
            if len(base_names) <= 3:
                lines.append(", ".join(sorted(base_names)))
            else:
                weapon_type = parts[-1].title()
                lines.append(f"{weapon_type}s ({len(base_names)} types)")
            continue
        if "armour" in cat:
            weight = parts[-1].title() if len(parts) > 2 else ""
            armour_type = parts[-2].title() if len(parts) > 2 else "Armour"
            set_names = set()
            for n in names:
                m2 = re.match(r"^([\w-]+(?:\s[\w-]+)?)\s+(?:Arms|Core|Legs|Helmet|Backpack|Suit|Armor)", n)
                if m2:
                    set_names.add(m2.group(1))
                else:
                    set_names.add(n.split()[0] if n else n)
            if len(set_names) <= 3:
                label = ", ".join(sorted(set_names))
            else:
                label = f"{len(set_names)} sets"
            if weight and armour_type != weight:
                lines.append(f"{label} ({weight} {armour_type})")
            else:
                lines.append(f"{label} ({armour_type})")
            continue
        lines.append(f"{cat}: {len(names)} items")
    return lines


def scan_crafting_blueprints(
    bp_dir: Path,
    carryables_dir: Path,
    entity_names: dict[str, str],
    loc: dict[str, str],
) -> tuple[dict[str, str], dict[str, str]]:
    """Scan crafting blueprints and produce commodity_crafting_stats entries.

    Returns tuple of:
        - out: dict of commodity localization key → augmented value
        - out_journal: dict of journal localization key → augmented value
    """
    import os
    from collections import defaultdict

    if not bp_dir.exists():
        logger.info("No crafting blueprints directory found")
        return {}, {}

    # Step 1: Collect resource UUIDs from blueprints
    resource_uuids = _resolve_resource_uuids(bp_dir)
    logger.info(f"Found {len(resource_uuids)} unique resource UUIDs in blueprints")

    # Step 2: Resolve UUIDs to commodity names via carryables
    uuid_names = _build_uuid_to_commodity(resource_uuids, carryables_dir)
    logger.info(f"Resolved {len(uuid_names)} resource UUIDs to commodity names")

    # Step 3: Parse blueprints to build commodity → crafted items map
    commodity_items: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for xml_file in sorted(bp_dir.rglob("*.xml")):
        try:
            root = ET.parse(xml_file).getroot()
            if not _is_record_type(root, "CraftingBlueprintRecord"):
                continue
            rel = xml_file.relative_to(bp_dir)
            category = str(rel.parent).replace(os.sep, "/")
            item_name = _record_stem(root, xml_file).replace("bp_craft_", "")
            # Try to resolve display name from entity reference
            for elem in root.iter():
                if _poly_type(elem) == "CraftingProcess_Creation":
                    entity_ref = elem.get("entityClass", "")
                    if entity_ref in entity_names:
                        item_name = entity_names[entity_ref]
                    break
            materials: set[str] = set()
            for elem in root.iter():
                if _poly_type(elem) == "CraftingCost_Resource":
                    r = elem.get("resource", "")
                    if r in uuid_names:
                        materials.add(uuid_names[r])
            for mat in materials:
                commodity_items[mat].append((category, item_name))
        except ET.ParseError:
            pass

    # Sanity-check that the localization dict actually carries commodity keys.
    # Hitting 0 here almost always means base.ini is stale (missing modern
    # commodity strings) — surfacing that in the log beats silently writing an
    # empty enhancements file.
    loc_commodity_key_count = sum(1 for k in loc if k.lower().startswith("items_commodities_"))
    logger.info(
        f"Crafting: {len(commodity_items)} commodities discovered from blueprints; "
        f"{loc_commodity_key_count} items_commodities_* keys in loc"
    )

    # Build commodity output via dynamic loc discovery — no hardcoded key map.
    # Each commodity stem (iron, hephaestanite, …) pulls every matching loc
    # variant (refined, _ore, _raw, etc.) so the freight-elevator view tags
    # every form the player might see.
    out: dict[str, str] = {}
    skipped_no_loc: list[str] = []
    for commodity in sorted(commodity_items.keys()):
        pairs = _discover_commodity_loc_pairs(commodity, loc)
        if not pairs:
            skipped_no_loc.append(commodity)
            continue
        condensed = _condense_crafted_items(commodity_items[commodity])
        bp_block = "\\n".join(f"- {line}" for line in condensed)
        enhancements_block = f"<EM3>BLUEPRINT DATA</EM3>\\n{bp_block}"

        for name_key, desc_key in pairs:
            base_name = loc.get(name_key, "")
            if base_name and name_key not in out:
                out[name_key] = f"{base_name} <EM4>[CF]</EM4>"

            base_desc = loc.get(desc_key, "")
            if base_desc and desc_key not in out:
                out[desc_key] = f"{base_desc}\\n\\n{enhancements_block}"

    if skipped_no_loc:
        logger.warning(
            f"Crafting: {len(skipped_no_loc)} commodities had no matching loc keys "
            f"(first few: {', '.join(skipped_no_loc[:8])})"
        )
    logger.info(f"Crafting: {len(out)} commodity entries augmented from {len(commodity_items)} commodities")

    # Build journal output (separate dict for independent toggling)
    out_journal: dict[str, str] = {}
    journal_title_key = "Journal_General_Mining_Compendium_Title"
    journal_content_key = "Journal_General_Mining_Compendium_Content"
    base_title = loc.get(journal_title_key, "")
    base_content = loc.get(journal_content_key, "")

    if base_title and base_content:
        out_journal[journal_title_key] = f"{base_title} <EM4>[OS]</EM4>"

        mineral_crafting: dict[str, str] = {}
        for internal_name, items in commodity_items.items():
            condensed = _condense_crafted_items(items)
            if condensed:
                mineral_crafting[internal_name] = ", ".join(condensed)

        lines = base_content.split("\\n\\n")
        augmented_lines = []
        for line in lines:
            dash_idx = line.find(" - ")
            if dash_idx > 0:
                mineral_display = line[:dash_idx].strip()
                mineral_lower = mineral_display.lower()
                if mineral_lower in mineral_crafting:
                    line = f"{line}\\n  <EM4>>> Crafting:</EM4> {mineral_crafting[mineral_lower]}"
            augmented_lines.append(line)

        out_journal[journal_content_key] = "\\n\\n".join(augmented_lines)
        logger.info(f"Journal: augmented Mining Compendium with crafting data for {len(mineral_crafting)} minerals")

    return out, out_journal


# Formatter extraction compatibility layer:
# Keep legacy symbol names in this script for callers/tests, but route
# implementation to src.utils.enhancement_formatters.
_enh_formatters._mission_loc_key = _mission_loc_key
_enh_formatters._classify_mission_engagement = _classify_mission_engagement
_enh_formatters._extract_mission_flags = _extract_mission_flags
_enh_formatters._extract_difficulty = _extract_difficulty
_enh_formatters._extract_mission_xp = _extract_mission_xp
_enh_formatters._extract_mission_reputation_track = _extract_mission_reputation_track
_enh_formatters._extract_spawn_counts = _extract_spawn_counts
_enh_formatters._extract_turret_info = _extract_turret_info
_enh_formatters._fire_rate = _fire_rate
_enh_formatters._fire_modes = _fire_modes
_enh_formatters._fire_rates_by_mode = _fire_rates_by_mode
_enh_formatters._weapon_heat_lines = _weapon_heat_lines
_enh_formatters._poly_type = _poly_type

enhancements_fps_attachment = _enh_formatters.enhancements_fps_attachment
enhancements_fps_armor = _enh_formatters.enhancements_fps_armor
enhancements_ship_fuel = _enh_formatters.enhancements_ship_fuel
enhancements_countermeasure = _enh_formatters.enhancements_countermeasure
enhancements_lifesupport = _enh_formatters.enhancements_lifesupport
enhancements_cooler = _enh_formatters.enhancements_cooler
enhancements_powerplant = _enh_formatters.enhancements_powerplant
enhancements_quantum_drive = _enh_formatters.enhancements_quantum_drive
enhancements_shield = _enh_formatters.enhancements_shield
enhancements_missile = _enh_formatters.enhancements_missile
enhancements_radar = _enh_formatters.enhancements_radar
enhancements_mission = _enh_formatters.enhancements_mission
enhancements_weapon = _enh_formatters.enhancements_weapon
enhancements_ship_dataforge = _enh_formatters.enhancements_ship_dataforge


# ── Ship enhancements (DataForge-based) ──────────────────────────────────────────────


def _extract_item_size(cls: str) -> str | None:
    """Extract size code from entity class name, e.g. 'SHLD_ASAS_S01_Shimmer_SCItem' → 'S1'."""
    m = re.search(r"_S0*(\d+)_", cls)
    return f"S{int(m.group(1))}" if m else None


def _loadout_summary(root: ET.Element) -> tuple[str, str]:
    """Parse SEntityComponentDefaultLoadoutParams and return (weapons_line, core_line).

    Only iterates TOP-LEVEL ship hardpoints (not nested sub-items inside turrets or
    mounted equipment) to avoid double-counting turret weapon slots as ship guns.

    Gun detection handles two naming conventions:
    - Avenger-style fixed slot: hardpoint_weapon_gun_class1_*  (size in port name)
    - Connie-style gimbal/fixed mount: hardpoint_weapon_* with Mount_Gimbal_S3 entity
      → size extracted from mount entity class name (Mount_Gimbal_S3 → S3)
    """
    guns: list[tuple[str, bool]] = []  # (size_str, filled)
    turrets: list[tuple[str, bool]] = []
    mracks: list[tuple[str, bool]] = []
    shields: list[str] = []  # size strings for filled slots
    powers: list[str] = []
    coolers: list[str] = []
    qd: list[str] = []

    # Only process direct children of the top-level loadout entries element
    # to avoid counting nested sub-weapon slots inside turrets/mounts
    comp = _find(root, "SEntityComponentDefaultLoadoutParams")
    if comp is None:
        return "", ""
    top_entries = comp.find(".//entries")
    if top_entries is None:
        return "", ""

    for entry in top_entries:
        if entry.tag != "SItemPortLoadoutEntryParams":
            continue
        port = entry.get("itemPortName", "").lower()
        cls = entry.get("entityClassName", "")

        if "controller" in port:
            continue

        # Size: _classN in port name (Avenger-style), or _S0N_ in entity class name
        sz = None
        m = re.search(r"_class_?(\d+)", port)
        if m:
            sz = f"S{int(m.group(1))}"
        elif cls:
            sz = _extract_item_size(cls)

        # Gimbal/fixed mount → counts as a gun slot; size from the mount entity (Mount_Gimbal_S3)
        if cls.startswith("Mount_Gimbal_") or cls.startswith("Mount_Fixed_"):
            guns.append((sz or "?", True))  # mount exists = slot is equipped
        # Avenger-style bare gun slot (may be empty)
        elif "weapon_gun" in port:
            guns.append((sz or "?", bool(cls)))
        elif "turret" in port and cls:
            turrets.append((sz or "?", bool(cls)))
        elif "missilerack" in port or "missilelauncher" in port:
            if cls:
                mracks.append((sz or "?", True))
        elif "shield_generator" in port and cls:
            shields.append(sz or "?")
        elif ("power_plant" in port or "powerplant" in port) and cls:
            powers.append(sz or "?")
        elif "cooler" in port and cls:
            coolers.append(sz or "?")
        elif "quantum_drive" in port and "fuel" not in port and cls:
            qd.append(sz or "?")

    def summarize_slots(slots: list[tuple[str, bool]]) -> str:
        counts: dict = {}
        for sz, filled in slots:
            key = (sz, filled)
            counts[key] = counts.get(key, 0) + 1
        parts = []
        for (sz, filled), cnt in sorted(counts.items()):
            suffix = "" if filled else " (empty)"
            if sz == "?":
                # Unknown size: show just count (e.g. turrets with no size info)
                parts.append(str(cnt))
            else:
                n = f"{cnt}× " if cnt > 1 else ""
                parts.append(f"{n}{sz}{suffix}")
        return "  ".join(p for p in parts if p)

    def summarize_items(sizes: list[str]) -> str:
        counts: dict = {}
        for sz in sizes:
            counts[sz] = counts.get(sz, 0) + 1
        parts = []
        for sz, cnt in sorted(counts.items()):
            n = f"{cnt}× " if cnt > 1 else ""
            parts.append(f"{n}{sz}")
        return "  ".join(parts)

    weapon_parts = []
    if guns:
        weapon_parts.append(f"Guns: {summarize_slots(guns)}")
    if turrets:
        weapon_parts.append(f"Turrets: {summarize_slots(turrets)}")
    if mracks:
        weapon_parts.append(f"MRacks: {summarize_slots(mracks)}")

    core_parts = []
    if shields:
        core_parts.append(f"Shields: {summarize_items(shields)}")
    if coolers:
        core_parts.append(f"Coolers: {summarize_items(coolers)}")
    if powers:
        core_parts.append(f"Power: {summarize_items(powers)}")
    if qd:
        core_parts.append(f"QD: {summarize_items(qd)}")

    return "  |  ".join(weapon_parts), "  |  ".join(core_parts)


_FLIGHT_CONTROLLER_PREFIX = "controller_flight_"
_FLIGHT_CONTROLLER_PORT = "hardpoint_controller_flight"


def build_controller_lookup(controller_dir: Path) -> dict[str, ET.Element]:
    """Build lookup: ship_class_lower → flight controller XML root.

    Controller files are named 'controller_flight_{ship_class}.xml'.
    Blade/variant controllers (with '_flight_' in the class suffix) are
    included so each spaceship entity can find its exact match.
    """
    lookup: dict[str, ET.Element] = {}
    if not controller_dir.exists():
        logger.warning(f"Controller dir not found: {controller_dir}")
        return lookup
    for xml_file in controller_dir.glob("*.xml"):
        try:
            root = ET.parse(xml_file).getroot()
            if not _is_entity_record(root):
                continue
            controller_class = _record_class_name(root, xml_file).lower()
            if not controller_class.startswith(_FLIGHT_CONTROLLER_PREFIX):
                controller_class = _record_stem(root, xml_file).lower()
            if not controller_class.startswith(_FLIGHT_CONTROLLER_PREFIX):
                continue
            ship_class = controller_class[len(_FLIGHT_CONTROLLER_PREFIX) :]
            lookup[ship_class.lower()] = root
        except ET.ParseError:
            pass
    return lookup


def build_armor_lookup(armor_dir: Path) -> dict[str, ET.Element]:
    """Build lookup: armor_class_lower → armor entity XML root.

    Armor files live at entities/scitem/ships/armor/*.xml and each has a root
    tag of the form 'EntityClassDefinition.ARMR_<MFR>_<ShipName>'. Ships
    reference them by entityClassName on an SItemPortLoadoutEntryParams with
    itemPortName='hardpoint_armour', so we index by the ClassName part
    lowercased for case-insensitive matching.
    """
    lookup: dict[str, ET.Element] = {}
    if not armor_dir.exists():
        return lookup
    for xml_file in armor_dir.glob("*.xml"):
        try:
            root = ET.parse(xml_file).getroot()
        except ET.ParseError:
            continue
        if not _is_entity_record(root):
            continue
        class_name = _record_class_name(root, xml_file)
        lookup[class_name.lower()] = root
    return lookup


def _armor_stats_block(armor_root: ET.Element) -> str:
    """Format a ship armor record into stat lines (Health, Dmg Mult, Deflect).

    Returns lines already joined by the escaped '\\n' that the ini output
    layer uses (same convention as the rest of enhancements_ship_dataforge).
    """
    lines: list[str] = []

    health = _attr(armor_root, "SHealthComponentParams", "Health")
    if health is not None:
        lines.append(f"Armor HP: {_fmt(health)}")

    dm = _find(armor_root, "damageMultiplier")
    if dm is not None:
        di = dm.find("DamageInfo")
        if di is not None:
            p, e, d, t = (di.get(k) for k in ("DamagePhysical", "DamageEnergy", "DamageDistortion", "DamageThermal"))
            if any(v is not None for v in (p, e, d, t)):
                lines.append(
                    f"Dmg Mult: P {_fmt(p, 'x', 2)}  |  E {_fmt(e, 'x', 2)}"
                    f"  |  D {_fmt(d, 'x', 2)}  |  T {_fmt(t, 'x', 2)}"
                )

    ad = _find(armor_root, "armorDeflection")
    if ad is not None:
        dv = ad.find("deflectionValue")
        if dv is not None:
            p, e, d, t = (dv.get(k) for k in ("DamagePhysical", "DamageEnergy", "DamageDistortion", "DamageThermal"))
            if any(v is not None for v in (p, e, d, t)):
                lines.append(f"Deflect: P {_fmt(p)}  |  E {_fmt(e)}  |  D {_fmt(d)}  |  T {_fmt(t)}")

    return "\\n".join(lines)


_enh_formatters._loadout_summary = _loadout_summary
_enh_formatters._armor_stats_block = _armor_stats_block


def scan_spaceships(
    vehicle_dirs: Path | Iterable[Path],
    controller_lookup: dict,
    loc: dict,
    armor_lookup: dict | None = None,
    missing_controllers: dict[str, dict[str, Any]] | None = None,
) -> dict[str, str]:
    """Scan DataForge spaceship and ground vehicle entities and generate stat descriptions.

    When several entities share one description key, the entity whose class
    name matches the key is preferred; otherwise the first entity in path
    order wins. An unrelated entity never supplies stats for a key that its
    own matching entity already describes.
    """
    out: dict[str, str] = {}
    matched = missed = skipped = 0
    candidates: dict[str, list[tuple[str, str]]] = {}
    dirs = (vehicle_dirs,) if isinstance(vehicle_dirs, Path) else tuple(vehicle_dirs)

    for xml_file in (xml_file for vehicle_dir in dirs for xml_file in sorted(vehicle_dir.glob("*.xml"))):
        try:
            root = ET.parse(xml_file).getroot()
        except ET.ParseError:
            continue

        stem = _record_stem(root, xml_file).lower()
        if not _is_entity_record(root) or "_pu_ai_" in stem or "_ai_template" in stem or "_unmanned_" in stem:
            skipped += 1
            continue

        # Loc key from VehicleComponentParams.vehicleDescription
        vpc = _find(root, "VehicleComponentParams")
        if vpc is None:
            skipped += 1
            continue
        desc_attr = vpc.get("vehicleDescription", "")
        if not desc_attr.startswith("@") or _is_sentinel_loc_ref(desc_attr):
            skipped += 1
            continue
        loc_key = desc_attr.lstrip("@")

        base_value = loc.get(loc_key)
        if base_value is None:
            missed += 1
            continue

        # Match ship class to flight controller
        ship_class = _record_class_name(root, xml_file).lower()
        controller_root = controller_lookup.get(ship_class)
        dangling_controller = ""
        if controller_root is None:
            for entry in root.iter("SItemPortLoadoutEntryParams"):
                if entry.get("itemPortName", "").lower() != _FLIGHT_CONTROLLER_PORT:
                    continue
                controller_name = entry.get("entityClassName", "")
                controller_class = controller_name.lower()
                if controller_class.startswith(_FLIGHT_CONTROLLER_PREFIX):
                    controller_root = controller_lookup.get(controller_class[len(_FLIGHT_CONTROLLER_PREFIX) :])
                    if controller_root is not None:
                        break
                    dangling_controller = dangling_controller or controller_name
        if controller_root is None and dangling_controller and missing_controllers is not None:
            record = missing_controllers.setdefault(dangling_controller, {"count": 0, "sources": []})
            record["count"] += 1
            if len(record["sources"]) < 5:
                record["sources"].append(stem)

        try:
            block = enhancements_ship_dataforge(root, controller_root, loc, armor_lookup)
        except Exception as e:
            logger.warning(f"Ship enhancements failed for {xml_file.name}: {e}")
            continue

        candidates.setdefault(loc_key, []).append((ship_class, block))

    for loc_key, entries in candidates.items():
        own_class = loc_key[len("vehicle_Desc") :].lower() if loc_key.lower().startswith("vehicle_desc") else ""
        own_entries = [block for ship_class, block in entries if ship_class == own_class]
        block = own_entries[0] if own_entries else next((block for _, block in entries if block), "")
        if block:
            out[loc_key] = append_enhancements(loc[loc_key], block)
            matched += 1
        else:
            missed += 1

    if missing_controllers:
        for controller_name, record in sorted(missing_controllers.items()):
            logger.warning(
                f"Flight controller {controller_name} referenced by {', '.join(record['sources'])} "
                "is missing from the DataForge export; flight stats omitted"
            )

    logger.info(f"Vehicles: {matched} matched, {missed} no enhancements/key, {skipped} skipped (AI/templates)")
    return out


# ── Ammo lookup builder ───────────────────────────────────────────────────────


def build_ammo_lookup(ammo_dir: Path) -> dict[str, ET.Element]:
    """Parse all ammo XML files and index them by their __ref GUID.

    Falls back to root tag name if __ref is not available.
    """
    lookup: dict[str, ET.Element] = {}
    if not ammo_dir.exists():
        return lookup
    for xml_file in ammo_dir.rglob("*.xml"):
        try:
            root = ET.parse(xml_file).getroot()
            # Primary: use __ref attribute (GUID)
            ref = root.get("__ref")
            if ref:
                lookup[ref] = root
            # Fallback: index by file stem if no __ref (helps with FPS ammo)
            else:
                lookup[_record_stem(root, xml_file)] = root
        except ET.ParseError:
            pass
    return lookup


def build_scitem_lookups(
    scitem_dir: Path,
    loc: dict[str, str] | None = None,
) -> tuple[dict[str, tuple[str, str]], dict[str, str], dict[str, str], dict[str, str]]:
    """Single-pass scan of scitem XMLs that produces four lookups:

    * mag_lookup: magazine entity class name → (ammoParamsRecord, maxAmmoCount)
      — derived from SAmmoContainerComponentParams elements.
    * entity_names: __ref UUID → display name (resolved via loc)
      — first @-prefixed Name attribute on any element.
    * entity_names_by_filename: xml_file.stem.lower() → display name
      — second-tier resolution for build_blueprint_pool_lookup when a
      blueprint's entityClass UUID is absent from entity_names.
    * entity_name_tags: __ref UUID → "[CLASS-Sx-grade]" tag
      — built from the Description= loc-key on the same entity. Only
      populated for entities whose description yields a tag via
      _component_name_tag (ship components + mining heads/lasers).
      Used by build_blueprint_pool_lookup to annotate blueprint reward names.

    Walking the scitem tree once instead of twice (magazines + entity names
    used to iterate independently) cuts ~30s off the run since there are
    ~20k files under entities/scitem/.
    """
    mag_lookup: dict[str, tuple[str, str]] = {}
    entity_names: dict[str, str] = {}
    entity_names_by_filename: dict[str, str] = {}
    canonical_filename_names: dict[str, str] = {}
    entity_name_tags: dict[str, str] = {}
    loc = loc or {}
    if not scitem_dir.exists():
        return mag_lookup, entity_names, entity_names_by_filename, entity_name_tags

    for xml_file in scitem_dir.rglob("*.xml"):
        try:
            root = ET.parse(xml_file).getroot()
        except ET.ParseError:
            continue

        if not _is_entity_record(root):
            continue
        ref = root.get("__ref", "")
        entity_name = _record_class_name(root, xml_file)
        found_mag = False
        found_name = False
        found_desc = False
        resolved_display_name: str | None = None
        desc_loc_key: str | None = None

        for elem in root.iter():
            if not found_mag and _poly_type(elem) == "SAmmoContainerComponentParams":
                ammo_ref = elem.get("ammoParamsRecord", "")
                max_ammo = elem.get("maxAmmoCount", "")
                if ammo_ref and ammo_ref != NULL_UUID:
                    mag_lookup[entity_name] = (ammo_ref, max_ammo)
                found_mag = True
            if not found_name:
                name_attr = elem.get("Name", "")
                if name_attr and name_attr.startswith("@"):
                    loc_key = name_attr.lstrip("@")
                    resolved_display_name = loc.get(loc_key, loc_key)
                    found_name = True
            if not found_desc:
                desc_attr = elem.get("Description", "")
                if desc_attr and desc_attr.startswith("@") and not _is_sentinel_loc_ref(desc_attr):
                    desc_loc_key = desc_attr.lstrip("@")
                    found_desc = True
            if found_mag and found_name and found_desc:
                break

        if resolved_display_name is not None:
            if ref:
                entity_names[ref] = resolved_display_name
            stem_key = _record_stem(root, xml_file).lower()
            if xml_file.stem.lower() == stem_key:
                canonical_filename_names[stem_key] = resolved_display_name
            else:
                entity_names_by_filename.setdefault(stem_key, resolved_display_name)
            entity_names_by_filename[entity_name.lower()] = resolved_display_name

        # Component name-tag derivation. _component_name_tag returns None for
        # anything other than a ship component or mining head/laser, so
        # non-component entities silently fall out here without polluting the
        # dict. Requires both a __ref to key on and a resolvable description.
        if ref and desc_loc_key:
            desc_value = loc.get(desc_loc_key, "")
            if desc_value:
                tag = _component_name_tag(desc_value)
                if tag:
                    entity_name_tags[ref] = tag

    entity_names_by_filename.update(canonical_filename_names)
    return mag_lookup, entity_names, entity_names_by_filename, entity_name_tags


def collect_component_tag_fallbacks(scitem_dir: Path, loc: dict[str, str]) -> dict[str, dict[str, dict[str, object]]]:
    """Collect unknown component tag metadata once per DataForge cache version."""
    fallbacks: dict[str, dict[str, dict[str, object]]] = {"class": {}, "item_type": {}}
    if not scitem_dir.exists():
        return fallbacks
    for xml_file in scitem_dir.rglob("*.xml"):
        try:
            root = ET.parse(xml_file).getroot()
        except ET.ParseError:
            continue
        if not _is_entity_record(root):
            continue
        desc_key = _loc_key(root)
        if desc_key and (desc_value := loc.get(desc_key)):
            _component_name_tag(
                desc_value,
                report_source=str(xml_file.relative_to(scitem_dir)),
                fallbacks=fallbacks,
            )
    return fallbacks


def build_magazine_lookup(scitem_dir: Path) -> dict[str, tuple[str, str]]:
    """Back-compat wrapper around build_scitem_lookups — returns magazines only."""
    mag_lookup, _, _, _ = build_scitem_lookups(scitem_dir)
    return mag_lookup


# ── DataForge directory scanner ───────────────────────────────────────────────


def scan_entity_dir(
    entity_dir: Path,
    enhancement_fn,
    ammo_lookup: dict | None = None,
    loc: dict | None = None,
    loc_key_fn=None,
    generate_name_tags: bool = False,
    name_tag_fn=None,
    separator: str = ENHANCEMENT_SEPARATOR,
    capture_all: bool = False,
) -> dict[str, str]:
    """
    Scan all XML files in entity_dir, extract localization key + enhancements,
    and return {loc_key: augmented_value} for keys found in `loc`.

    ammo_lookup is passed to enhancement_fn only when it accepts it (weapons).
    loc is the base.ini localization dict for value lookup.
    loc_key_fn is an optional custom function to extract the localization key (defaults to _loc_key).
    generate_name_tags: if True, also generate item_Name* entries with [CLASS-SIZE-GRADE] tags
        derived from the component description text.
    capture_all: if True, emit entries even when enhancement_fn returns empty (for missions).
    """
    if loc_key_fn is None:
        loc_key_fn = _loc_key

    out: dict[str, str] = {}
    matched = missed = skipped = 0

    for xml_file in entity_dir.rglob("*.xml"):
        try:
            root = ET.parse(xml_file).getroot()
        except ET.ParseError:
            continue

        key = loc_key_fn(root)
        if not key:
            skipped += 1
            continue

        base_value = (loc or {}).get(key)
        if base_value is None:
            missed += 1
            continue

        try:
            if ammo_lookup is not None:
                enhancements_block = enhancement_fn(root, ammo_lookup)
            else:
                enhancements_block = enhancement_fn(root)
        except Exception as e:
            logger.warning(f"Enhancements failed for {xml_file.name}: {e}")
            continue

        if enhancements_block:
            out[key] = append_enhancements(base_value, enhancements_block, separator)
            matched += 1
        elif capture_all:
            # Still emit the base value so all missions are captured
            if key not in out:
                out[key] = base_value
            matched += 1
        else:
            missed += 1

        # Generate item_Name* tag from description metadata (e.g., [MIL-S1-A]
        # or [S1-CS] for missiles). Also tag the matching *_short loc key
        # when base.ini carries one — the short name is what shows in
        # compact UI lanes (turret slots, loadout summaries, hangar cargo),
        # so the annotation is arguably more valuable there than on the
        # full name.
        if generate_name_tags and loc:
            name_key = _loc_name_key(root)
            if name_key:
                name_value = loc.get(name_key)
                if name_value:
                    tagger = name_tag_fn or _component_name_tag
                    tag = tagger(base_value, root)
                    if tag:
                        out[name_key] = f"{name_value} {tag}"
                        short_key = f"{name_key}_short"
                        short_value = loc.get(short_key)
                        if short_value:
                            out[short_key] = f"{short_value} {tag}"

    logger.info(f"{entity_dir.name}: {matched} matched, {missed} no enhancements, {skipped} no loc key")
    if matched == 0 and missed > 0:
        logger.warning(
            f"{entity_dir.name}: 0 enhancements generated despite {missed} loc-key matches — "
            "DataForge XML structure may have changed (check attribute names in enhancement function)"
        )
    return out


def build_damage_resistance_lookup(damage_dir: Path) -> dict[str, ET.Element]:
    """Index DamageResistanceMacro records by their __ref GUID."""
    lookup: dict[str, ET.Element] = {}
    if not damage_dir.exists():
        logger.warning(f"Damage resistance dir not found: {damage_dir}")
        return lookup
    for xml_file in damage_dir.rglob("*.xml"):
        try:
            root = ET.parse(xml_file).getroot()
        except ET.ParseError:
            continue
        ref = root.get("__ref")
        if ref and _is_record_type(root, "DamageResistanceMacro"):
            lookup[ref] = root
    return lookup


def scan_armor_dirs(
    armor_dirs: Iterable[Path],
    loc: dict[str, str],
    resistance_lookup: dict[str, ET.Element] | None = None,
) -> dict[str, str]:
    """Return armor stat enhancements, omitting shared descriptions whose pieces disagree."""
    blocks_by_key: dict[str, set[str]] = {}
    missing_resistances: dict[str, int] = {}
    for armor_dir in armor_dirs:
        if not armor_dir.exists():
            continue
        for xml_file in armor_dir.rglob("*.xml"):
            try:
                root = ET.parse(xml_file).getroot()
            except ET.ParseError:
                continue
            key = _loc_key(root)
            if key and key in loc:
                resistance_ref = _attr(root, "SCItemSuitArmorParams", "damageResistance")
                resistance_root = None
                if resistance_ref and resistance_ref != NULL_UUID:
                    resistance_root = (resistance_lookup or {}).get(resistance_ref)
                    if resistance_root is None:
                        missing_resistances[resistance_ref] = missing_resistances.get(resistance_ref, 0) + 1
                blocks_by_key.setdefault(key, set()).add(enhancements_fps_armor(root, resistance_root))

    out: dict[str, str] = {}
    ambiguous: list[str] = []
    for key, blocks in blocks_by_key.items():
        if len(blocks) > 1:
            ambiguous.append(key)
            continue
        block = next(iter(blocks))
        if block:
            out[key] = append_enhancements(loc[key], block)
    if missing_resistances:
        logger.warning(
            f"FPS armor: {len(missing_resistances)} damage-resistance record(s) not found in the DataForge cache "
            f"({sum(missing_resistances.values())} armor records); resistance stats omitted for those items: "
            + ", ".join(sorted(missing_resistances)[:5])
        )
    if ambiguous:
        logger.info(f"FPS armor: omitted {len(ambiguous)} shared descriptions with conflicting stats")
    return out


def scan_inventory_occupancy_dir(entity_dir: Path, loc: dict[str, str]) -> dict[str, str]:
    """Add inventory occupancy for descriptions whose records agree on volume."""
    blocks_by_key: dict[str, set[str]] = {}
    for xml_file in entity_dir.rglob("*.xml"):
        try:
            root = ET.parse(xml_file).getroot()
        except ET.ParseError:
            continue
        key = _loc_key(root)
        if key and key in loc:
            block = _enh_formatters.enhancements_inventory_occupancy(root)
            if block:
                blocks_by_key.setdefault(key, set()).add(block)

    out: dict[str, str] = {}
    for key, blocks in blocks_by_key.items():
        if len(blocks) > 1:
            logger.info(f"Inventory occupancy: omitted shared description with conflicting volumes: {key}")
            continue
        out[key] = append_enhancements(loc[key], next(iter(blocks)))
    return out


# ── Main ──────────────────────────────────────────────────────────────────────


def main(
    base_ini_path: Path,
    forge_dir: Path | None = None,
    categories: set[str] | None = None,
    progress_callback: Callable[[int, int, str], None] | None = None,
    max_workers: int = 6,
    patches_dir: Path | None = None,
) -> None:
    import sys as sys_mod

    # Deferred import — the script is loaded by both the app worker (where
    # src.utils is on the path) and as a standalone CLI, so we swallow an
    # ImportError and run without a sink if the module isn't reachable.
    try:
        from src.utils.progress_sink import ProgressSink

        _sink = ProgressSink(callback=progress_callback)
    except ImportError:
        _sink = None

    def _flush():
        if sys_mod.stdout is not None:
            sys_mod.stdout.flush()
        if sys_mod.stderr is not None:
            sys_mod.stderr.flush()

    def _tick(message: str) -> None:
        """Mark a phase boundary: log, flush stdout, advance the progress sink."""
        logger.info(f"CHECKPOINT: {message}")
        _flush()
        if _sink is not None:
            _sink.advance(message=message)

    def _want(cat: str) -> bool:
        """Return True if *cat* should be generated (None means all)."""
        return categories is None or cat in categories

    logger.info("=== SC Enhancements INI Generator (DataForge edition) ===")
    if categories is not None:
        logger.info(f"Selective generation: {', '.join(sorted(categories))}")
    _flush()

    if forge_dir is None:
        forge_dir = DEFAULT_FORGE_DIR

    # Write output alongside the input base.ini. The module-level
    # OUTPUT_DIR constant is only used as a last-ditch fallback — it's
    # derived from the Windows "Personal" shell-folder key at import time
    # and therefore doesn't honor the AppSettings.USER_DATA_DIR override
    # (e.g. users who moved their data off a OneDrive-synced Documents).
    # Keying off base_ini_path.parent makes this script self-consistent
    # whether invoked from the CLI or from EnhancementsGeneratorWorker,
    # and keeps the cache co-located with the source data it reads.
    output_dir = base_ini_path.parent if base_ini_path.parent.exists() else OUTPUT_DIR
    output_dir.mkdir(parents=True, exist_ok=True)

    # ── Parse base.ini ─────────────────────────────────────────────────────────
    if not base_ini_path.exists():
        raise FileNotFoundError(f"base.ini not found at {base_ini_path}")
    loc = parse_ini(base_ini_path)
    logger.info(f"Loaded {len(loc):,} localization keys")
    _flush()

    # ── Check DataForge cache ─────────────────────────────────────────────────
    records = forge_dir / "raw" / "libs" / "foundry" / "records"
    if not forge_dir.exists() or not records.exists():
        raise FileNotFoundError(
            f"DataForge cache not found at {forge_dir}\nRun 'Extract DataForge' in the app first (Enhancements tab)."
        )

    dependency_key = _dataforge_cache_key(forge_dir, loc)
    tag_fallbacks = _cached_lookup(
        forge_dir,
        "component_tag_fallbacks",
        lambda: collect_component_tag_fallbacks(records / "entities" / "scitem", loc),
        dependency_key=dependency_key,
    )
    report_path = output_dir / "dataforge_compatibility_report.json"
    missing_flight_controllers: dict[str, dict[str, Any]] = {}
    if not _want("ship_descs") and report_path.exists():
        existing_report = json.loads(report_path.read_text(encoding="utf-8"))
        if not isinstance(existing_report, dict):
            raise ValueError(f"Invalid DataForge compatibility report at {report_path}")
        existing_missing_controllers = existing_report.get("missing_flight_controllers", {})
        if not isinstance(existing_missing_controllers, dict):
            raise ValueError(f"Invalid missing_flight_controllers section in {report_path}")
        missing_flight_controllers = existing_missing_controllers

    # ── Estimate total phases for determinate progress ────────────────────────
    # One tick per logical phase. The sink caps at total, so over-counting is
    # safer than under-counting.
    need_mag = _want("ship_weapon_descs") or _want("fps_weapon_descs")
    need_names = _want("mission_rewards") or _want("commodity_crafting") or _want("journal")
    need_ammo = _want("ship_weapon_descs") or _want("fps_weapon_descs")
    phase_total = (
        1  # base.ini parsed
        + (1 if need_ammo else 0)
        + (1 if need_mag or need_names else 0)
        + (1 if _want("component_descs") else 0)
        + (1 if _want("missile_enhancements") else 0)
        + (1 if _want("ship_weapon_descs") else 0)
        + (1 if _want("fps_weapon_descs") else 0)
        + (1 if _want("fps_attachment_descs") else 0)
        + (1 if _want("fps_armor_descs") else 0)
        + (2 if _want("ship_descs") else 0)  # controller+armor lookup, scan
        + (1 if _want("ship_fuel_descs") else 0)
        + (1 if _want("countermeasure_descs") else 0)
        + (1 if _want("lifesupport_descs") else 0)
        + (4 if _want("mission_rewards") else 0)  # rep lookup, scan, bp pools, contractgen+XP
        + (1 if _want("commodity_crafting") or _want("journal") else 0)
        + 1  # write files
    )
    if _sink is not None:
        _sink.set_total(phase_total)
    _tick(f"Loaded base.ini ({len(loc):,} keys)")

    # ── Parallel build of independent lookups (Group A) ───────────────────────
    # vehicle_ammo, fps_ammo, scitem_lookups, controller_lookup, armor_lookup,
    # and reputation_lookup have no cross-dependencies and are dominated by
    # XML parse + file I/O. Builders are pure: each returns a dict that is
    # never mutated again, so thread-safe by construction. _cached_lookup
    # writes to per-name pickle files, so parallel cache writes don't collide.
    vehicle_ammo: dict = {}
    fps_ammo: dict = {}
    mag_lookup: dict = {}
    entity_names: dict[str, str] = {}
    entity_names_by_filename: dict[str, str] = {}
    entity_name_tags: dict[str, str] = {}
    controller_lookup: dict = {}
    armor_lookup: dict = {}
    reputation_lookup: dict[str, int] = {}

    def _build_scitem_pair():
        return _cached_lookup(
            forge_dir,
            "scitem_lookups",
            lambda: build_scitem_lookups(records / "entities" / "scitem", loc),
            dependency_key=dependency_key,
        )

    def _build_reputation():
        rep_rewards_dir = records / "reputation" / "rewards" / "missionrewards_reputation"

        def _builder() -> dict[str, int]:
            out: dict[str, int] = {}
            if not rep_rewards_dir.exists():
                return out
            for xml_file in rep_rewards_dir.rglob("*.xml"):
                try:
                    root = ET.parse(xml_file).getroot()
                    uuid = root.get("__ref")
                    rep_amount = root.get("reputationAmount")
                    if uuid and rep_amount:
                        try:
                            out[uuid] = int(float(rep_amount))
                        except (ValueError, TypeError):
                            pass
                except ET.ParseError:
                    continue
            return out

        return _cached_lookup(forge_dir, "reputation", _builder, dependency_key=dependency_key)

    lookup_jobs: dict[str, Callable] = {}
    if need_ammo:
        lookup_jobs["vehicle_ammo"] = lambda: build_ammo_lookup(records / "ammoparams" / "vehicle")
        lookup_jobs["fps_ammo"] = lambda: build_ammo_lookup(records / "ammoparams" / "fps")
    if need_mag or need_names:
        lookup_jobs["scitem"] = _build_scitem_pair
    if _want("ship_descs"):
        lookup_jobs["controller"] = lambda: build_controller_lookup(
            records / "entities" / "scitem" / "ships" / "controller"
        )
        lookup_jobs["armor"] = lambda: build_armor_lookup(records / "entities" / "scitem" / "ships" / "armor")
    if _want("mission_rewards"):
        lookup_jobs["reputation"] = _build_reputation

    if lookup_jobs:
        lookup_workers = min(max_workers, len(lookup_jobs), LOOKUP_MAX_WORKERS)
        logger.info(f"Building {len(lookup_jobs)} lookups in parallel (workers={lookup_workers})…")
        _flush()
        results = _run_jobs_with_retry(lookup_jobs, lookup_workers, "lookup")

        if "vehicle_ammo" in results:
            vehicle_ammo = results["vehicle_ammo"]
            fps_ammo = results["fps_ammo"]
            logger.info(f"Vehicle ammo: {len(vehicle_ammo)} records, FPS ammo: {len(fps_ammo)} records")
            _tick("Built ammo lookups")
        if "scitem" in results:
            mag_lookup, entity_names, entity_names_by_filename, entity_name_tags = results["scitem"]
            logger.info(
                f"Magazine lookup: {len(mag_lookup)} entries, "
                f"Entity names: {len(entity_names)} entries, "
                f"Entity names by filename: {len(entity_names_by_filename)} entries, "
                f"Entity name-tags: {len(entity_name_tags)} entries"
            )
            _tick("Built scitem lookups")
        if "controller" in results:
            controller_lookup = results["controller"]
            armor_lookup = results["armor"]
            logger.info(f"Controllers: {len(controller_lookup)}, Armors: {len(armor_lookup)}")
            _tick("Built ship controller + armor lookups")
        if "reputation" in results:
            reputation_lookup = results["reputation"]
            logger.info(f"Loaded {len(reputation_lookup)} reputation reward definitions")
            _tick("Built reputation lookup")

    if _want("mission_rewards"):
        reward_entity_files = sorted((records / "entities" / "spaceships").rglob("*.xml"))
        reward_entity_files.extend(sorted((records / "entities" / "groundvehicles").rglob("*.xml")))
        reward_actor_files = sorted(records.glob("actor/actors/argo_atls*.xml"))
        actor_parent = reward_actor_files[0].parent if reward_actor_files else None
        if actor_parent is not None:
            reward_entity_files.extend(sorted(actor_parent.glob("*.xml")))
        for xml_file in reward_entity_files:
            try:
                root = ET.parse(xml_file).getroot()
            except ET.ParseError:
                continue
            if not _is_entity_record(root):
                continue
            if xml_file.parent == actor_parent and not _record_stem(root, xml_file).lower().startswith("argo_atls"):
                continue
            ref = root.get("__ref", "")
            if not ref or ref == NULL_UUID or ref in entity_names:
                continue
            vehicle = _find(root, "VehicleComponentParams")
            localization = _find(root, "Localization")
            name_ref = vehicle.get("vehicleName", "") if vehicle is not None else ""
            if not name_ref and localization is not None:
                name_ref = localization.get("Name", "")
            if not name_ref:
                localized_name = root.find("./localizedName")
                if localized_name is not None:
                    name_ref = localized_name.get("value", "")
            if name_ref.startswith("@") and not _is_sentinel_loc_ref(name_ref):
                if display_name := loc.get(name_ref.lstrip("@")):
                    entity_names[ref] = display_name

    # ── Output-file generators (parallel wave) ────────────────────────────────
    # Each closure captures the lookups it needs and returns its output dict(s).
    # Internal sub-phases within a closure (e.g. the mission scan → blueprint
    # pools → contractgen → title/desc augmentation → coverage report chain)
    # stay serial because each step consumes the prior step's in-memory result.
    # Across closures there is no shared mutable state — every output dict is
    # owned by exactly one closure — so they run safely on independent threads.
    ships_scitem = records / "entities" / "scitem" / "ships"
    scitem_dir = records / "entities" / "scitem"

    def _gen_components() -> dict[str, str]:
        out: dict[str, str] = {}
        logger.info("Processing ship components…")
        _flush()
        component_scan_specs = [
            (records / "entities" / "scitem" / "ships" / "shieldgenerator", enhancements_shield),
            (records / "entities" / "scitem" / "ships" / "cooler", enhancements_cooler),
            (records / "entities" / "scitem" / "ships" / "powerplant", enhancements_powerplant),
            (records / "entities" / "scitem" / "ships" / "quantumdrive", enhancements_quantum_drive),
        ]
        for component_dir, fn in component_scan_specs:
            logger.info(f"Processing {component_dir.name}...")
            _flush()
            out.update(scan_entity_dir(component_dir, fn, loc=loc, generate_name_tags=True))
        radar_dir = ships_scitem / "radar"
        if radar_dir.exists():
            logger.info(f"Processing radars from {radar_dir}…")
            out.update(scan_entity_dir(radar_dir, enhancements_radar, loc=loc, generate_name_tags=True))
        else:
            logger.info("No radar directory found in cache")
        # Propagate stats from _SCItem keys to their non-SCItem siblings (base.ini
        # carries both patterns: item_DescTYPE_..._SCItem and item_Desc_TYPE_...).
        # Same treatment for name labels (item_nameTYPE → item_Name_TYPE).
        #
        # Derive component type codes from base.ini rather than a hardcoded tuple.
        # Scans for item_Desc_XXXX_ patterns (the canonical underscore form present
        # for every component category). Any new category CIG adds in a future patch
        # is picked up automatically on the next extraction + generation cycle.
        _ct_pat = re.compile(r"^item_Desc_([A-Z]{2,6})_")
        comp_types: frozenset[str] = frozenset(m.group(1) for k in loc for m in [_ct_pat.match(k)] if m) or frozenset(
            ("COOL", "SHLD", "POWR", "QDRV", "RADR")
        )  # fallback for empty loc in tests
        sibling_count = 0
        for key, value in list(out.items()):
            if not key.endswith("_SCItem"):
                continue
            base_key = key[: -len("_SCItem")]
            # Mirror to the bare-key variant (just strip `_SCItem`). CIG
            # ships some components with BOTH `item_DescX_SCItem` and a bare
            # `item_DescX` holding the same stock description — e.g. the S3
            # Juno Starwerk and ARCCorp QDRVs on PTU 4.8 (Agni / Vesta /
            # Fissure / Impulse). The game can render either key, and without
            # this mirror the bare-key variant shows stock text with no
            # annotations / stats / [CLASS-Sx-grade] tag. Done BEFORE the
            # comp_types underscore-variant check below so both legacy
            # siblings get propagated if both exist in stock.
            if base_key in loc and base_key not in out:
                if base_key.startswith("item_Desc"):
                    base_value = loc[base_key]
                    if ENHANCEMENT_SEPARATOR in value:
                        out[base_key] = base_value + value[value.index(ENHANCEMENT_SEPARATOR) :]
                    else:
                        out[base_key] = value
                elif base_key.startswith("item_Name"):
                    tag_match = re.search(r"\s(\[[A-Z0-9\-]+\])\s*$", value)
                    if tag_match:
                        out[base_key] = f"{loc[base_key]} {tag_match.group(1)}"
                    else:
                        out[base_key] = value
                else:
                    out[base_key] = value
                sibling_count += 1
            for ct in comp_types:
                desc_prefix = f"item_Desc{ct}_"
                if base_key.startswith(desc_prefix):
                    sibling = f"item_Desc_{ct}_{base_key[len(desc_prefix) :]}"
                    if sibling not in out and sibling in loc:
                        sibling_base = loc[sibling]
                        stats_marker = ENHANCEMENT_SEPARATOR
                        if stats_marker in value:
                            stats_block = value[value.index(stats_marker) :]
                            out[sibling] = sibling_base + stats_block
                        else:
                            out[sibling] = value
                        sibling_count += 1
                    break
                name_prefix = f"item_name{ct}_"
                if base_key.startswith(name_prefix):
                    sibling = f"item_Name_{ct}_{base_key[len(name_prefix) :]}"
                    if sibling not in out and sibling in loc:
                        out[sibling] = value
                        sibling_count += 1
                    break

        # Inverse propagation: some entities (e.g. SHLD_SECO_S01_HEX) reference
        # the underscored loc keys (item_Name_SHLD_*, item_Desc_SHLD_*) in the
        # XML, but base.ini *also* carries an unused legacy no-underscore pair
        # (item_NameSHLD_*, item_DescSHLD_*) which then shows up in the user's
        # category table with no annotations. Mirror the augmented underscore
        # value onto the no-underscore sibling so the Hex shield (and any
        # others in the same shape) stay consistent.
        inv_sibling_count = 0
        for key, value in list(out.items()):
            for prefix_with, prefix_without in (
                ("item_Desc_", "item_Desc"),
                ("item_Name_", "item_Name"),
            ):
                if not key.startswith(prefix_with):
                    continue
                rest = key[len(prefix_with) :]
                if not rest or "_" not in rest:
                    continue
                head = rest.split("_", 1)[0]
                if head not in comp_types:
                    continue
                legacy_sibling = prefix_without + rest
                if legacy_sibling in out or legacy_sibling not in loc:
                    continue
                if prefix_with == "item_Desc_":
                    legacy_base = loc[legacy_sibling]
                    stats_marker = ENHANCEMENT_SEPARATOR
                    if stats_marker in value:
                        out[legacy_sibling] = legacy_base + value[value.index(stats_marker) :]
                    else:
                        out[legacy_sibling] = value
                else:  # item_Name_
                    tag_match = re.search(r"\s(\[[A-Z0-9\-]+\])\s*$", value)
                    if tag_match:
                        out[legacy_sibling] = f"{loc[legacy_sibling]} {tag_match.group(1)}"
                    else:
                        out[legacy_sibling] = value
                inv_sibling_count += 1
                break

        if sibling_count or inv_sibling_count:
            logger.info(
                f"Propagated enhancements to {sibling_count} _SCItem siblings "
                f"and {inv_sibling_count} legacy no-underscore siblings"
            )
        _tick("Generated component enhancements")
        return out

    def _gen_missiles() -> dict[str, str]:
        out: dict[str, str] = {}
        logger.info("Processing missile/rocket/bomb enhancements…")
        weapons_dir = ships_scitem / "weapons"
        for missile_dir in [
            weapons_dir / "missiles",
            weapons_dir / "rocket_pods",
        ]:
            if missile_dir.exists():
                logger.info(f"Processing from {missile_dir}…")
                out.update(
                    scan_entity_dir(
                        missile_dir,
                        enhancements_missile,
                        loc=loc,
                        generate_name_tags=True,
                        name_tag_fn=_missile_name_tag,
                    )
                )
        _tick("Generated missile enhancements")
        return out

    def _gen_ship_weapons() -> dict[str, str]:
        out: dict[str, str] = {}
        weapons_dir = ships_scitem / "weapons"
        if weapons_dir.exists():
            out = scan_entity_dir(
                weapons_dir,
                lambda root: enhancements_weapon(root, vehicle_ammo, loc),
                loc=loc,
            )
        logger.info(f"Finished ship weapons ({len(out)} entries)")
        _tick("Generated ship weapon descriptions")
        return out

    def _gen_fps_weapons() -> dict[str, str]:
        out: dict[str, str] = {}
        fps_dir = records / "entities" / "scitem" / "weapons" / "fps_weapons"
        if fps_dir.exists():
            out = scan_entity_dir(
                fps_dir,
                lambda root: enhancements_weapon(root, fps_ammo, loc, mag_lookup),
                loc=loc,
            )
        magazine_dir = records / "entities" / "scitem" / "weapons" / "magazines"
        magazine_out = scan_inventory_occupancy_dir(magazine_dir, loc)
        for key in sorted(out.keys() & magazine_out.keys()):
            logger.warning(f"FPS weapon and magazine share description key {key}; keeping the weapon enhancement")
            magazine_out.pop(key)
        out.update(magazine_out)
        logger.info(f"Finished FPS weapons ({len(out)} entries)")
        _tick("Generated FPS weapon descriptions")
        return out

    def _gen_fps_attachments() -> dict[str, str]:
        out: dict[str, str] = {}
        mod_dir = records / "entities" / "scitem" / "weapons" / "weapon_modifier"
        if mod_dir.exists():
            light_lookup = {}
            for light_file in mod_dir.glob("weapon_underbarrel_light_*.xml"):
                try:
                    light_root = ET.parse(light_file).getroot()
                except ET.ParseError as exc:
                    logger.warning(f"Skipping malformed light record {light_file.name}: {exc}")
                    continue
                light_lookup[_record_stem(light_root, light_file).casefold()] = light_root
            out = scan_entity_dir(
                mod_dir,
                lambda root: enhancements_fps_attachment(root, light_lookup),
                loc=loc,
            )
        logger.info(f"Finished FPS attachments ({len(out)} entries)")
        _tick("Generated FPS attachment descriptions")
        return out

    def _gen_fps_armor() -> dict[str, str]:
        human_dir = records / "entities" / "scitem" / "characters" / "human"
        resistance_lookup = build_damage_resistance_lookup(records / "damage")
        out = scan_armor_dirs((human_dir / "armor", human_dir / "starwear" / "helmet"), loc, resistance_lookup)
        logger.info(f"Finished FPS armor ({len(out)} entries)")
        _tick("Generated FPS armor descriptions")
        return out

    def _gen_ships() -> dict[str, str]:
        vehicle_dirs = (records / "entities" / "spaceships", records / "entities" / "groundvehicles")
        out = scan_spaceships(vehicle_dirs, controller_lookup, loc, armor_lookup, missing_flight_controllers)
        logger.info(f"Finished ships ({len(out)} entries)")
        _tick("Generated ship descriptions")
        return out

    def _gen_ship_fuel() -> dict[str, str]:
        out: dict[str, str] = {}
        for target in (
            records / "entities" / "scitem" / "ships" / "fuel_intakes",
            records / "entities" / "scitem" / "ships" / "fueltanks",
        ):
            if target.exists():
                out.update(scan_entity_dir(target, enhancements_ship_fuel, loc=loc))
        logger.info(f"Finished ship fuel ({len(out)} entries)")
        _tick("Generated ship fuel descriptions")
        return out

    def _gen_countermeasures() -> dict[str, str]:
        out: dict[str, str] = {}
        cm_dir = ships_scitem / "countermeasures"
        if cm_dir.exists():
            out = scan_entity_dir(cm_dir, enhancements_countermeasure, loc=loc)
        logger.info(f"Finished countermeasures ({len(out)} entries)")
        _tick("Generated countermeasure descriptions")
        return out

    def _gen_lifesupport() -> dict[str, str]:
        out: dict[str, str] = {}
        lf_dir = ships_scitem / "lifesupport"
        if lf_dir.exists():
            out = scan_entity_dir(lf_dir, enhancements_lifesupport, loc=loc)
        logger.info(f"Finished life support ({len(out)} entries)")
        _tick("Generated life support descriptions")
        return out

    def _gen_missions() -> dict[str, str]:
        # Sequential chain: scan → bp pools → contractgen → title/desc
        # augmentation → coverage report. Kept in one thread — each step
        # consumes the prior step's in-memory result.
        out: dict[str, str] = {}
        _MISSION_REP_PLACEHOLDER_HITS.clear()
        pu_missions_dir = records / "missionbroker" / "pu_missions"
        if pu_missions_dir.exists():
            logger.info(f"Processing {pu_missions_dir.name}…")
            _flush()
            out.update(
                scan_entity_dir(
                    pu_missions_dir,
                    lambda root: enhancements_mission(root, reputation_lookup),
                    loc=loc,
                    loc_key_fn=_mission_loc_key,
                    separator=MISSION_SEPARATOR,
                    capture_all=True,
                )
            )

        for mission_dir in [
            records / "entities" / "missions",
            records / "entities" / "contracts",
            records / "entities" / "jobterminal",
        ]:
            if mission_dir.exists():
                logger.info(f"Processing {mission_dir.name}…")
                _flush()
                out.update(
                    scan_entity_dir(
                        mission_dir,
                        lambda root: enhancements_mission(root, reputation_lookup),
                        loc=loc,
                        separator=MISSION_SEPARATOR,
                        capture_all=True,
                    )
                )

        logger.info(f"Finished missions scan ({len(out)} entries)")
        if _MISSION_REP_PLACEHOLDER_HITS:
            total_replaced = sum(_MISSION_REP_PLACEHOLDER_HITS.values())
            examples = ", ".join(
                f"{scope!r} x{count}" for scope, count in list(_MISSION_REP_PLACEHOLDER_HITS.items())[:3]
            )
            logger.info(
                "Mission reputation placeholders replaced: "
                f"{total_replaced} across {len(_MISSION_REP_PLACEHOLDER_HITS)} scope values"
                + (f" ({examples})" if examples else "")
            )
        _tick("Scanned missions")

        # Blueprint pool lookup (needs entity_names from Group A).
        # Walk the parent `blueprintrewards/` directory so the rglob in
        # build_blueprint_pool_lookup discovers ALL pool subdirectories,
        # not just `blueprintmissionpools/`. CIG added two new sibling
        # dirs in PTU 4.8 — `48blueprints/` (~40 mission-loot pools for
        # hauling / courier / mercenary / mining / refueling / Foxwell /
        # Headhunters families) and `xenothreat2rewards/` (Foxwell_X2
        # mission rewards). Pre-fix, ~1400 BlueprintRewards references
        # in PTU contract generators silently failed UUID resolution
        # because the pool dicts didn't include those subdirs, and the
        # corresponding mission titles never got [BP]/[BP?] tags. Pool
        # XMLs in all subdirs share the same BlueprintPoolRecord schema,
        # so the parser doesn't need any structural changes — just a
        # wider scan root. `collectorwikelo/` is also a sibling subdir
        # and its pools are now discoverable too (previously read via a
        # separate path elsewhere; now fully indexed here as well).
        pool_dir = records / "crafting" / "blueprintrewards"
        bp_dir = records / "crafting" / "blueprints" / "crafting"
        blueprint_pools, pool_names = _cached_lookup(
            forge_dir,
            "blueprint_pools",
            lambda: build_blueprint_pool_lookup(
                pool_dir,
                bp_dir,
                entity_names,
                entity_names_by_filename=entity_names_by_filename,
                entity_name_tags=entity_name_tags,
            ),
            dependency_key=dependency_key,
        )
        _tick("Built blueprint pool lookup")

        # Contract generator missions (multiple variants per title key)
        contractgen_dir = records / "contracts" / "contractgenerator"
        temporary_blueprints: dict = {}
        vehicle_rentals: dict = {}
        mission_cooldowns: dict[str, dict[str, set[str | None]]] = {}
        mission_locations: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
        mission_combat_encounters: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
        mission_destinations: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
        mission_requirements: dict[str, list[tuple[str, str, str | None, str | None, bool, bool, tuple[str, ...]]]] = {}
        mission_nested_requirements: dict[
            str,
            list[tuple[str, str, str | None, str | None, bool, bool, tuple[str, ...]]],
        ] = {}
        contractgen_missions, mission_blueprints, mission_bp_chance, mission_items = scan_contract_generators(
            contractgen_dir,
            reputation_lookup,
            blueprint_pools,
            entity_names,
            pool_names=pool_names,
            temporary_blueprints=temporary_blueprints,
            vehicle_rentals=vehicle_rentals,
            mission_cooldowns=mission_cooldowns,
            mission_locations=mission_locations,
            mission_combat_encounters=mission_combat_encounters,
            mission_destinations=mission_destinations,
            loc=loc,
            mission_requirements=mission_requirements,
            mission_nested_requirements=mission_nested_requirements,
        )
        logger.info(
            f"Processed {len(contractgen_missions)} contract generator mission variants, {len(mission_blueprints)} with blueprints, {len(mission_items)} with items"
        )
        _flush()

        # Pre-scan pu_missions XMLs to map title_key → desc_keys referenced
        # by ContractLegacy spawn paths. Used after the contractgen loop to
        # drop orphan desc entries where a [BP]-tagged title's pu_missions
        # side references descs that the contractgenerator never sees (and
        # therefore can't award blueprints for — Covalex Interstellar repro:
        # every contractgen variant of those titles carries BP, but the same
        # title is referenced by pu_missions XMLs whose desc tokens never
        # appear in any contractgen XML).
        pu_title_to_descs: dict[str, set[str]] = {}
        if pu_missions_dir.exists():
            for _puf in pu_missions_dir.rglob("*.xml"):
                try:
                    _pu_root = ET.parse(_puf).getroot()
                    _title_attr = _pu_root.get("title", "")
                    _desc_attr = _pu_root.get("description", "")
                    if not _title_attr.startswith("@") or not _desc_attr.startswith("@"):
                        continue
                    if _is_sentinel_loc_ref(_title_attr) or _is_sentinel_loc_ref(_desc_attr):
                        continue
                    _tk = _title_attr.lstrip("@")
                    _dk = _desc_attr.lstrip("@")
                    pu_title_to_descs.setdefault(_tk, set()).add(_dk)
                except (ET.ParseError, Exception):
                    continue

        mission_titles_augmented = 0
        for title_key, variants in contractgen_missions.items():
            base_title = (loc or {}).get(title_key)
            if not base_title:
                continue

            # Collect unique (success_xp, failure_xp) tiers, preserving order
            seen_tiers: list[tuple[int, int]] = []
            for _, sxp, fxp, _, _, _, _, _, _, _ in variants:
                tier = (sxp, fxp)
                if tier not in seen_tiers:
                    seen_tiers.append(tier)

            unique_xp = sorted(set(sxp for sxp, _ in seen_tiers))

            # Title: [BP] when every variant awards a pool; [BP?] when at
            # least one variant does AND no single no-BP desc-key bucket
            # represents a majority (>50%) of variants. The majority check
            # suppresses BHG-style data where a lone BP variant drowns in
            # no-BP siblings (bhg_bounty_title_gen_001: 7 of 8 variants
            # share one no-BP desc_key — 87.5% — so tagging would mislead
            # that majority). Matches kraken_4.7.ini's [BP]* convention
            # and the missions_4.7.177.csv ground truth, which tag even
            # 50/50 splits like vaughn_assassination_FPS_UGF_legal_title_001
            # (legal_desc_001: 1 no-BP variant, legal_boss_desc_001: 1 BP
            # variant — 50% no-BP bucket, not a majority, so tagged).
            has_blueprints = title_key in mission_blueprints
            _bp_variants = [v[7] for v in variants]  # v[7] = contract_has_bp
            _all_have_bp = has_blueprints and all(_bp_variants)

            desc_bucket_has_bp: dict[str, bool] = {}
            desc_bucket_count: dict[str, int] = {}
            for v in variants:
                dk = v[3]
                if not dk:
                    continue
                desc_bucket_has_bp[dk] = desc_bucket_has_bp.get(dk, False) or v[7]
                desc_bucket_count[dk] = desc_bucket_count.get(dk, 0) + 1
            _total_bucketed = sum(desc_bucket_count.values())
            _any_variant_has_bp = any(_bp_variants)
            _has_dominant_no_bp_bucket = _total_bucketed > 0 and any(
                not desc_bucket_has_bp[dk] and desc_bucket_count[dk] / _total_bucketed > 0.5
                for dk in desc_bucket_has_bp
            )
            _bp_partial = has_blueprints and _any_variant_has_bp and not _has_dominant_no_bp_bucket
            augmented_title = base_title
            if _all_have_bp:
                augmented_title += " <EM4>[BP]</EM4>"
            elif _bp_partial:
                augmented_title += " <EM4>[BP?]</EM4>"
            nonzero_xp = [x for x in unique_xp if x > 0]
            if len(nonzero_xp) == 1:
                augmented_title += f" <EM4>[{nonzero_xp[0]:,} XP]</EM4>"
            elif len(nonzero_xp) > 1:
                augmented_title += f" <EM4>[{min(nonzero_xp):,}\u2013{max(nonzero_xp):,} XP]</EM4>"
            out[title_key] = augmented_title
            mission_titles_augmented += 1

            # Description: emit per unique desc_key. Skip desc_keys that a
            # *different* title_key already wrote this run (game-side data
            # bug: some contracts have broken desc_params pointing at
            # another mission's loc-key — e.g. P2M4 → P2M1_Repeat_desc).
            unique_desc_keys: list[str] = []
            for v in variants:
                dk = v[3]
                if dk and dk in loc and dk not in unique_desc_keys:
                    unique_desc_keys.append(dk)

            for desc_key in unique_desc_keys:
                desc_variants = [v for v in variants if v[3] == desc_key]
                desc_requirements = [
                    requirement
                    for variant, requirement in zip(variants, mission_requirements.get(title_key, []), strict=True)
                    if variant[3] == desc_key
                ]
                for requirement in mission_nested_requirements.get(desc_key, []):
                    if requirement not in desc_requirements:
                        desc_requirements.append(requirement)
                base_desc = loc[desc_key]

                all_flags: list[str] = []
                all_spawn_counts: list[SpawnCounts] = []
                all_difficulties: list[str] = []
                bp_variant_names: list[str] = []
                all_variants_have_bp = True
                any_variant_has_bp = False
                variant_bp_chance = 0.0
                desc_seen_tiers: list[tuple[int, int]] = []
                for _, vsxp, vfxp, _, vflags, vspawn_counts, vdiff, vhas_bp, vbp_chance, vbp_variant in desc_variants:
                    for f in vflags:
                        if f not in all_flags:
                            all_flags.append(f)
                    all_spawn_counts.append(vspawn_counts)
                    if vdiff and vdiff not in all_difficulties:
                        all_difficulties.append(vdiff)
                    if vhas_bp:
                        any_variant_has_bp = True
                        variant_bp_chance = max(variant_bp_chance, vbp_chance)
                        short_name = _variant_label_short(vbp_variant)
                        if short_name and short_name not in bp_variant_names:
                            bp_variant_names.append(short_name)
                    else:
                        all_variants_have_bp = False
                    tier = (vsxp, vfxp)
                    if tier not in desc_seen_tiers:
                        desc_seen_tiers.append(tier)

                details_lines = []
                details_lines.append(f"<EM4>Mission Type:</EM4> {', '.join(all_flags) if all_flags else 'Standard'}")
                systems = sorted(
                    {
                        variant[0]
                        for variant in desc_variants
                        if all(part in _KNOWN_MISSION_SYSTEMS for part in variant[0].split(" ", 1)[0].split("/"))
                    }
                )
                if systems:
                    details_lines.append(f"<EM4>Systems:</EM4> {', '.join(systems)}")
                details_lines.extend(_mission_requirement_lines(desc_requirements))

                if all_difficulties:
                    details_lines.append(f"<EM4>Difficulty (1-7):</EM4> {all_difficulties[0]}")
                details_lines.extend(SpawnCounts.spanning(all_spawn_counts).lines())

                nonzero_tiers = [(s, f) for s, f in desc_seen_tiers if s > 0]
                if len(nonzero_tiers) == 1:
                    sxp, fxp = nonzero_tiers[0]
                    details_lines.append(f"<EM4>Reputation XP:</EM4> +{sxp:,}")
                    if fxp < 0:
                        details_lines.append(f"<EM4>Failure Penalty:</EM4> {fxp:,} XP")
                elif len(nonzero_tiers) > 1:
                    for i, (sxp, fxp) in enumerate(sorted(nonzero_tiers, key=lambda t: t[0]), 1):
                        line = f"<EM4>Tier {i}:</EM4> +{sxp:,} XP"
                        if fxp < 0:
                            line += f" (Failure: {fxp:,})"
                        details_lines.append(line)

                # Build sections: base → POTENTIAL BLUEPRINTS → ITEM REWARDS
                # → MISSION DETAILS. base_desc comes from pristine loc, so no
                # strip pass needed — assemble directly.
                sections: list[str] = [base_desc]

                if any_variant_has_bp and has_blueprints:
                    chance_pct = int(variant_bp_chance * 100)
                    if all_variants_have_bp:
                        bp_header = (
                            f"<EM4>Blueprint Reward:</EM4> {chance_pct}% chance"
                            if chance_pct < 100
                            else "<EM4>Blueprint Reward:</EM4> Guaranteed"
                        )
                    else:
                        variant_note = ", ".join(bp_variant_names) if bp_variant_names else "select variants"
                        bp_header = f"<EM4>Blueprint Reward:</EM4> {chance_pct}% chance ({variant_note} only)"
                    details_lines.append(bp_header)

                    # Restrict rendered pools to the systems actually
                    # represented among THIS desc_key's variants (a title may
                    # have a wider per-system pool set than any one desc does).
                    pools_by_system = mission_blueprints.get(title_key, {})
                    desc_systems = {v[0] for v in desc_variants if v[7]}  # v[0]=system, v[7]=has_bp
                    desc_pools = {s: by_label for s, by_label in pools_by_system.items() if s in desc_systems}
                    if not desc_pools:
                        # Fallback: no intersection (defensive — shouldn't
                        # happen if any_variant_has_bp holds) — show whatever
                        # pools this title has.
                        desc_pools = pools_by_system
                    # Flatten the per-system, per-rank-label structure into one
                    # row per (system, label) pair so equal-item-list pairs can
                    # dedupe under one header (e.g. Stanton + Pyro both award the
                    # same Rank0to1 pool → one "[Stanton, Pyro, Rank 0–1]" header
                    # instead of two identical blocks).
                    unique_fps: dict[frozenset, set[tuple[str, str]]] = {}
                    for sys_name, by_label in desc_pools.items():
                        for pool_label, items in by_label.items():
                            fp = frozenset(items)
                            unique_fps.setdefault(fp, set()).add((sys_name, pool_label))

                    bp_body_parts: list[str] = []
                    if len(unique_fps) == 1:
                        # One effective pool — render flat unless there's a rank label.
                        items = sorted(next(iter(unique_fps)))
                        only_keys = next(iter(unique_fps.values()))
                        only_labels = sorted({lbl for _, lbl in only_keys if lbl})
                        if only_labels:
                            only_systems = sorted({s for s, _ in only_keys})
                            header = f"{', '.join(only_systems)}, {', '.join(only_labels)}"
                            bp_body_parts.append(
                                f"<EM4>[{header}]</EM4>\\n" + "\\n".join(f"- {name}" for name in items)
                            )
                        else:
                            bp_body_parts.append("\\n".join(f"- {name}" for name in items))
                    else:
                        # Multiple regional or rank pools — one sub-section each,
                        # sorted by region_keys for stable output.
                        for fp, region_keys in sorted(unique_fps.items(), key=lambda kv: sorted(kv[1])):
                            systems = sorted({s for s, _ in region_keys})
                            labels = sorted({lbl for _, lbl in region_keys if lbl})
                            sys_str = ", ".join(systems)
                            header = f"{sys_str}, {', '.join(labels)}" if labels else sys_str
                            region_list = "\\n".join(f"- {name}" for name in sorted(fp))
                            bp_body_parts.append(f"<EM4>[{header}]</EM4>\\n{region_list}")
                    sections.append("<EM3>POTENTIAL BLUEPRINTS</EM3>\\n" + "\\n\\n".join(bp_body_parts))

                if title_key in mission_items:
                    item_list = "\\n".join(f"- {name}" for name in mission_items[title_key])
                    sections.append(f"<EM3>ITEM REWARDS</EM3>\\n{item_list}")

                temporary_pools = temporary_blueprints.get(title_key, {}).get(desc_key, {})
                if temporary_pools:
                    temporary_parts = []
                    for system_name, by_label in sorted(temporary_pools.items()):
                        for pool_label, names in sorted(by_label.items()):
                            header = f"{system_name}, {pool_label}" if pool_label else system_name
                            temporary_parts.append(
                                f"<EM4>[{header}]</EM4>\\n" + "\\n".join(f"- {name}" for name in names)
                            )
                    sections.append("<EM3>TEMPORARY BLUEPRINT ACCESS</EM3>\\n" + "\\n\\n".join(temporary_parts))

                rentals_by_system = vehicle_rentals.get(title_key, {}).get(desc_key, {})
                if rentals_by_system:
                    rental_parts = []
                    for system_name, names in sorted(rentals_by_system.items()):
                        rental_parts.append(
                            f"<EM4>[{system_name}]</EM4>\\n" + "\\n".join(f"- {name}" for name in names)
                        )
                    sections.append("<EM3>VEHICLE RENTAL REWARDS</EM3>\\n" + "\\n\\n".join(rental_parts))

                details_block = "\\n".join(details_lines)
                if details_block:
                    sections.append(f"<EM3>MISSION DETAILS</EM3>\\n{details_block}")

                if any_variant_has_bp and has_blueprints and not all_variants_have_bp:
                    if bp_variant_names:
                        quoted = ", ".join(bp_variant_names)
                        if len(bp_variant_names) == 1:
                            sections.append(f"<EM4>? = only the {quoted} variant awards blueprints</EM4>")
                        else:
                            sections.append(f"<EM4>? = only the {quoted} variants award blueprints</EM4>")
                    else:
                        sections.append("<EM4>? = only some variants award blueprints</EM4>")

                new_text = "\\n\\n".join(sections)
                new_has_bp = "<EM3>POTENTIAL BLUEPRINTS</EM3>" in new_text
                existing = out.get(desc_key)
                if existing is None:
                    out[desc_key] = new_text
                elif new_has_bp and "<EM3>POTENTIAL BLUEPRINTS</EM3>" not in existing:
                    # Upgrade: an earlier title_key wrote this desc without a
                    # blueprint section; overwrite with the version that has
                    # one. Common when a desc loc-key is shared between a
                    # titles-without-pool contract and a title-with-pool one
                    # (e.g. bhg_bounty_desc_FPS_intro used by both
                    # FPS_Stanton [no pool] and the PAF contract [has pool]).
                    logger.debug(
                        f"Upgrading desc_key {desc_key!r} — earlier title wrote "
                        f"without blueprints, title_key {title_key!r} has them"
                    )
                    out[desc_key] = new_text
                else:
                    logger.debug(
                        f"Skipping shared desc_key {desc_key!r} for title_key {title_key!r}: "
                        f"already written by a prior title_key (likely a game-side data bug)"
                    )

        # Orphan pu-only desc cleanup. CIG runs two parallel mission-generation
        # wrappers on the same title: modern CareerContract blocks (which carry
        # BlueprintRewards and feed mission_blueprints) and older ContractLegacy
        # blocks (which point at pu_missions XMLs via missionBrokerEntry and award
        # no BP). The contractgen scan picks up both wrapper types, so desc_keys
        # from ContractLegacy variants are written to `out` without a POTENTIAL
        # BLUEPRINTS section even when their shared title is tagged [BP]. Drop
        # those orphan entries so the title's [BP] claim only attaches to bodies
        # that back it up.
        orphans_dropped = 0
        for _otk, _pu_descs in pu_title_to_descs.items():
            if _otk not in out:
                continue
            if "<EM4>[BP]</EM4>" not in out.get(_otk, ""):
                continue
            for _odk in _pu_descs:
                if _odk not in out:
                    continue
                if "<EM3>POTENTIAL BLUEPRINTS</EM3>" in out[_odk]:
                    continue
                del out[_odk]
                orphans_dropped += 1
        if orphans_dropped > 0:
            logger.info(f"Dropped {orphans_dropped} orphan pu-only descriptions (no BP section under [BP] title)")

        contractgen_desc_keys = {variant[3] for variants in contractgen_missions.values() for variant in variants}
        for desc_key, requirements in mission_nested_requirements.items():
            if desc_key in contractgen_desc_keys:
                continue
            nested_base_desc = out.get(desc_key, (loc or {}).get(desc_key))
            requirement_lines = _mission_requirement_lines(requirements)
            if nested_base_desc and requirement_lines:
                section = "<EM3>MISSION REQUIREMENTS</EM3>\\n" + "\\n".join(requirement_lines)
                out[desc_key] = f"{nested_base_desc}\\n\\n{section}"

        # Second pu_missions pass: aggregate XP values for titles the
        # contractgen scan couldn't extract XP for (e.g. templated titles
        # reusing one loc-key at many XP tiers, or ContractResult_CalculatedReward
        # missions like Covalex Interstellar hauling).
        pu_title_xps: dict[str, list[int]] = {}
        if pu_missions_dir.exists():
            for xml_file in pu_missions_dir.rglob("*.xml"):
                try:
                    root = ET.parse(xml_file).getroot()
                    title_attr = root.get("title", "")
                    desc_attr = root.get("description", "")
                    if not title_attr.startswith("@") or not desc_attr.startswith("@"):
                        continue
                    # Skip CIG sentinels — would otherwise append " [N XP]"
                    # onto LOC_UNINITIALIZED / LOC_PLACEHOLDER.
                    if _is_sentinel_loc_ref(title_attr) or _is_sentinel_loc_ref(desc_attr):
                        continue
                    title_key = title_attr.lstrip("@")
                    if not (loc or {}).get(title_key):
                        continue
                    xp = _extract_mission_xp(root, reputation_lookup)
                    if xp > 0:
                        pu_title_xps.setdefault(title_key, []).append(xp)
                except (ET.ParseError, Exception):
                    continue

        xp_tag_re = re.compile(r"<EM4>\[\d[\d,]*(?:[–\-]\d[\d,]*)?\s*XP\]</EM4>")
        for title_key, xps in pu_title_xps.items():
            base_title = (loc or {}).get(title_key)
            if not base_title:
                continue
            current = out.get(title_key, base_title)
            if xp_tag_re.search(current):
                continue
            unique_xp = sorted(set(xps))
            if len(unique_xp) == 1:
                current += f" <EM4>[{unique_xp[0]:,} XP]</EM4>"
            else:
                current += f" <EM4>[{min(unique_xp):,}\u2013{max(unique_xp):,} XP]</EM4>"
            out[title_key] = current
            mission_titles_augmented += 1

        logger.info(f"Augmented {mission_titles_augmented} mission titles with XP")
        _tick("Augmented missions with XP + blueprint rewards")

        # Mission XP coverage report
        titles_with_xp = {k for k in out if re.search(r"\[\d", out[k])}
        desc_keys = {k for k in out if k not in titles_with_xp}
        titles_skipped_no_xp = 0
        titles_skipped_reasons: dict[str, list[str]] = {
            "no_rep_data": [],
            "no_base_title": [],
        }
        if pu_missions_dir.exists():
            for xml_file in pu_missions_dir.rglob("*.xml"):
                try:
                    root = ET.parse(xml_file).getroot()
                    title_attr = root.get("title", "")
                    desc_attr = root.get("description", "")
                    if not title_attr.startswith("@") or not desc_attr.startswith("@"):
                        continue
                    title_key = title_attr.lstrip("@")
                    if title_key in out:
                        continue  # Already augmented
                    if title_key in contractgen_missions:
                        continue  # Handled by contract generator
                    titles_skipped_no_xp += 1
                    if _extract_mission_xp(root, reputation_lookup) <= 0:
                        titles_skipped_reasons["no_rep_data"].append(title_key)
                    elif not (loc or {}).get(title_key):
                        titles_skipped_reasons["no_base_title"].append(title_key)
                except Exception:
                    continue

        logger.info(
            f"Mission XP coverage: {len(titles_with_xp)} titles augmented, "
            f"{len(desc_keys)} descriptions augmented, "
            f"{titles_skipped_no_xp} titles skipped"
        )
        for reason, keys in titles_skipped_reasons.items():
            if keys:
                logger.info(f"  Skipped ({reason}): {len(keys)} — e.g. {', '.join(keys[:5])}")
        _append_mission_cooldowns(out, pu_missions_dir, loc or {}, mission_cooldowns)
        _append_mission_locations(out, loc or {}, mission_locations)
        _append_mission_detail_variants(out, loc or {}, mission_combat_encounters, "COMBAT ENCOUNTERS")
        _append_mission_detail_variants(out, loc or {}, mission_destinations, "POSSIBLE DESTINATIONS")
        _flush()
        return out

    def _gen_commodity_journal() -> tuple[dict[str, str], dict[str, str]]:
        logger.info("Processing crafting blueprints…")
        _flush()
        bp_dir = records / "crafting" / "blueprints" / "crafting"
        carryables_dir = scitem_dir / "carryables"
        out_c, out_j = scan_crafting_blueprints(bp_dir, carryables_dir, entity_names, loc)
        _tick("Generated commodity & journal enhancements")
        return out_c, out_j

    # ── Submit enabled generators to a thread pool ────────────────────────────
    gen_jobs: dict[str, Callable] = {}
    job_specs: list[tuple[str, str, Callable]] = [
        ("component_descs", "components", _gen_components),
        ("missile_enhancements", "missiles", _gen_missiles),
        ("ship_weapon_descs", "ship_weapons", _gen_ship_weapons),
        ("fps_weapon_descs", "fps_weapons", _gen_fps_weapons),
        ("fps_attachment_descs", "fps_attachments", _gen_fps_attachments),
        ("fps_armor_descs", "fps_armor", _gen_fps_armor),
        ("ship_descs", "ships", _gen_ships),
        ("ship_fuel_descs", "ship_fuel", _gen_ship_fuel),
        ("countermeasure_descs", "countermeasures", _gen_countermeasures),
        ("lifesupport_descs", "lifesupport", _gen_lifesupport),
        ("mission_rewards", "missions", _gen_missions),
    ]
    for enhancement_key, job_name, job_fn in job_specs:
        if _want(enhancement_key):
            gen_jobs[job_name] = job_fn
    if _want("commodity_crafting") or _want("journal"):
        gen_jobs["commodity_journal"] = _gen_commodity_journal

    outputs_by_key: dict[str, dict[str, str]] = {key: {} for key in ENHANCEMENT_OUTPUT_FILES}
    job_to_enhancement_key = {
        "components": "component_descs",
        "missiles": "missile_enhancements",
        "ship_weapons": "ship_weapon_descs",
        "fps_weapons": "fps_weapon_descs",
        "fps_attachments": "fps_attachment_descs",
        "fps_armor": "fps_armor_descs",
        "ships": "ship_descs",
        "ship_fuel": "ship_fuel_descs",
        "countermeasures": "countermeasure_descs",
        "lifesupport": "lifesupport_descs",
        "missions": "mission_rewards",
    }

    if gen_jobs:
        gen_workers = min(max_workers, len(gen_jobs))
        logger.info(f"Running {len(gen_jobs)} output generators in parallel (workers={gen_workers})…")
        _flush()
        results = _run_jobs_with_retry(gen_jobs, gen_workers, "gen")
        for name, result in results.items():
            if name in job_to_enhancement_key:
                outputs_by_key[job_to_enhancement_key[name]] = result
            elif name == "commodity_journal":
                out_commodities, out_journal = result
                outputs_by_key["commodity_crafting"] = out_commodities
                outputs_by_key["journal"] = out_journal

    # ── Apply loc-string workarounds for CIG data bugs ────────────────────────
    # XML patches we ran before this script realigned the enhancement
    # generator's bookkeeping, but the game reads contract Title/Description
    # pointers directly from Data.p4k at runtime — so a CIG bug where a
    # contract's Description points at the wrong loc key still misroutes the
    # in-game display. Appending the intended desc's content onto the loc key
    # the game actually reads works around that.
    if patches_dir is not None:
        try:
            from src.utils.dataforge_patcher import (
                apply_locstring_workarounds,
                load_locstring_workarounds,
            )

            workarounds = load_locstring_workarounds(patches_dir)
            if workarounds:
                total_applied = 0
                for out_dict in outputs_by_key.values():
                    total_applied += apply_locstring_workarounds(out_dict, workarounds)
                logger.info(f"Loc-string workarounds: {total_applied}/{len(workarounds)} applied")
                _flush()
        except ImportError:
            logger.debug("src.utils.dataforge_patcher unavailable; skipping workarounds")

    # ── Write output ──────────────────────────────────────────────────────────
    logger.info("Writing output files…")
    _flush()
    output_files = {
        file_name: "\n".join(f"{key}={value}" for key, value in sorted(outputs_by_key[enhancement_key].items()))
        for enhancement_key, file_name in ENHANCEMENT_OUTPUT_FILES.items()
        if _want(enhancement_key)
    }
    output_files[report_path.name] = json.dumps(
        {"tag_fallbacks": tag_fallbacks, "missing_flight_controllers": missing_flight_controllers}, indent=2
    )
    write_output_batch(output_dir, output_files)
    for enhancement_key, file_name in ENHANCEMENT_OUTPUT_FILES.items():
        if _want(enhancement_key):
            logger.info(f"Written {len(outputs_by_key[enhancement_key]):,} entries -> {output_dir / file_name}")

    fallback_count = sum(len(values) for values in tag_fallbacks.values())
    logger.info(f"Compatibility report: {fallback_count} unknown tag value(s) → {report_path}")

    total = sum(len(v) for k, v in outputs_by_key.items() if _want(k))
    logger.info(f"Done — {total:,} total stat entries written to {output_dir}")
    _tick("Wrote all output files")
    if _sink is not None:
        _sink.flush()


if __name__ == "__main__":
    base_ini = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_BASE_INI
    forge_dir = Path(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_FORGE_DIR
    main(base_ini, forge_dir)
