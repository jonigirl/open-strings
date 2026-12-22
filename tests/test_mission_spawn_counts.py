"""Tests for mission hostile/non-hostile spawn counts in generate_enhancements_ini."""

from __future__ import annotations

import importlib.util
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SCRIPT_PATH = Path(__file__).parent.parent / "scripts" / "generate_enhancements_ini.py"


@pytest.fixture(scope="module")
def gen_module():
    spec = importlib.util.spec_from_file_location("generate_enhancements_ini_test_spawn_counts", _SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _ship_property(variable: str, group_name: str, slots: list[list[int]]) -> str:
    slot_xml = "".join(
        "<SpawnDescription_ShipOptions><options>"
        + "".join(f'<SpawnDescription_Ship concurrentAmount="{amount}" weight="1"/>' for amount in options)
        + "</options></SpawnDescription_ShipOptions>"
        for options in slots
    )
    return (
        f'<MissionProperty missionVariableName="{variable}"><value><MissionPropertyValue_ShipSpawnDescriptions>'
        f'<spawnDescriptions><SpawnDescription_ShipGroup Name="{group_name}"><ships>{slot_xml}</ships>'
        "</SpawnDescription_ShipGroup></spawnDescriptions></MissionPropertyValue_ShipSpawnDescriptions></value>"
        "</MissionProperty>"
    )


def _npc_property(variable: str, group_name: str, options: list[tuple[int, int, int, int]], allied: str = "0") -> str:
    option_xml = "".join(
        '<SpawnDescription_NPCOption weight="1"><autoSpawnSettings '
        f'minGroupSize="{min_size}" maxGroupSize="{max_size}" maxConcurrentSpawns="{concurrent}" '
        f'maxSpawns="{spawns}" missionAlliedMarker="{allied}"/></SpawnDescription_NPCOption>'
        for min_size, max_size, concurrent, spawns in options
    )
    return (
        f'<MissionProperty missionVariableName="{variable}"><value><MissionPropertyValue_NPCSpawnDescriptions>'
        f'<spawnDescriptions><SpawnDescription_NPC_Group Name="{group_name}"><options>{option_xml}</options>'
        "</SpawnDescription_NPC_Group></spawnDescriptions></MissionPropertyValue_NPCSpawnDescriptions></value>"
        "</MissionProperty>"
    )


def _counts(gen_module, body: str):
    return gen_module._extract_spawn_counts(ET.fromstring(f"<Contract>{body}</Contract>"))


def test_alternative_ship_options_produce_range(gen_module):
    counts = _counts(gen_module, _ship_property("MissionTargets_BP", "Target", [[2, 4]]))
    assert counts.hostile_ships == gen_module.CountRange(2, 4)


def test_multiple_ship_slots_add(gen_module):
    counts = _counts(gen_module, _ship_property("MissionTargets_BP", "Target", [[1], [3], [1, 2]]))
    assert counts.hostile_ships == gen_module.CountRange(5, 6)


def test_alternative_npc_options_produce_range(gen_module):
    body = _npc_property("BP_SpawnDescriptions", "Enemy Soldier", [(1, 1, 3, 3), (2, 5, 1, 1)])
    counts = _counts(gen_module, body)
    assert counts.hostile_npcs == gen_module.CountRange(3, 5)
    assert counts.hostile_ships == gen_module.CountRange()


def test_respawning_npcs_are_open_ended(gen_module):
    counts = _counts(gen_module, _npc_property("BP_SpawnDescriptions", "Hostile Guards", [(1, 2, 2, -1)]))
    assert counts.hostile_npcs == gen_module.CountRange(2, 2, open_ended=True)
    assert str(counts.hostile_npcs) == "2+"
    assert str(gen_module.CountRange(2, 3, open_ended=True)) == "2-3+"


def test_npc_name_count_used_without_spawn_settings(gen_module):
    root = ET.fromstring('<Contract><SpawnDescription_NPC_Group Name="Enemy Soldier x 3"/></Contract>')
    assert gen_module._extract_spawn_counts(root).hostile_npcs == gen_module.CountRange(3, 3)


def test_allied_npcs_are_non_hostile(gen_module):
    counts = _counts(gen_module, _npc_property("BP_SpawnDescriptions", "Crew", [(2, 2, 1, 1)], allied="1"))
    assert counts.hostile_npcs == gen_module.CountRange()
    assert counts.non_hostile_npcs == gen_module.CountRange(2, 2)


def test_unclassified_npc_groups_are_excluded(gen_module):
    counts = _counts(gen_module, _npc_property("BP_SpawnDescriptions", "Crew", [(2, 2, 1, 1)]))
    assert counts == gen_module.SpawnCounts()


def test_npc_combat_roles_are_hostile(gen_module):
    body = _npc_property("BP_SpawnDescriptions", "Techie, CQC, Soldier x 1 - SC_A", [(1, 1, 1, 1)])
    body += _npc_property("BP_SpawnDescriptions", "Sniper x 2", [(2, 2, 2, 2)])
    assert _counts(gen_module, body).hostile_npcs == gen_module.CountRange(3, 3)


def test_cargo_and_recipient_ships_are_not_hostile(gen_module):
    body = (
        _ship_property("CargoShip_BP", "Hauler", [[2]])
        + _ship_property("RecipientShip_BP", "Receiver", [[1]])
        + _ship_property("Ambush_BP", "Attackers", [[3]])
    )
    counts = _counts(gen_module, body)
    assert counts.hostile_ships == gen_module.CountRange(3, 3)
    assert counts.non_hostile_ships == gen_module.CountRange(3, 3)


def test_hostile_variable_wins_over_friendly_tokens(gen_module):
    body = _ship_property("SupportAttackedShip_HostileShipSpawnDescriptions_BP", "Ships", [[2]]) + _ship_property(
        "EscortShipFromLandingArea_InterdictionShips_BP", "Ships", [[3]]
    )
    assert _counts(gen_module, body).hostile_ships == gen_module.CountRange(5, 5)


def test_unclassified_ship_groups_are_excluded(gen_module):
    counts = _counts(gen_module, _ship_property("SpawnDescriptions_BP", "Ships", [[4]]))
    assert counts == gen_module.SpawnCounts()


def test_spawn_count_lines_omit_empty_and_span_variants(gen_module):
    CountRange = gen_module.CountRange
    first = gen_module.SpawnCounts(hostile_ships=CountRange(2, 2), non_hostile_npcs=CountRange(1, 1))
    second = gen_module.SpawnCounts(hostile_ships=CountRange(4, 4), hostile_npcs=CountRange(2, 2, open_ended=True))
    assert gen_module.SpawnCounts.spanning([first, second]).lines() == [
        "<EM4>Hostile ships:</EM4> 2-4",
        "<EM4>Hostile NPCs:</EM4> 0-2+",
        "<EM4>Non-hostile NPCs:</EM4> 0-1",
    ]


def test_combat_encounter_sums_ship_slots(gen_module):
    prop = ET.fromstring(_ship_property("MissionTargets_BP", "Target", [[1], [3]]))
    assert gen_module._mission_spawn_group_lines((prop,), {}) == ("Target (4 ships)",)


def test_sibling_contract_spawns_do_not_leak(gen_module, tmp_path):
    forge = tmp_path / "forge"
    contractgen_dir = forge / "raw" / "libs" / "foundry" / "records" / "contracts" / "contractgenerator"
    contractgen_dir.mkdir(parents=True)
    (contractgen_dir / "bounty.xml").write_text(
        f"""
        <Root>
          <ContractGeneratorHandler_List debugName="Bounty_Stanton">
            <propertyOverrides>{_ship_property("MissionTargets_BP", "Target", [[1, 2]])}</propertyOverrides>
            <Contract debugName="Easy">
              <ContractStringParam param="Title" value="@easy_title" />
              <ContractStringParam param="Description" value="@easy_desc" />
            </Contract>
            <Contract debugName="Hard">
              <ContractStringParam param="Title" value="@hard_title" />
              <ContractStringParam param="Description" value="@hard_desc" />
              <propertyOverrides>
                {_ship_property("MissionTargets_BP", "Target", [[3]])}
                {_ship_property("Reinforcements_BP", "Wave", [[2], [2]])}
              </propertyOverrides>
            </Contract>
          </ContractGeneratorHandler_List>
        </Root>
        """,
        encoding="utf-8",
    )
    base_ini = tmp_path / "base.ini"
    base_ini.write_text(
        "easy_title=Easy\neasy_desc=Easy description\nhard_title=Hard\nhard_desc=Hard description\n",
        encoding="utf-8",
    )

    gen_module.main(base_ini, forge, categories={"mission_rewards"}, max_workers=1)

    output = gen_module.parse_ini(tmp_path / "mission_rewards_enhancements.ini")
    assert re.search(r"Hostile ships:</EM4> 1-2(?!\d)", output["easy_desc"])
    assert re.search(r"Hostile ships:</EM4> 7(?!\d)", output["hard_desc"])
    assert "Enemies" not in output["easy_desc"]


def _write_template_fixture(tmp_path: Path, contracts: str) -> Path:
    forge = tmp_path / "forge"
    contracts_dir = forge / "raw" / "libs" / "foundry" / "records" / "contracts"
    (contracts_dir / "contractgenerator").mkdir(parents=True)
    (contracts_dir / "contracttemplates").mkdir()
    (contracts_dir / "contracttemplates" / "clearcrimestat.xml").write_text(
        f"""
        <ContractTemplate __ref="tmpl-1">
          <missionProperties>
            {_ship_property("SatelliteShip_BP", "Hostile Guard", [[2]])}
            {_npc_property("SatelliteNPCs_BP", "Hostile Soldier", [(3, 3, 3, 3)])}
          </missionProperties>
        </ContractTemplate>
        """,
        encoding="utf-8",
    )
    (contracts_dir / "contractgenerator" / "ruto.xml").write_text(
        f'<Root><ContractGeneratorHandler_List debugName="Ruto_Stanton">{contracts}</ContractGeneratorHandler_List></Root>',
        encoding="utf-8",
    )
    base_ini = tmp_path / "base.ini"
    base_ini.write_text("ruto_title=Ruto\nruto_desc=Ruto description\n", encoding="utf-8")
    return base_ini


def test_template_only_spawns_are_counted(gen_module, tmp_path):
    base_ini = _write_template_fixture(
        tmp_path,
        """
        <Contract debugName="Ruto_ClearCrimestat" template="tmpl-1">
          <ContractStringParam param="Title" value="@ruto_title" />
          <ContractStringParam param="Description" value="@ruto_desc" />
        </Contract>
        """,
    )

    gen_module.main(base_ini, tmp_path / "forge", categories={"mission_rewards"}, max_workers=1)

    output = gen_module.parse_ini(tmp_path / "mission_rewards_enhancements.ini")
    assert re.search(r"Hostile ships:</EM4> 2(?!\d)", output["ruto_desc"])
    assert re.search(r"Hostile NPCs:</EM4> 3(?!\d)", output["ruto_desc"])


def test_contract_property_overrides_template(gen_module, tmp_path):
    base_ini = _write_template_fixture(
        tmp_path,
        f"""
        <Contract debugName="Ruto_ClearCrimestat" template="tmpl-1">
          <ContractStringParam param="Title" value="@ruto_title" />
          <ContractStringParam param="Description" value="@ruto_desc" />
          <propertyOverrides>{_ship_property("SatelliteShip_BP", "Hostile Guard", [[5]])}</propertyOverrides>
        </Contract>
        """,
    )

    gen_module.main(base_ini, tmp_path / "forge", categories={"mission_rewards"}, max_workers=1)

    output = gen_module.parse_ini(tmp_path / "mission_rewards_enhancements.ini")
    assert re.search(r"Hostile ships:</EM4> 5(?!\d)", output["ruto_desc"])
    assert re.search(r"Hostile NPCs:</EM4> 3(?!\d)", output["ruto_desc"])
