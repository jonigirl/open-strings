# Testing Guide — Open Strings

This guide explains how to run both manual and automated tests.

---

## Quick Start

### Manual Testing

Run the app (`uv run python src/main.py`) and work through the manual workflow in the section below.

### Automated Testing

```bash
# Install dependencies (includes dev group with pytest, pytest-qt, pytest-cov, etc.)
uv sync --all-groups

# Run all tests
uv run pytest tests/

# Run only critical tests
uv run pytest tests/ -m critical

# Run only unit tests (fast)
uv run pytest tests/ -m unit

# Run with HTML coverage report
uv run pytest tests/ --cov-report=html
```

All pytest settings (timeout, coverage, markers) are configured in `pyproject.toml` under `[tool.pytest.ini_options]`. No separate `pytest.ini` is needed.

CI runs the Windows suite with both the committed lockfile and the lowest
compatible direct dependency versions. To reproduce the minimum-version run,
use a disposable checkout: the sync changes its lockfile and environment.

```bash
uv sync --all-groups --resolution lowest-direct
uv run --locked --resolution lowest-direct python -m pytest tests/ -p no:xdist --tb=short -q --cov=src --cov-report=xml
```

Keep the resolution option on both commands so the test run does not switch
back to the default resolution.

---

## Test Structure

### Selected Test Files

Representative modules are listed below; the complete automated suite is in `tests/`.

| File                                    | What it covers                                                                    |
| --------------------------------------- | --------------------------------------------------------------------------------- |
| `test_core.py`                          | INI parsing, merging, StringEntry model, user INI management, stats integration   |
| `test_ini_parser.py`                    | INI source loading, settings integration, and exception paths                     |
| `test_string_table_model.py`            | `StringTableModel`: data roles, flags, sort, filter, signals, Qt model compliance |
| `test_channel_layout.py`                | Per-channel directory layout and isolation                                        |
| `test_dataforge_patcher.py`             | DataForge enhancement patching logic                                              |
| `test_entry_filter.py`                  | Entry filter matching                                                             |
| `test_extracted_modules.py`             | Extracted module integration                                                      |
| `test_edge_cases.py`                    | Empty/malformed INI input and formatter edge cases                                |
| `test_missions.py`                      | Mission key handling and prefix detection                                         |
| `test_pak_extraction.py`                | P4K extraction pipeline, DataForge cache, filtered-copy helper                    |
| `test_perf.py`                          | Performance utility helpers                                                       |
| `test_progress_sink.py`                 | Progress reporting                                                                |
| `test_retired_url_sources_migration.py` | Legacy URL source migration                                                       |
| `test_settings.py`                      | AppSettings persistence and defaults                                              |
| `test_updater.py`                       | Auto-update version checking                                                      |
| `test_user_cfg.py`                      | User config file handling                                                         |
| `test_user_ini_manager.py`              | User INI read/write                                                               |
| `test_version.py`                       | Version string parsing                                                            |
| `test_workers.py`                       | Qt worker thread signal contracts                                                 |
| `test_frontend_version_stamp.py`        | `Frontend_PU_Version` watermark behaviour (11 tests)                              |

### Markers

```bash
uv run pytest tests/ -m unit        # Fast, isolated unit tests
uv run pytest tests/ -m critical    # Must-pass before release
uv run pytest tests/ -m integration # File I/O and external tool tests
uv run pytest tests/ -m slow        # P4K extraction (large file ops)
uv run pytest tests/ -m regression  # Tests for previously found bugs
```

---

## Running Tests by Category

### Critical Path Tests (must pass before release)

```bash
uv run pytest tests/ -m critical
```

### Quick Smoke Test (run after small changes)

```bash
uv run pytest tests/test_core.py tests/test_ini_parser.py tests/test_string_table_model.py
```

### Full Test Suite (run before major releases)

```bash
uv run pytest tests/ --tb=short
```

---

## Manual Testing Workflow

### Local 1.6.1 Build Smoke Test

1. Launch `dist/OpenStrings/OpenStrings.exe` or install
   `dist/OpenStrings-1.6.1-Setup.exe`; confirm version 1.6.1. Local smoke builds may be unsigned or self-signed and are not release artifacts.
2. Open the Log tab and pop it out before starting generation. Select PTU in Config,
   confirm the installed game path, and run Generate Enhancements. The first run
   after updating regenerates enhancements; allow several minutes after any required
   extraction. Verify the dialog shows current phase messages and overall progress,
   including determinate progress while validating exported records and checking
   cached records, and that the log remains visible. The Enhancements tab and status
   bar show short activity summaries.
3. Confirm successful integrity validation and generation, then return the log to
   its tab. Check that earlier entries remain and appear only once. With all
   enhancement categories enabled, verify all 13 generated INIs are present.
4. Enable **Armor & Suits** and confirm an armor or helmet description shows
   damage reduction, temperature, radiation, and non-zero signature lines.
   Fractional reductions keep one decimal place. Confirm a ground vehicle
   description (for example the Cyclone) shows ship stats without flight speeds.
5. Check an FPS weapon with several fire modes (for example a rifle with auto and
   semi-auto). Differing rates are listed per mode.
6. Check mission descriptions with configured personal and abandonment cooldowns.
   Confirm personal cooldowns appear after successful completion even when the
   initial flag is off, and abandonment cooldowns appear when re-acceptance is
   allowed. Record variations and compare the configured values with mission
   repopulation after completion versus abandonment; the game has no native timer
   display. Also check temporary blueprint access and vehicle rentals: temporary
   access must not be labelled as permanent ownership, and rentals must include duration.
   For missions with the relevant records, verify rank requirements, static
   availability, combat encounter summaries, and possible destination pools. Confirm
   completed-contract prerequisite lists are absent after regeneration. Treat pool
   contents as candidates, not guaranteed spawns or routes.
   With a compatible LIVE 1.6.0 DataForge cache, confirm mission enhancements
   regenerate without re-extraction. On representative ship, ground, and hauling
   contracts, check that the old `Enemies` line is gone, classified hostile ships
   and NPCs appear separately, and cargo or recipient ships are not listed as
   hostile. Check ranges and the `+` suffix where the records define alternatives
   or respawns; these are estimates, not guaranteed in-game totals.
7. Disable a category and regenerate. Confirm it does not force a full rebuild,
   then re-enable it and confirm current output returns with saved overrides intact.
8. Start a tool download from Config and press Esc or Cancel. The dialog shows
   "Cancelling…" and closes once the download stops. For transient server errors,
   confirm retry progress and distinguishable server-error guidance.
9. Select each body font, including Segoe UI, and confirm the selection takes effect and persists after restart. Confirm Default follows Windows light/dark appearance and refreshes when it changes; explicit Light and Dark remain fixed. Check enhancement category states are readable as Ready, Missing, or Off without relying on color.
10. Restore a backup from the active channel. Confirm the current `global.ini` is backed up first and an unrelated INI file cannot be selected as a backup.
11. Apply to Game and confirm its progress dialog stays responsive. If an enabled source is missing, decline the warning and confirm no game file is written.
12. Close the app during a long background operation. If the worker has not stopped after the wait timeout, confirm the app remains open and can be closed after the task finishes.
13. Resize the window and test at common Windows display-scaling settings. Confirm Config and Enhancements content remains reachable and text is legible, the category displays `Armor & Suits` literally, and descriptions wrap without clipping; record the smallest usable window size.
14. Switch between Basic and Advanced. In Basic, search keys and values, filter by category, edit a row and Apply. Confirm Clear Filters is visible and resets search and category. In Advanced, confirm all per-column filters and secondary actions return; restart and verify the chosen view persists.
15. Install the same build over an existing installation. Confirm the previous uninstall finishes before files are replaced, Setup completes, and the new uninstall entry points to an existing `unins000.exe`. Verify user edits and backups remain.
16. Export an Applied loc-pack and a Shared loc-pack. Confirm both ZIPs contain `README.txt` at the root and `<channel>\data\Localization\english\global.ini` under the active channel's folder. The readme should name that channel and explain how to copy the extracted `data` folder, back up an existing file, and undo the change. Applied packages the current applied file, including its user edits. Shared includes base localization and enabled enhancements but excludes `user.ini` edits and the Open Strings version stamp. Confirm game files and source INIs remain unchanged. If an enabled enhancement file is missing, Shared export must fail clearly without creating a partial ZIP.
17. For selected LIVE in-game rendering checks, deliberately Apply with a backup first, then inspect representative ship, component/weapon, armor, mission, and commodity enhancements. Restore the verified backup afterward and confirm the original game file is restored.
18. Test optional "My edits and backups" cleanup only with a disposable user-data folder; verify unrelated shared files remain untouched.
19. In Advanced view, edit **Menu Heading**, then click **Reset**. Confirm it matches the active channel's stock heading and persists after restarting. The **Show Open Strings version** setting should be unchanged.
20. Open the **About** tab. Confirm the title shows the installed version and the feature summary is current. The old subtitle, fork notice, project introduction, and acknowledgements should not appear.

Repeat the generation checks on LIVE separately. Each channel has its own cache
and requires its own first-run rebuild. Do not apply to the game during initial
smoke testing unless you also intend to test backup and restore behavior.

### 1. First Run Test (ensure no crashes on startup)

```bash
uv run python src/main.py
```

**Expected**: App launches cleanly, loads base file, displays table.

### 2. Core Features Test

- Load base file
- Verify the table loads the installed game's localization entries (counts vary by patch)
- Filter by category (Ships, Gear, Missions)
- Search for key (e.g., "shield")
- Edit an entry
- Apply to game
- Verify backup created
- Restart app and verify edit persists

**Time**: ~15 minutes

### 3. Enhancement Generation Test

1. Set game path in Config tab
2. Click **Generate Enhancements** in the Enhancements tab
3. Allow 30 minutes or longer for initial extraction; monitor exporter progress,
   export integrity validation, and cache health checking as separate phases.
4. Verify enhancement INI files in `Documents\Open Strings\<channel>\cache\`:
   - `ships_desc_enhancements.ini`
   - `components_desc_enhancements.ini`
   - `ship_weapons_desc_enhancements.ini`
   - `fps_weapons_desc_enhancements.ini`
   - `fps_attachments_enhancements.ini`
   - `fps_armor_enhancements.ini`
   - `ship_fuel_enhancements.ini`
   - `countermeasure_enhancements.ini`
   - `lifesupport_enhancements.ini`
   - `mission_rewards_enhancements.ini`
   - `commodity_crafting_enhancements.ini`
   - `journal_enhancements.ini`
   - `missile_enhancements.ini`
5. Search for `vehicle_Desc` and verify entries show stats (e.g., "Max Speed: 210 m/s")

**Time**: First extraction can take tens of minutes; generation from a current cache is shorter.

### 4. Layered Merge And Persistence Test

1. Load base localization and generate the enabled enhancement categories.
2. Pick an enhanced row and enter an example customization in **Custom Value**.
3. Confirm **Default Value** remains stock and **Current Value** shows the generated layer.
4. Restart the app and confirm the saved customization remains.

**Time**: ~5 minutes

### 5. Error Handling Test

1. Test against an invalid game-installation path in an isolated test configuration.
2. Request extraction and verify a readable failure appears in the log/status display.
3. Confirm the failure does not activate a partial extraction or overwrite existing edits.
4. Return to a valid installation and verify a retry can succeed.

**Time**: ~5 minutes

### 6. Extended Stability Test

- Keep app open for 15+ minutes
- Perform multiple edits (at least 5)
- Filter, search, apply multiple times
- Monitor console for errors (none should appear)
- Restart app and verify all edits persisted

**Time**: ~20 minutes

---

## Test Coverage

Coverage is measured automatically on every test run. GUI modules have Qt-based regression tests where practical and are supplemented by the manual workflow in this guide. `TESTPLAN.md` is a retired 1.0-era archive and is not a current test source.

### Current Coverage

| Area           | Current expectation         |
| -------------- | --------------------------- |
| Full suite     | `uv run pytest` passes      |
| Coverage floor | 83% (`--cov-fail-under=83`) |

Test counts and coverage naturally change as code and tests evolve; use the latest
full-suite result rather than a fixed development snapshot.

Coverage is uploaded as a `coverage.xml` artifact on every CI run (30-day retention).

---

## Debugging Failed Tests

### If a unit test fails:

1. **Read the error message** - it usually tells you exactly what's wrong

   ```bash
   pytest tests/test_core.py::TestMerging::test_merge_multiple_sources_respects_order -v
   ```

2. **Check the assertion** - look at the line number in the traceback

   ```python
   # Example: assert result['key2'] == 'contracts_value2' failed
   # Means the merge order wasn't respected
   ```

3. **Add debugging output**:

   ```bash
   pytest tests/test_core.py -v -s  # -s shows print() output
   ```

4. **Run just one test class**:
   ```bash
   pytest tests/test_core.py::TestMerging -v
   ```

### If a manual test fails:

1. **Note exact reproduction steps**
   - Check Log Tab for error messages or exceptions
2. **Check settings** in `%APPDATA%\Joni Hayes\Open Strings\settings.json`
3. **Check user data** in `Documents\Open Strings\<channel>\` and the DataForge cache in `%LOCALAPPDATA%\Open Strings\<channel>\cache\dataforge`
4. **Check backup files** to see what was written to game

---

## Continuous Testing

### Before Each Commit

```bash
# Quick validation
pytest tests/test_core.py -v --tb=short
```

### Before Each Release

```bash
# Full suite + coverage
pytest tests/ -v --cov=src --cov-report=html --cov-report=term
```

---

## Known Issues & Workarounds

### Issue: "ModuleNotFoundError: No module named 'src'"

**Solution**: Run pytest from the project root using `uv run`:

```bash
cd C:\path\to\open-strings
uv run pytest tests/
```

### Issue: "ImportError: cannot import name 'StringEntry'"

**Solution**: Ensure `src/` is in Python path:

```bash
# Run from the repository root; pyproject.toml configures `pythonpath = ["."]`.
uv run pytest tests/ -q
```

### Issue: P4K extraction tests fail (tools not in assets/)

**Solution**: These tests are mocked and don't require real tools. If you see:

```
FileNotFoundError: unp4k.exe not found
```

This is expected and tested in `TestDataForgeExtraction::test_extract_dataforge_handles_missing_tools`.

### Issue: Tests timeout

**Solution**: Some P4K extraction tests can be slow. Skip them:

```bash
pytest tests/ -v -m "not slow"
```

---

## Patch Testing — After Each Star Citizen Update

After CIG releases a patch, run this workflow to catch any enhancements breakage before users report it.

### 1. Extract and regenerate

1. Open the app → Enhancements tab → **Extract DataForge from P4K** (wait for completion)
2. Click **Generate Enhancements** and watch the log for `WARNING` lines

A warning like:

```
cooler: 0 enhancements generated despite 42 loc-key matches — DataForge XML structure may have changed
```

means CIG restructured that component's XML. The relevant `enhancements_*` function in
`scripts/generate_enhancements_ini.py` needs updating.

### 2. Audit attribute changes

Run the audit script to diff DataForge XML attributes against the previous patch snapshot:

```powershell
# First patch after adding the script — no previous snapshot yet:
uv run python scripts/audit_dataforge_attrs.py

# Subsequent patches — diff against the previous version's snapshot:
uv run python scripts/audit_dataforge_attrs.py --diff "$env:USERPROFILE\Documents\Open Strings\cache\dataforge_attrs_<prev_version>.txt"
```

Output flags:

- `← NOT YET HANDLED — review needed`: CIG added a new attribute. Open the relevant `enhancements_*` function and decide whether to surface it as a stat line.
- `← was being read` + listed under **REMOVED**: the XML was restructured and your parser is silently reading nothing. Fix immediately.
- `← already handled`: no action needed.

Snapshots are written to `Documents\Open Strings\cache\dataforge_attrs_<version>.txt` and `dataforge_attrs_latest.txt`.

### 3. Spot-check in the app

For any component category that had changes:

1. Search for a known item (e.g., `item_DescQDRV_ARCC_S03_Echo`) in the table
2. Verify the stats block is present and the numbers look plausible
3. Check the log tab for any `sync_key_variants: conflict` warnings on enhancement keys — these indicate a new `_SCItem` variant pattern that may need investigation
4. Verify that components with new `Class:` or `Item Type:` metadata have a compact
   bracket name tag; unfamiliar values should use the generator's fallback token
   instead of silently losing their tag.

### 4. Run the automated suite

```bash
uv run pytest tests/ --tb=short
```

The full suite must pass and meet the configured coverage threshold before
considering the patch verified.

---

## Adding New Tests

When adding new features, add tests:

1. **Decide: Unit or Integration?**
   - Unit: No file I/O, no external tools, fast (<100ms)
   - Integration: Uses real files, external tools, slower

2. **Add to appropriate file**:
   - Core logic → `test_core.py`
   - INI parser paths → `test_ini_parser.py`
   - P4K/stats → `test_pak_extraction.py`
   - `StringTableModel` (data roles, sort, filter, signals) → `test_string_table_model.py`
   - New GUI widget → create `tests/test_<widget_name>.py`, use `qtbot` and `qtmodeltester` fixtures from `pytest-qt`

3. **Follow the pattern**:

   ```python
   class TestNewFeature:
       @pytest.mark.unit
       def test_something_works(self):
           """Test description"""
           # Arrange
           input_data = {"key": "value"}

           # Act
           result = some_function(input_data)

           # Assert
           assert result == expected_value
   ```

4. **Run and verify**:
   ```bash
   pytest tests/test_core.py::TestNewFeature -v
   ```

---

## Test Results Template

Use this template to document test runs:

````markdown
# Test Results - [Version] - [Date]

**Tester**: [Name]  
**Environment**: Windows, Python 3.12+, PyQt6

## Automated Tests

```bash
uv run pytest -q tests/ --tb=short
```
````

**Results**:

- Total: \_\_ tests
- Passed: \_\_ ✓
- Failed: \_\_ ✗
- Skipped: \_\_

**Failed Tests**:
(List any failures with reproduction steps)

## Manual Tests

**Checklist**: [Manual Testing Workflow](TESTING.md#manual-testing-workflow)
**Checks Performed**: [List applicable checks]
**Passed**: \*\*  
**Failed**: \*\*

## Critical Path Tests

- [x] Application startup
- [x] Data loading
- [x] Multi-source merge
- [x] Stats generation
- [x] Apply to game
- [x] Backup/restore
- [ ] Clear localization

## Summary

- **Overall Status**: ✓ PASS / ✗ FAIL
- **Ready for Release**: YES / NO
- **Notes**:

````

---

## CI/CD

Tests run automatically on every push via GitHub Actions (`.github/workflows/ci.yml`):

- **Lint job** (`ubuntu-latest`): ruff lint + format check, mypy type check
- **Test job** (`windows-latest`): full pytest suite with coverage; uploads `coverage.xml` artifact (30-day retention)

Both jobs use uv caching (`uv.lock`) to keep run times fast.

To reproduce a CI failure locally:

```bash
# Lint (what CI runs)
uv run ruff check .
uv run ruff format --check .
uv run python -m mypy src/ scripts/generate_enhancements_ini.py

# Highest dependency resolution (use a disposable checkout)
uv sync --all-groups --resolution highest
uv run --locked --resolution highest python -m pytest tests/ -p no:xdist --tb=short -q --cov=src --cov-report=xml

# Lowest compatible direct dependencies (use a disposable checkout)
uv sync --all-groups --resolution lowest-direct
uv run --locked --resolution lowest-direct python -m pytest tests/ -p no:xdist --tb=short -q --cov=src --cov-report=xml
```

---

## Questions?

- **Can't run tests?** Check `pytest --version` and ensure it's installed
- **Test import errors?** Run from the repository root and check `[tool.pytest.ini_options]` in `pyproject.toml`.
- **Need help writing tests?** Look at existing tests in `test_core.py` for examples
- **Found a bug?** Add a regression test that reproduces it, then fix the bug

---

**Last Updated**: 2026-12-22
**For Version**: 1.6.1
````
