from __future__ import annotations

import builtins
import importlib.util
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest
from src.utils import enhancement_formatters
from src.utils.app_constants import ENHANCEMENTS_FILES

pytestmark = pytest.mark.unit

_SCRIPT_PATH = Path(__file__).parent.parent / "scripts" / "generate_enhancements_ini.py"


@pytest.fixture(scope="module")
def gen_module():
    spec = importlib.util.spec_from_file_location("generate_enhancements_ini_contract_test", _SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _xml(s: str) -> ET.Element:
    return ET.fromstring(s)


def _write_mission_location_records(
    records_dir: Path,
    localities: dict[str, tuple[str, ...]],
    star_names: dict[str, str],
) -> None:
    starmap_dir = records_dir / "starmap"
    locality_dir = records_dir / "missiondata" / "pu_missionlocality"
    starmap_dir.mkdir(parents=True, exist_ok=True)
    locality_dir.mkdir(parents=True, exist_ok=True)

    for location_ref, name_key in star_names.items():
        (starmap_dir / f"{location_ref}.xml").write_text(
            f'<StarMap __ref="{location_ref}" name="@{name_key}" />',
            encoding="utf-8",
        )

    for locality_ref, location_refs in localities.items():
        references = "".join(f'<Reference value="{location_ref}" />' for location_ref in location_refs)
        (locality_dir / f"{locality_ref}.xml").write_text(
            f'<MissionLocality __ref="{locality_ref}"><availableLocations>{references}</availableLocations></MissionLocality>',
            encoding="utf-8",
        )


def _write_mission_tag_records(records_dir: Path, tags: dict[str, str]) -> None:
    tag_dir = records_dir / "tagdatabase"
    tag_dir.mkdir(parents=True, exist_ok=True)
    for tag_ref, tag_name in tags.items():
        (tag_dir / f"{tag_ref}.xml").write_text(
            f'<Tag __ref="{tag_ref}" tagName="{tag_name}" />',
            encoding="utf-8",
        )


def test_enhancement_output_map_matches_app_constants(gen_module):
    assert gen_module.ENHANCEMENT_OUTPUT_FILES == ENHANCEMENTS_FILES


def test_documents_dir_non_windows_skips_winreg(gen_module, monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setattr(gen_module, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(gen_module.Path, "home", lambda: home)
    original_import = builtins.__import__

    def reject_winreg(name, *args, **kwargs):
        if name == "winreg":
            raise AssertionError("winreg must not be imported on non-Windows")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", reject_winreg)

    assert gen_module._get_documents_dir() == home / "Documents"


def test_documents_dir_windows_registry_success_closes_key(gen_module, monkeypatch, tmp_path):
    key = object()
    registry_root = object()
    documents = tmp_path / "User Documents"
    closed_keys = []
    fake_winreg = SimpleNamespace(
        HKEY_CURRENT_USER=registry_root,
        OpenKey=lambda root, path: key,
        QueryValueEx=lambda opened_key, name: (str(documents), 0),
        CloseKey=closed_keys.append,
    )
    monkeypatch.setattr(gen_module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setitem(sys.modules, "winreg", fake_winreg)

    assert gen_module._get_documents_dir() == documents
    assert closed_keys == [key]


def test_documents_dir_windows_registry_oserror_falls_back(gen_module, monkeypatch, tmp_path):
    home = tmp_path / "home"

    def fail_open_key(root, path):
        raise OSError("registry unavailable")

    fake_winreg = SimpleNamespace(
        HKEY_CURRENT_USER=object(),
        OpenKey=fail_open_key,
        QueryValueEx=lambda key, name: ("unused", 0),
        CloseKey=lambda key: None,
    )
    monkeypatch.setattr(gen_module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(gen_module.Path, "home", lambda: home)
    monkeypatch.setitem(sys.modules, "winreg", fake_winreg)

    assert gen_module._get_documents_dir() == home / "Documents"


@pytest.mark.parametrize("class_names", [("Example", "Variant"), ("Primary", "Example")])
def test_scitem_sidecars_preserve_entities_without_ancillary_pollution(gen_module, tmp_path, class_names):
    canonical = "libs/foundry/records/entities/scitem/example.xml"
    for filename, name, ref, display, record_type in [
        ("example.xml", class_names[0], "primary", "Primary", "EntityClassDefinition"),
        ("uuid.xml", class_names[1], "variant", "Variant", "SEntityClassDefinition"),
        ("ancillary.xml", "Example", "ancillary", "Unwanted", "UseChannelArchetype"),
    ]:
        (tmp_path / filename).write_text(
            f'<EntityClassDefinition.{name} __path="{canonical}" __ref="{ref}" __type="{record_type}">'
            f'<Localization Name="@{display}"/>'
            '<SAmmoContainerComponentParams ammoParamsRecord="ammo" maxAmmoCount="5"/>'
            f"</EntityClassDefinition.{name}>",
            encoding="utf-8",
        )
    (tmp_path / "empty.xml").write_text(
        '<EntityClassDefinition.Empty __type="EntityClassDefinition" __ref="empty"/>', encoding="utf-8"
    )
    magazines, names, filenames, tags = gen_module.build_scitem_lookups(tmp_path)
    assert names == {"primary": "Primary", "variant": "Variant"}
    assert filenames == {class_names[0].lower(): "Primary", class_names[1].lower(): "Variant", "example": "Primary"}
    assert magazines == {name: ("ammo", "5") for name in class_names}
    assert tags == {}


def test_controller_sidecar_uses_original_record_name(gen_module, tmp_path):
    (tmp_path / "uuid.xml").write_text(
        '<EntityClassDefinition.Controller_Flight_Variant __type="EntityClassDefinition" '
        '__path="libs/foundry/records/entities/scitem/ships/controller/controller_flight_example.xml">'
        '<IFCSParams scmSpeed="330"/></EntityClassDefinition.Controller_Flight_Variant>',
        encoding="utf-8",
    )
    assert set(gen_module.build_controller_lookup(tmp_path)) == {"variant"}


def test_carryable_sidecar_resolves_resources_from_canonical_path(gen_module, tmp_path):
    (tmp_path / "uuid.xml").write_text(
        '<EntityClassDefinition.Example __type="EntityClassDefinition" '
        '__path="libs/foundry/records/entities/scitem/carryables/commodity_metal_iron.xml">'
        '<Resource resource="material"/></EntityClassDefinition.Example>',
        encoding="utf-8",
    )
    (tmp_path / "ancillary.xml").write_text(
        '<ResourceType.Example __type="ResourceType" '
        '__path="libs/foundry/records/entities/scitem/carryables/commodity_metal_gold.xml">'
        '<Resource resource="material"/></ResourceType.Example>',
        encoding="utf-8",
    )
    assert gen_module._build_uuid_to_commodity({"material"}, tmp_path) == {"material": "iron"}


def test_enhancement_output_files_have_expected_suffix(gen_module):
    for file_name in gen_module.ENHANCEMENT_OUTPUT_FILES.values():
        assert file_name.endswith("_enhancements.ini")


def test_output_batch_restores_prior_files_when_publish_fails(gen_module, tmp_path, monkeypatch):
    first = tmp_path / "first.ini"
    second = tmp_path / "second.ini"
    first.write_text("old-first", encoding="utf-8")
    second.write_text("old-second", encoding="utf-8")
    original_replace = os.replace

    def fail_second_staged_publish(source, target):
        if Path(source).name == "second.ini" and Path(source).parent.name.startswith(".enhancements-"):
            raise OSError("publish failed")
        return original_replace(source, target)

    monkeypatch.setattr(gen_module.os, "replace", fail_second_staged_publish)

    with pytest.raises(OSError, match="publish failed"):
        gen_module.write_output_batch(tmp_path, {"first.ini": "new-first", "second.ini": "new-second"})

    assert first.read_text(encoding="utf-8") == "old-first"
    assert second.read_text(encoding="utf-8") == "old-second"


@pytest.mark.parametrize(
    "formatter_call",
    [
        lambda m, r: m.enhancements_shield(r),
        lambda m, r: m.enhancements_missile(r),
        lambda m, r: m.enhancements_radar(r),
        lambda m, r: m.enhancements_cooler(r),
        lambda m, r: m.enhancements_powerplant(r),
        lambda m, r: m.enhancements_quantum_drive(r),
        lambda m, r: m.enhancements_mission(r, {}),
        lambda m, r: m.enhancements_weapon(r, {}, None),
        lambda m, r: m.enhancements_fps_attachment(r),
        lambda m, r: m.enhancements_fps_armor(r),
        lambda m, r: m.enhancements_ship_fuel(r),
        lambda m, r: m.enhancements_countermeasure(r),
        lambda m, r: m.enhancements_lifesupport(r),
        lambda m, r: m.enhancements_ship_dataforge(r, None, None, {}),
    ],
)
def test_all_enhancement_formatters_smoke_return_string(gen_module, formatter_call):
    root = _xml("<Entity />")
    result = formatter_call(gen_module, root)
    assert isinstance(result, str)


def test_fps_attachment_formatter_outputs_weapon_mod_line(gen_module):
    root = _xml(
        """
        <Entity>
          <SWeaponModifierComponentParams>
            <weaponStats damageMultiplier="1.2" fireRateMultiplier="0.9">
              <spreadModifier minMultiplier="1.1" additiveModifier="0.2" />
            </weaponStats>
          </SWeaponModifierComponentParams>
          <SHealthComponentParams Health="120" />
        </Entity>
        """
    )
    out = gen_module.enhancements_fps_attachment(root)
    assert "Weapon Mod:" in out
    assert "Spread:" in out
    assert "Component HP:" in out


def test_fps_attachment_formatter_summarizes_equal_spread_modifiers(gen_module):
    root = _xml(
        """
        <Entity>
          <SWeaponModifierComponentParams>
            <weaponStats>
              <spreadModifier minMultiplier="0.885" maxMultiplier="0.885"
                firstAttackMultiplier="0.885" attackMultiplier="0.885" />
            </weaponStats>
          </SWeaponModifierComponentParams>
        </Entity>
        """
    )

    out = gen_module.enhancements_fps_attachment(root)

    assert "Spread: x0.885 (-11.5%)" in out
    assert "Min:" not in out


def test_fps_attachment_formatter_outputs_linked_flashlight_stats(gen_module):
    root = _xml(
        """
        <Entity>
          <SItemPortLoadoutEntryParams itemPortName="light_1"
            entityClassName="weapon_underbarrel_light_narrow_blue_01" />
          <SItemPortLoadoutEntryParams itemPortName="light_2"
            entityClassName="weapon_underbarrel_light_wide_blue_01" />
        </Entity>
        """
    )
    lights = {
        "weapon_underbarrel_light_narrow_blue_01": _xml(
            '<Entity><sizeParams lightRadius="35" />'
            '<defaultState intensity="3"><color r="0.2" g="0.8" b="0.9" /></defaultState></Entity>'
        ),
        "weapon_underbarrel_light_wide_blue_01": _xml(
            '<Entity><sizeParams lightRadius="50" /><defaultState intensity="0.5" /></Entity>'
        ),
    }

    out = gen_module.enhancements_fps_attachment(root, lights)

    assert "Narrow Beam: Radius: 35 m  |  Intensity: 3  |  Colour: Blue" in out
    assert "Wide Beam: Radius: 50 m  |  Intensity: 0.5  |  Colour: Blue" in out


def test_fps_armor_formatter_outputs_signature_stats(gen_module):
    root = _xml(
        """
        <Entity>
          <SCItemClothingParams>
            <TemperatureResistance MinResistance="-70" MaxResistance="100" />
            <RadiationResistance MaximumRadiationCapacity="26800" RadiationDissipationRate="145.8" />
          </SCItemClothingParams>
          <ItemSuitArmorSignatureParams signatureType="Electromagnetic" signatureEmission="20"
            signatureReductionWeighted="0" signatureReductionAbsolute="0" />
          <ItemSuitArmorSignatureParams signatureType="Infrared" signatureEmission="0"
            signatureReductionWeighted="0" signatureReductionAbsolute="65" />
        </Entity>
        """
    )

    out = gen_module.enhancements_fps_armor(root)

    assert "Electromagnetic Signature: Emission: 20" in out
    assert "Infrared Signature: Emission: 0" in out
    assert "Absolute Reduction: 65" in out
    assert "Temp. Rating: -70 / 100 °C" in out
    assert "Radiation Protection: 26,800 REM  |  Radiation Scrub Rate: 145.8 REM/s" in out
    assert "Damage Reduction:" not in out


def test_inventory_occupancy_formatter_shows_micro_scu(gen_module):
    root = _xml(
        '<Entity><inventoryOccupancyVolume><SMicroCargoUnit microSCU="26000.0" /></inventoryOccupancyVolume></Entity>'
    )

    assert gen_module._enh_formatters.enhancements_inventory_occupancy(root) == "Inventory Space: 26,000 microSCU"


def test_inventory_occupancy_formatter_omits_missing_and_zero_values(gen_module):
    assert gen_module._enh_formatters.enhancements_inventory_occupancy(_xml("<Entity />")) == ""
    root = _xml(
        '<Entity><inventoryOccupancyVolume><SMicroCargoUnit microSCU="0" /></inventoryOccupancyVolume></Entity>'
    )
    assert gen_module._enh_formatters.enhancements_inventory_occupancy(root) == ""


def test_fps_armor_formatter_includes_inventory_occupancy(gen_module):
    root = _xml(
        '<Entity><inventoryOccupancyVolume><SMicroCargoUnit microSCU="7000" /></inventoryOccupancyVolume></Entity>'
    )

    assert "Inventory Space: 7,000 microSCU" in gen_module.enhancements_fps_armor(root)


_RESISTANCE_XML = """
<DamageResistanceMacro.UndersuitArmor __type="DamageResistanceMacro" __ref="res-ref">
  <damageResistance>
    <PhysicalResistance Multiplier="0.95" Threshold="0" />
    <EnergyResistance Multiplier="0.95" Threshold="0" />
    <DistortionResistance Multiplier="0.95" Threshold="0" />
    <ThermalResistance Multiplier="0.95" Threshold="0" />
    <BiochemicalResistance Multiplier="0.95" Threshold="0" />
    <StunResistance Multiplier="0.9" Threshold="0" />
  </damageResistance>
  <impactForceResistance impactForceResistance="0.75" />
</DamageResistanceMacro.UndersuitArmor>
"""


def test_fps_armor_formatter_outputs_damage_reduction(gen_module):
    root = _xml('<Entity><SCItemSuitArmorParams damageResistance="res-ref" /></Entity>')

    out = gen_module.enhancements_fps_armor(root, _xml(_RESISTANCE_XML))

    assert (
        "Damage Reduction: Physical 5%  |  Energy 5%  |  Distortion 5%  |  Thermal 5%"
        "  |  Biochemical 5%  |  Stun 10%  |  Impact 25%"
    ) in out


def test_fps_armor_formatter_omits_all_zero_signatures(gen_module):
    root = _xml(
        """
        <Entity>
          <SCItemClothingParams>
            <TemperatureResistance MinResistance="0" MaxResistance="0" />
            <RadiationResistance MaximumRadiationCapacity="0" RadiationDissipationRate="0" />
          </SCItemClothingParams>
          <ItemSuitArmorSignatureParams signatureType="Electromagnetic" signatureEmission="0"
            signatureReductionWeighted="0" signatureReductionAbsolute="0" />
          <ItemSuitArmorSignatureParams signatureType="Infrared" signatureEmission="0"
            signatureReductionWeighted="0" signatureReductionAbsolute="0" />
        </Entity>
        """
    )

    assert gen_module.enhancements_fps_armor(root) == ""


def test_damage_resistance_lookup_indexes_only_resistance_macros(gen_module, tmp_path):
    damage_dir = tmp_path / "damage"
    damage_dir.mkdir()
    (damage_dir / "undersuitarmor.xml").write_text(_RESISTANCE_XML, encoding="utf-8")
    (damage_dir / "damageballistic.xml").write_text(
        '<DamageMacro.DamageBallistic __type="DamageMacro" __ref="dmg-ref" />', encoding="utf-8"
    )

    lookup = gen_module.build_damage_resistance_lookup(damage_dir)

    assert set(lookup) == {"res-ref"}
    assert gen_module.build_damage_resistance_lookup(tmp_path / "missing") == {}


def test_armor_scan_resolves_resistance_and_logs_missing_records(gen_module, tmp_path, caplog):
    armor_dir = tmp_path / "armor"
    armor_dir.mkdir()
    for name, key, ref in (
        ("resolved.xml", "resolved_desc", "res-ref"),
        ("dangling.xml", "dangling_desc", "unknown-ref"),
    ):
        (armor_dir / name).write_text(
            f'<EntityClassDefinition.Example><Localization Description="@{key}"/>'
            f'<SCItemSuitArmorParams damageResistance="{ref}"/>'
            '<ItemSuitArmorSignatureParams signatureType="Electromagnetic" signatureEmission="5"/>'
            "</EntityClassDefinition.Example>",
            encoding="utf-8",
        )
    lookup = {"res-ref": _xml(_RESISTANCE_XML)}

    with caplog.at_level("WARNING"):
        out = gen_module.scan_armor_dirs((armor_dir,), {"resolved_desc": "A", "dangling_desc": "B"}, lookup)

    assert "Damage Reduction: Physical 5%" in out["resolved_desc"]
    assert "Damage Reduction" not in out["dangling_desc"]
    assert "Electromagnetic Signature: Emission: 5" in out["dangling_desc"]
    assert "unknown-ref" in caplog.text


def _armor_xml(path: Path, key: str, emission: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'<EntityClassDefinition.Example><Localization Description="@{key}"/>'
        f'<ItemSuitArmorSignatureParams signatureType="Electromagnetic" signatureEmission="{emission}"/>'
        "</EntityClassDefinition.Example>",
        encoding="utf-8",
    )


def test_armor_scan_omits_shared_keys_with_conflicting_signatures(gen_module, tmp_path):
    armor_dir = tmp_path / "armor"
    helmet_dir = tmp_path / "helmet"
    _armor_xml(armor_dir / "arms.xml", "conflict_desc", "20")
    _armor_xml(helmet_dir / "helmet.xml", "conflict_desc", "2")
    _armor_xml(armor_dir / "core.xml", "agreed_desc", "30")
    _armor_xml(armor_dir / "core_variant.xml", "agreed_desc", "30")
    loc = {"conflict_desc": "Shared set", "agreed_desc": "Core"}

    out = gen_module.scan_armor_dirs((armor_dir, helmet_dir), loc)

    assert "conflict_desc" not in out
    assert out["agreed_desc"].startswith("Core")
    assert "Electromagnetic Signature: Emission: 30" in out["agreed_desc"]


def test_ship_fuel_formatter_outputs_intake_and_capacity(gen_module):
    root = _xml(
        """
        <Entity>
          <AttachDef Type="Fuel Intake" Size="S2" Grade="A" />
          <SCItemFuelIntakeParams fuelPushRate="32" minimumRate="6" />
          <SCItemFuelTankParams hydrogenMaxFlowMultiplier="1.2" quantumMaxFlowMultiplier="0.8" />
          <ItemResourceDeltaStorage>
            <generation resource="Fuel"><resourceAmountPerSecond><SStandardResourceUnit standardResourceUnits="2" /></resourceAmountPerSecond></generation>
            <consumption resource="Fuel"><resourceAmountPerSecond><SStandardResourceUnit standardResourceUnits="1" /></resourceAmountPerSecond></consumption>
          </ItemResourceDeltaStorage>
          <ResourceContainer>
            <capacity><SStandardResourceUnit standardResourceUnits="1500" /></capacity>
          </ResourceContainer>
          <SHealthComponentParams Health="450" />
        </Entity>
        """
    )
    out = gen_module.enhancements_ship_fuel(root)
    assert "Intake:" in out
    assert "Flow Mult:" in out
    assert "Fuel Delta:" in out
    assert "Capacity:" in out


def test_countermeasure_formatter_outputs_ammo_and_system(gen_module):
    root = _xml(
        """
        <Entity>
          <AttachDef Size="S1" Grade="B" />
          <SAmmoContainerComponentParams initialAmmoCount="4" maxAmmoCount="8" maxRestockCount="3" />
          <connectionParams powerActiveCooldown="1.5" heatRateOnline="2.0" maxGlow="0.6" />
          <overclockStats fireRateMultiplier="1.2" heatGenerationMultiplier="0.8" />
          <SHealthComponentParams Health="300" />
        </Entity>
        """
    )
    out = gen_module.enhancements_countermeasure(root)
    assert "Ammo:" in out
    assert "System:" in out
    assert "Modifiers:" in out
    assert "Component HP:" in out


def test_lifesupport_formatter_outputs_generation_and_power(gen_module):
    root = _xml(
        """
        <Entity>
          <ItemResourceDeltaConversion>
            <generation resource="LifeSupport"><resourceAmountPerSecond><SStandardResourceUnit standardResourceUnits="4" /></resourceAmountPerSecond></generation>
            <consumption resource="Power"><resourceAmountPerSecond><SPowerSegmentResourceUnit units="3" /></resourceAmountPerSecond></consumption>
          </ItemResourceDeltaConversion>
          <itemResourceParams overheatTemperature="1200" overheatWarningTemperature="1000" />
          <CoolingEqualizationRateAtTemperatureDifference coolingEqualizationRate="2" temperatureDifference="15" />
          <SDistortionParams Maximum="500" />
          <SHealthComponentParams Health="900" />
        </Entity>
        """
    )
    out = gen_module.enhancements_lifesupport(root)
    assert "Life Support Output:" in out
    assert "Power Draw:" in out
    assert "Thermals:" in out
    assert "Cooling:" in out
    assert "Max Distortion:" in out


def test_shield_formatter_outputs_core_stats(gen_module):
    root = _xml(
        """
        <Entity>
          <SCItemShieldGeneratorParams MaxShieldHealth="2000" MaxShieldRegen="340" DownedRegenDelay="10" DamagedRegenDelay="4">
            <ShieldResistance>
              <SShieldResistance Min="0.1" Max="0.2" />
              <SShieldResistance Min="-0.7" Max="-0.3" />
            </ShieldResistance>
            <ShieldAbsorption>
              <SShieldAbsorption Min="0" Max="0.8" />
              <SShieldAbsorption Min="1" Max="1" />
            </ShieldAbsorption>
          </SCItemShieldGeneratorParams>
          <ItemResourceDeltaGeneration>
            <consumption resource="Power"><resourceAmountPerSecond><SPowerSegmentResourceUnit units="5.5" /></resourceAmountPerSecond></consumption>
          </ItemResourceDeltaGeneration>
          <EMSignature nominalSignature="250" />
          <IRSignature nominalSignature="120" />
          <SHealthComponentParams Health="900" />
        </Entity>
        """
    )
    out = gen_module.enhancements_shield(root)
    assert "Max HP:" in out
    assert "Downed Delay:" in out
    assert "Resist:" in out
    assert "Physical Absorption: 0% - 80%" in out
    assert "Signatures:" in out
    assert "Power Draw:" in out
    assert "Component HP:" in out


def test_shield_formatter_handles_missing_optional_blocks(gen_module):
    root = _xml(
        """
        <Entity>
          <SCItemShieldGeneratorParams MaxShieldHealth="1500" MaxShieldRegen="250" />
        </Entity>
        """
    )
    out = gen_module.enhancements_shield(root)
    assert "Max HP:" in out
    assert "Resist:" not in out
    assert "Physical Absorption:" not in out


def test_missile_formatter_outputs_core_metrics(gen_module):
    root = _xml(
        """
        <Entity>
          <MissileProjectile speed="850" lifetime="12" />
          <Tracking guidanceType="Infrared" seekerType="Passive" lockTime="1.5" minLockRange="600" maxLockRange="4500" trackingRange="7000" proximityFuseRange="12" maxGForce="15" turnRate="35" detonationMode="Proximity" />
          <Propulsion acceleration="120" />
          <propellant amount="10" />
          <targetingParams lockRangeMin="500" lockRangeMax="6000" />
          <SCItemMissileParams armTime="1.2" explosionSafetyDistance="150" />
          <GCSParams linearSpeed="900" />
          <damage><DamageInfo DamagePhysical="200" /></damage>
          <ExplosionParams maxRadius="20" />
          <ProjectileParams effectiveRange="3500" />
          <EMSignature nominalSignature="120" />
          <IRSignature nominalSignature="95" />
          <SHealthComponentParams Health="80" />
        </Entity>
        """
    )
    out = gen_module.enhancements_missile(root)
    assert "Velocity:" in out
    assert "Guidance:" in out
    assert "Lock Range:" in out
    assert "Arm Time:" in out
    assert "Damage:" in out
    assert "Blast Radius:" in out
    assert "EM Signature:" in out
    assert "Component HP:" in out


def test_missile_formatter_damage_breakdown_multiple_types(gen_module):
    root = _xml(
        """
        <Entity>
          <damage>
            <DamageInfo DamagePhysical="100" DamageEnergy="50" />
          </damage>
        </Entity>
        """
    )
    out = gen_module.enhancements_missile(root)
    assert "Damage:" in out
    assert "Phys:" in out
    assert "Energy:" in out


def test_missile_formatter_max_lock_range_fallback(gen_module):
    root = _xml(
        """
        <Entity>
          <targetingParams lockRangeMax="800" />
          <SCItemMissileParams armTime="1" />
        </Entity>
        """
    )
    out = gen_module.enhancements_missile(root)
    assert "Max Lock Range:" in out
    assert "Arm Time:" in out


def test_missile_formatter_min_lock_range_only(gen_module):
    root = _xml(
        """
        <Entity>
          <targetingParams lockRangeMin="650" />
        </Entity>
        """
    )
    out = gen_module.enhancements_missile(root)
    assert "Min Lock Range:" in out


def test_missile_formatter_handles_fallback_damage_and_invalid_numeric_fields(gen_module):
    root = _xml(
        """
        <Entity>
          <DamageInfo DamagePhysical="25" />
          <targetingParams lockRangeMin="bad" lockRangeMax="also_bad" />
          <ExplosionParams maxRadius="bad" />
          <ProjectileParams effectiveRange="bad" />
          <EMSignature nominalSignature="bad" />
          <IRSignature nominalSignature="bad" />
        </Entity>
        """
    )
    out = gen_module.enhancements_missile(root)
    assert "Damage:" in out
    assert "Lock Range:" not in out


def test_radar_formatter_outputs_range_mode_and_power(gen_module):
    root = _xml(
        """
        <Entity>
          <aimAssist distanceMinAssignment="600" distanceMaxAssignment="2500" />
          <pingProperties cooldownTime="2.5" />
          <SCItemRadarSignatureDetection permitPassiveDetection="1" permitActiveDetection="1" />
          <ItemResourceDeltaGeneration>
            <consumption resource="Power"><resourceAmountPerSecond><SPowerSegmentResourceUnit units="3.2" /></resourceAmountPerSecond></consumption>
          </ItemResourceDeltaGeneration>
          <SHealthComponentParams Health="700" />
        </Entity>
        """
    )
    out = gen_module.enhancements_radar(root)
    assert "Aim Assist Range:" in out
    assert "Ping Cooldown:" in out
    assert "Detection Mode:" in out
    assert "Power Draw:" in out
    assert "Component HP:" in out


def test_radar_formatter_handles_invalid_aim_and_ping_values(gen_module):
    root = _xml(
        """
        <Entity>
          <aimAssist distanceMinAssignment="bad" distanceMaxAssignment="bad" />
          <pingProperties cooldownTime="bad" />
          <SCItemRadarSignatureDetection permitPassiveDetection="1" />
        </Entity>
        """
    )
    out = gen_module.enhancements_radar(root)
    assert "Aim Assist Range:" not in out
    assert "Ping Cooldown:" not in out
    assert "Detection Mode: Passive" in out


def test_mission_formatter_outputs_core_blocks(gen_module):
    root = _xml(
        """
        <MissionBrokerEntry description="@GoblinG_ArcCorp_RecoverCargoFPS_L_Title" linkedMission="123" tutorial="1" onceOnly="1" missionDifficulty="4">
          <missionResultReputationRewards>
            <SReputationAmountListParams>
              <SReputationAmountParams reputationScope="primary" reward="rep_reward_1" />
            </SReputationAmountListParams>
          </missionResultReputationRewards>
          <SpawnDescription_ShipGroup Name="enemy wave">
            <SpawnDescription_Ship concurrentAmount="2" />
          </SpawnDescription_ShipGroup>
          <SpawnDescription_NPC_Group Name="enemy soldier x 3" />
          <SpawnDescription_ShipGroup Name="Turrets">
            <SpawnDescription_Ship concurrentAmount="2" />
          </SpawnDescription_ShipGroup>
        </MissionBrokerEntry>
        """
    )
    out = gen_module.enhancements_mission(root, {"rep_reward_1": 250})
    assert "Engagement Type:" in out
    assert "Mission Type:" in out
    assert "Difficulty (1-7):" in out
    assert "Reputation XP:" in out
    assert "Hostile ships:</EM4> 2" in out
    assert "Hostile NPCs:</EM4> 3" in out
    assert "Turrets:" in out


def test_mission_cooldown_details_show_configured_personal_when_flag_is_off(gen_module):
    root = _xml(
        '<MissionBrokerEntry hasPersonalCooldown="1" personalCooldownTime="15" '
        'personalCooldownTimeVariation="2.5" canReacceptAfterAbandoning="1" '
        'abandonedCooldownTime="30" abandonedCooldownTimeVariation="5" />'
    )

    assert gen_module._enh_formatters._mission_cooldown_details(root) == {
        "Personal cooldown after success": "15 min (variation: 2.5 min)",
        "Abandoned cooldown": "30 min (variation: 5 min)",
    }

    disabled = _xml(
        '<MissionBrokerEntry hasPersonalCooldown="0" personalCooldownTime="15" '
        'canReacceptAfterAbandoning="0" abandonedCooldownTime="30" />'
    )
    assert gen_module._enh_formatters._mission_cooldown_details(disabled) == {
        "Personal cooldown after success": "15 min",
    }


def test_mission_cooldowns_aggregate_shared_description_variants(gen_module, tmp_path):
    mission_dir = tmp_path / "missions"
    mission_dir.mkdir()
    (mission_dir / "first.xml").write_text(
        '<MissionBrokerEntry description="@ExampleMission_Desc" hasPersonalCooldown="1" '
        'personalCooldownTime="15" personalCooldownTimeVariation="2" '
        'canReacceptAfterAbandoning="1" abandonedCooldownTime="30" />',
        encoding="utf-8",
    )
    (mission_dir / "second.xml").write_text(
        '<MissionBrokerEntry description="@ExampleMission_Desc" hasPersonalCooldown="1" '
        'personalCooldownTime="45" canReacceptAfterAbandoning="0" abandonedCooldownTime="60" />',
        encoding="utf-8",
    )
    (mission_dir / "disabled.xml").write_text(
        '<MissionBrokerEntry description="@DisabledMission_Desc" hasPersonalCooldown="0" '
        'personalCooldownTime="30" canReacceptAfterAbandoning="0" abandonedCooldownTime="60" />',
        encoding="utf-8",
    )
    output = {"ExampleMission_Desc": "Base mission text"}

    gen_module._append_mission_cooldowns(output, mission_dir, {"DisabledMission_Desc": "Disabled base"})

    assert "<EM3>MISSION COOLDOWNS</EM3>" in output["ExampleMission_Desc"]
    assert (
        "Personal cooldown after success (varies by variant):</EM4> 15 min (variation: 2 min); 45 min"
        in output["ExampleMission_Desc"]
    )
    assert (
        "Abandoned cooldown (varies by variant):</EM4> 30 min; not enabled for some variants"
        in output["ExampleMission_Desc"]
    )
    assert "Personal cooldown after success:</EM4> 30 min" in output["DisabledMission_Desc"]


def test_contract_generator_cooldowns_are_collected_by_description(gen_module, tmp_path):
    contractgen_dir = tmp_path / "contractgenerator"
    contractgen_dir.mkdir()
    (contractgen_dir / "example.xml").write_text(
        """
        <Root>
          <ContractGeneratorHandler_List debugName="Example">
            <defaultAvailability hasPersonalCooldown="1" personalCooldownTime="15"
              personalCooldownTimeVariation="2" canReacceptAfterAbandoning="1"
              abandonedCooldownTime="30" />
            <Contract>
              <ContractStringParam param="Title" value="@ExampleMission_Title" />
              <ContractStringParam param="Description" value="@ExampleMission_Desc" />
            </Contract>
          </ContractGeneratorHandler_List>
          <ContractGeneratorHandler_List debugName="ExampleVariant">
            <defaultAvailability hasPersonalCooldown="0" personalCooldownTime="45"
              canReacceptAfterAbandoning="0" abandonedCooldownTime="60" />
            <Contract>
              <ContractStringParam param="Title" value="@ExampleMission_Title" />
              <ContractStringParam param="Description" value="@ExampleMission_Desc" />
            </Contract>
          </ContractGeneratorHandler_List>
        </Root>
        """,
        encoding="utf-8",
    )
    cooldowns = {}

    gen_module.scan_contract_generators(contractgen_dir, mission_cooldowns=cooldowns)

    assert cooldowns["ExampleMission_Desc"] == {
        "Personal cooldown after success": {"15 min (variation: 2 min)", "45 min"},
        "Abandoned cooldown": {"30 min", None},
    }


def test_contract_generator_cooldowns_apply_contract_and_nested_subcontract_overrides(gen_module, tmp_path):
    contractgen_dir = tmp_path / "contractgenerator"
    contractgen_dir.mkdir()
    (contractgen_dir / "overrides.xml").write_text(
        """
        <Root>
          <ContractGeneratorHandler_Career debugName="Career">
            <defaultAvailability hasPersonalCooldown="0" personalCooldownTime="15"
              personalCooldownTimeVariation="2" canReacceptAfterAbandoning="1"
              abandonedCooldownTime="30" abandonedCooldownTimeVariation="4" />
            <CareerContract>
              <ContractStringParam param="Title" value="@CareerMission_Title" />
              <ContractStringParam param="Description" value="@CareerMission_Desc" />
              <paramOverrides>
                <intParamOverrides>
                  <ContractIntParam param="PersonalCooldownTime" value="105" />
                </intParamOverrides>
              </paramOverrides>
            </CareerContract>
          </ContractGeneratorHandler_Career>
          <ContractGeneratorHandler_List debugName="Nested">
            <defaultAvailability hasPersonalCooldown="1" personalCooldownTime="15"
              personalCooldownTimeVariation="2" canReacceptAfterAbandoning="1"
              abandonedCooldownTime="30" abandonedCooldownTimeVariation="4" />
            <Contract>
              <ContractStringParam param="Title" value="@NestedMission_Title" />
              <ContractStringParam param="Description" value="@NestedMission_Desc" />
              <paramOverrides>
                <boolParamOverrides>
                  <ContractBoolParam param="CanReacceptAfterAbandoning" value="0" />
                </boolParamOverrides>
                <intParamOverrides>
                  <ContractIntParam param="PersonalCooldownTime" value="45" />
                  <ContractIntParam param="PersonalCooldownTimeVariation" value="3" />
                </intParamOverrides>
              </paramOverrides>
              <subContracts>
                <SubContract />
                <SubContract>
                  <subContracts>
                    <SubContract>
                      <boolParamOverrides>
                        <ContractBoolParam param="CanReacceptAfterAbandoning" value="1" />
                      </boolParamOverrides>
                      <intParamOverrides>
                        <ContractIntParam param="PersonalCooldownTime" value="75" />
                        <ContractIntParam param="PersonalCooldownTimeVariation" value="5" />
                        <ContractIntParam param="AbandonedCooldownTime" value="10" />
                        <ContractIntParam param="AbandonedCooldownTimeVariation" value="2" />
                      </intParamOverrides>
                    </SubContract>
                  </subContracts>
                </SubContract>
              </subContracts>
            </Contract>
          </ContractGeneratorHandler_List>
        </Root>
        """,
        encoding="utf-8",
    )
    cooldowns = {}

    gen_module.scan_contract_generators(contractgen_dir, mission_cooldowns=cooldowns)

    assert cooldowns["CareerMission_Desc"] == {
        "Personal cooldown after success": {"105 min (variation: 2 min)"},
        "Abandoned cooldown": {"30 min (variation: 4 min)"},
    }
    assert cooldowns["NestedMission_Desc"] == {
        "Personal cooldown after success": {"45 min (variation: 3 min)", "75 min (variation: 5 min)"},
        "Abandoned cooldown": {None, "10 min (variation: 2 min)"},
    }


def test_contract_generator_mission_locations_resolve_and_filter_placeholders(gen_module, tmp_path):
    records_dir = tmp_path / "records"
    contractgen_dir = records_dir / "contracts" / "contractgenerator"
    contractgen_dir.mkdir(parents=True)
    _write_mission_location_records(
        records_dir,
        {
            "locality-nyx": (
                "star-nyx",
                "star-blank",
                "star-generic",
                "star-placeholder",
                "star-sentinel",
                "missing-star",
            )
        },
        {
            "star-nyx": "Nyx_Key",
            "star-blank": "Blank_Key",
            "star-generic": "generic_locations_blank",
            "star-placeholder": "Placeholder_Key",
            "star-sentinel": "LOC_EMPTY",
        },
    )
    (contractgen_dir / "mission.xml").write_text(
        """
        <Root>
          <ContractGeneratorHandler_List debugName="NyxVariant">
            <defaultAvailability>
              <prerequisites>
                <ContractPrerequisite_Locality localityAvailable="locality-nyx" />
                <ContractPrerequisite_Locality localityAvailable="unresolved-locality" />
              </prerequisites>
            </defaultAvailability>
            <Contract debugName="NyxOffer">
              <ContractStringParam param="Title" value="@ExampleMission_Title" />
              <ContractStringParam param="Description" value="@ExampleMission_Desc" />
            </Contract>
          </ContractGeneratorHandler_List>
        </Root>
        """,
        encoding="utf-8",
    )
    loc = {
        "Nyx_Key": "Nyx",
        "Blank_Key": "   ",
        "generic_locations_blank": "",
        "Placeholder_Key": "<= PLACEHOLDER =>",
        "LOC_EMPTY": "",
        "ExampleMission_Desc": "Base mission text",
    }
    locations = {}

    gen_module.scan_contract_generators(contractgen_dir, mission_locations=locations, loc=loc)
    output = {"ExampleMission_Desc": loc["ExampleMission_Desc"]}
    gen_module._append_mission_locations(output, loc, locations)

    assert "<EM4>Static availability locations:</EM4> Nyx" in output["ExampleMission_Desc"]
    assert "Blank" not in output["ExampleMission_Desc"]
    assert "Placeholder" not in output["ExampleMission_Desc"]
    assert "unresolved-locality" not in output["ExampleMission_Desc"]


def test_contract_generator_mission_locations_are_variant_specific(gen_module, tmp_path):
    records_dir = tmp_path / "records"
    contractgen_dir = records_dir / "contracts" / "contractgenerator"
    contractgen_dir.mkdir(parents=True)
    _write_mission_location_records(
        records_dir,
        {
            "locality-common": ("star-stanton",),
            "locality-nyx": ("star-nyx",),
            "locality-pyro": ("star-pyro",),
        },
        {"star-stanton": "Stanton_Key", "star-nyx": "Nyx_Key", "star-pyro": "Pyro_Key"},
    )
    (contractgen_dir / "variants.xml").write_text(
        """
        <Root>
          <ContractGeneratorHandler_List debugName="Variant_Nyx">
            <defaultAvailability>
              <prerequisites>
                <ContractPrerequisite_Locality localityAvailable="locality-common" />
              </prerequisites>
            </defaultAvailability>
            <Contract debugName="NyxOffer">
              <ContractStringParam param="Title" value="@ExampleMission_Title" />
              <ContractStringParam param="Description" value="@ExampleMission_Desc" />
              <additionalPrerequisites>
                <ContractPrerequisite_Locality localityAvailable="locality-nyx" />
              </additionalPrerequisites>
            </Contract>
          </ContractGeneratorHandler_List>
          <ContractGeneratorHandler_List debugName="Variant_Pyro">
            <defaultAvailability>
              <prerequisites>
                <ContractPrerequisite_Locality localityAvailable="locality-common" />
              </prerequisites>
            </defaultAvailability>
            <Contract debugName="PyroOffer">
              <ContractStringParam param="Title" value="@ExampleMission_Title" />
              <ContractStringParam param="Description" value="@ExampleMission_Desc" />
              <additionalPrerequisites>
                <ContractPrerequisite_Locality localityAvailable="locality-pyro" />
              </additionalPrerequisites>
            </Contract>
          </ContractGeneratorHandler_List>
        </Root>
        """,
        encoding="utf-8",
    )
    loc = {
        "Stanton_Key": "Stanton",
        "Nyx_Key": "Nyx",
        "Pyro_Key": "Pyro",
        "ExampleMission_Desc": "Base mission text",
    }
    locations = {}

    gen_module.scan_contract_generators(contractgen_dir, mission_locations=locations, loc=loc)
    output = {"ExampleMission_Desc": loc["ExampleMission_Desc"]}
    gen_module._append_mission_locations(output, loc, locations)

    details = output["ExampleMission_Desc"]
    assert "MISSION AVAILABILITY (VARIANT-SPECIFIC)" in details
    assert "Variant_Nyx / NyxOffer:</EM4> Nyx, Stanton" in details
    assert "Variant_Pyro / PyroOffer:</EM4> Pyro, Stanton" in details
    assert "Static availability locations:</EM4> Nyx, Pyro, Stanton" not in details


def test_contract_generator_combat_encounters_show_group_counts_and_tag_labels(gen_module, tmp_path):
    records_dir = tmp_path / "records"
    contractgen_dir = records_dir / "contracts" / "contractgenerator"
    contractgen_dir.mkdir(parents=True)
    _write_mission_tag_records(
        records_dir,
        {
            "tag-target": "Target",
            "tag-vanduul": "Vanduul",
            "tag-easy": "Easy",
            "tag-large": "LargeCombatShip",
        },
    )
    (contractgen_dir / "intersec.xml").write_text(
        """
        <Root>
          <ContractGeneratorHandler_List debugName="InterSec_Nyx">
            <propertyOverrides>
              <MissionProperty missionVariableName="MissionTargets_BP">
                <value>
                  <MissionPropertyValue_ShipSpawnDescriptions>
                    <spawnDescriptions>
                      <SpawnDescription_ShipGroup Name="Target">
                        <ships><SpawnDescription_ShipOptions><options>
                          <SpawnDescription_Ship concurrentAmount="1">
                            <tags><tags>
                              <Reference value="tag-target" />
                              <Reference value="tag-vanduul" />
                              <Reference value="tag-easy" />
                            </tags></tags>
                            <negativeTags><tags><Reference value="tag-large" /></tags></negativeTags>
                          </SpawnDescription_Ship>
                        </options></SpawnDescription_ShipOptions></ships>
                      </SpawnDescription_ShipGroup>
                      <SpawnDescription_ShipGroup Name="Reinforcement">
                        <ships><SpawnDescription_ShipOptions><options>
                          <SpawnDescription_Ship concurrentAmount="2"><tags><tags><Reference value="tag-vanduul" /></tags></tags></SpawnDescription_Ship>
                          <SpawnDescription_Ship concurrentAmount="3"><tags><tags><Reference value="tag-vanduul" /></tags></tags></SpawnDescription_Ship>
                        </options></SpawnDescription_ShipOptions></ships>
                      </SpawnDescription_ShipGroup>
                    </spawnDescriptions>
                  </MissionPropertyValue_ShipSpawnDescriptions>
                </value>
              </MissionProperty>
            </propertyOverrides>
            <Contract debugName="VeryHard">
              <ContractStringParam param="Title" value="@InterSec_Title" />
              <ContractStringParam param="Description" value="@InterSec_Desc" />
            </Contract>
          </ContractGeneratorHandler_List>
        </Root>
        """,
        encoding="utf-8",
    )
    loc = {"InterSec_Desc": "Base mission text"}
    encounters = {}

    gen_module.scan_contract_generators(contractgen_dir, mission_combat_encounters=encounters, loc=loc)
    output = dict(loc)
    gen_module._append_mission_detail_variants(output, loc, encounters, "COMBAT ENCOUNTERS")

    details = output["InterSec_Desc"]
    assert "Target (1 ship; filters: Easy, Vanduul; excludes: Large Combat Ship)" in details
    assert "Reinforcement (2-3 ships; filters: Vanduul)" in details
    assert "ship name" not in details.lower()
    assert "tag-vanduul" not in details


def test_contract_generator_destinations_are_possible_variant_pools(gen_module, tmp_path):
    records_dir = tmp_path / "records"
    contractgen_dir = records_dir / "contracts" / "contractgenerator"
    contractgen_dir.mkdir(parents=True)
    _write_mission_tag_records(
        records_dir,
        {
            "tag-sublocation": "Sublocation",
            "tag-headhunters": "HeadHunters",
            "tag-delivery": "DeliveryItemPort",
            "tag-lastlanding": "LastLanding",
            "tag-pyro": "Pyro",
        },
    )
    for variant, dropoff_tag in (("LastLandings", "tag-lastlanding"), ("Pyro", "tag-pyro")):
        (contractgen_dir / f"{variant}.xml").write_text(
            f"""
            <Root>
              <ContractGeneratorHandler_List debugName="HH_{variant}">
                <propertyOverrides>
                  <MissionProperty missionVariableName="PickupLocation_BP1" extendedTextToken="Location">
                    <value><MissionPropertyValue_Location><matchConditions>
                      <DataSetMatchCondition_TagSearch><tagSearch><TagSearchTerm><positiveTags>
                        <Reference value="tag-sublocation" />
                      </positiveTags></TagSearchTerm></tagSearch></DataSetMatchCondition_TagSearch>
                    </matchConditions></MissionPropertyValue_Location></value>
                  </MissionProperty>
                  <MissionProperty missionVariableName="DropoffLocation_BP1" extendedTextToken="Destination">
                    <value><MissionPropertyValue_Location><matchConditions>
                      <DataSetMatchCondition_TagSearch><tagSearch><TagSearchTerm><positiveTags>
                        <Reference value="tag-headhunters" />
                        <Reference value="tag-delivery" />
                        <Reference value="{dropoff_tag}" />
                      </positiveTags></TagSearchTerm></tagSearch></DataSetMatchCondition_TagSearch>
                      <DataSetMatchCondition_ExcludeProperty />
                    </matchConditions></MissionPropertyValue_Location></value>
                  </MissionProperty>
                </propertyOverrides>
                <Contract debugName="{variant}">
                  <ContractStringParam param="Title" value="@Courier_Title" />
                  <ContractStringParam param="Description" value="@Courier_Desc" />
                </Contract>
              </ContractGeneratorHandler_List>
            </Root>
            """,
            encoding="utf-8",
        )
    loc = {"Courier_Desc": "Base courier text"}
    destinations = {}

    gen_module.scan_contract_generators(contractgen_dir, mission_destinations=destinations, loc=loc)
    output = dict(loc)
    gen_module._append_mission_detail_variants(output, loc, destinations, "POSSIBLE DESTINATIONS")

    details = output["Courier_Desc"]
    assert "POSSIBLE DESTINATIONS (VARIANT-SPECIFIC)" in details
    assert "Possible Pickup (order 1) pool: criteria: Sublocation" in details
    assert (
        "Possible Dropoff (order 1) pool: criteria: Delivery Item Port + Head Hunters + Last Landing; excluding the selected location"
        in details
    )
    assert (
        "Possible Dropoff (order 1) pool: criteria: Delivery Item Port + Head Hunters + Pyro; excluding the selected location"
        in details
    )
    assert "tag-headhunters" not in details
    assert "MISSION AVAILABILITY" not in details


def test_mission_formatter_reputation_track_uses_placeholder_fallback(gen_module):
    root = _xml(
        """
        <MissionBrokerEntry description="@SomeMissionDesc">
          <missionResultReputationRewards>
            <SReputationAmountListParams>
              <SReputationAmountParams reputationScope="&lt;Place Holder&gt;" reward="rep_reward_1" />
            </SReputationAmountListParams>
          </missionResultReputationRewards>
        </MissionBrokerEntry>
        """
    )
    out = gen_module.enhancements_mission(root, {"rep_reward_1": 100})
    assert "Reputation Track:" in out
    assert "Unknown Reputation Track (Upstream Placeholder)" in out


def test_weapon_formatter_outputs_damage_and_range(gen_module):
    weapon_root = _xml(
        """
        <Entity>
          <WeaponActionFire fireRate="600" name="rapid" />
          <SHealthComponentParams Health="120" />
          <EMSignature nominalSignature="55" />
          <IRSignature nominalSignature="42" />
          <itemResourceParams overheatTemperature="12000" />
          <SAmmoContainerComponentParams ammoParamsRecord="ammo-guid" maxAmmoCount="30" />
          <SWeaponRegenConsumerParams requestedRegenPerSec="2" regenerationCooldown="1.5" regenerationCostPerBullet="1" maxAmmoLoad="80" />
          <ItemResourceDeltaGeneration>
            <consumption resource="Power"><resourceAmountPerSecond><SPowerSegmentResourceUnit units="2" /></resourceAmountPerSecond></consumption>
          </ItemResourceDeltaGeneration>
          <RigidPhysics Mass="18" />
          <SProjectileLauncher pelletCount="2" />
        </Entity>
        """
    )
    ammo_root = _xml(
        """
        <Ammo>
          <damage>
            <DamageInfo DamagePhysical="50" DamageEnergy="20" />
          </damage>
          <DamageInfo DamagePhysical="5" />
          <Projectile speed="900" lifetime="2" />
          <damageDropMinDistance><DamageInfo DamagePhysical="20" DamageEnergy="10" /></damageDropMinDistance>
          <damageDropPerMeter><DamageInfo DamagePhysical="1" DamageEnergy="0.5" /></damageDropPerMeter>
          <damageDropMinDamage><DamageInfo DamagePhysical="5" DamageEnergy="2" /></damageDropMinDamage>
        </Ammo>
        """
    )
    out = gen_module.enhancements_weapon(weapon_root, {"ammo-guid": ammo_root}, {}, None)
    assert "Fire Rate:" in out
    assert "Alpha Dmg:" in out
    assert "DPS:" in out
    assert "Full Dmg to:" in out
    assert "Power Draw:" in out
    assert "Overheat Temp:" in out


def test_ship_dataforge_formatter_outputs_flight_and_insurance(gen_module):
    ship_root = _xml(
        """
        <Entity>
          <VehicleComponentParams crewSize="3" vehicleCareer="@CAREER_FIGHTER" vehicleRole="@ROLE_HEAVY">
            <maxBoundingBoxSize y="48" />
          </VehicleComponentParams>
          <shipInsuranceParams baseWaitTimeMinutes="12" mandatoryWaitTimeMinutes="3" />
          <SItemPortLoadoutEntryParams itemPortName="hardpoint_armor" entityClassName="ARMOR_CLASS_A" />
        </Entity>
        """
    )
    controller_root = _xml(
        """
        <Controller>
          <IFCSParams scmSpeed="220" maxSpeed="1180" boostSpeedForward="300" boostSpeedBackward="80" />
          <SIFCSSpeedProfile>
            <angularVelocity x="35" y="90" z="30" />
          </SIFCSSpeedProfile>
        </Controller>
        """
    )
    armor_root = _xml(
        """
        <Armor>
          <SHealthComponentParams Health="2000" />
        </Armor>
        """
    )
    out = gen_module.enhancements_ship_dataforge(
        ship_root,
        controller_root,
        {"CAREER_FIGHTER": "Fighter", "ROLE_HEAVY": "Heavy"},
        {"armor_class_a": armor_root},
    )
    assert "SCM:" in out
    assert "Boost:" in out
    assert "Pitch:" in out
    assert "Crew:" in out
    assert "Class:" in out
    assert "Role:" in out
    assert "Armor HP:" in out
    assert "Insurance:" in out


def test_ship_dataforge_formatter_omits_zero_length(gen_module):
    ship_root = _xml(
        """
        <Entity>
          <VehicleComponentParams crewSize="4"><maxBoundingBoxSize x="0" y="0" z="0" /></VehicleComponentParams>
        </Entity>
        """
    )
    out = gen_module.enhancements_ship_dataforge(ship_root, None, {}, {})
    assert "Crew: 4" in out
    assert "Length:" not in out


def _fire_weapon(rapid: str, single: str) -> ET.Element:
    return _xml(
        f"""
        <Entity>
          <fireActions>
            <SWeaponActionFireRapidParams name="Rapid" fireRate="{rapid}" />
            <SWeaponActionFireSingleParams name="Single" fireRate="{single}" />
          </fireActions>
        </Entity>
        """
    )


def test_weapon_formatter_lists_fire_rate_per_mode(gen_module):
    out = gen_module.enhancements_weapon(_fire_weapon("375", "300"), {}, {}, None)
    assert "Fire Rate: Auto 375 / Semi-Auto 300 RPM" in out


def test_weapon_formatter_single_fire_rate_when_modes_match(gen_module):
    out = gen_module.enhancements_weapon(_fire_weapon("375", "375"), {}, {}, None)
    assert "Fire Rate: 375 RPM" in out


def test_weapon_formatter_counts_only_selectable_fire_modes(gen_module):
    root = _xml(
        """
        <Entity>
          <fireActions>
            <SWeaponActionSequenceParams name="Burst" localisedName="@FireMode_Burst">
              <sequenceEntries>
                <SWeaponSequenceEntryParams delay="600" unit="RPM">
                  <weaponAction><SWeaponActionFireSingleParams name="Burst" fireRate="550" /></weaponAction>
                </SWeaponSequenceEntryParams>
                <SWeaponSequenceEntryParams delay="600" unit="RPM">
                  <weaponAction><SWeaponActionFireSingleParams name="Burst" fireRate="600" /></weaponAction>
                </SWeaponSequenceEntryParams>
              </sequenceEntries>
            </SWeaponActionSequenceParams>
            <SWeaponActionDynamicConditionParams localisedName="@LOC_PLACEHOLDER">
              <conditionalWeaponActions><SConditionalWeaponAction><weaponAction>
                <SWeaponActionFireSingleParams name="Special" localisedName="@FireMode_Single" fireRate="200" />
              </weaponAction></SConditionalWeaponAction></conditionalWeaponActions>
              <defaultWeaponAction>
                <SWeaponActionFireSingleParams name="Slow" localisedName="@FireMode_Single" fireRate="60" />
              </defaultWeaponAction>
            </SWeaponActionDynamicConditionParams>
          </fireActions>
        </Entity>
        """
    )
    out = gen_module.enhancements_weapon(root, {}, {"FireMode_Single": "[SEMI]"}, None)
    assert "Fire Rate: Burst 600 / Semi-Auto 60 RPM" in out


def test_weapon_formatter_reports_shot_heat_and_alternate_heat_cost(gen_module):
    root = _xml(
        """
        <Entity>
          <SWeaponSimplifiedHeatParams overheatTemperature="100" coolingPerSecond="10"
            timeTillCoolingStarts="3.5" />
          <fireActions>
            <SWeaponActionFireRapidParams name="Rapid" fireRate="560" heatPerShot="5">
              <launchParams><SProjectileLauncher heatCost="0" /></launchParams>
            </SWeaponActionFireRapidParams>
            <SWeaponActionFireSingleParams name="Single" fireRate="222" heatPerShot="0">
              <launchParams><SProjectileLauncher heatCost="40" /></launchParams>
            </SWeaponActionFireSingleParams>
          </fireActions>
        </Entity>
        """
    )

    out = gen_module.enhancements_weapon(root, {}, {}, None)

    assert "Heat: Auto 5/shot  |  Overheat: 100  |  Cooling: 10/s after 3.5s" in out
    assert "Heat Cost: Semi-Auto 40/shot" in out


def test_weapon_formatter_preserves_trailing_zero_in_shot_heat(gen_module):
    root = _xml(
        """
        <Entity>
          <SWeaponSimplifiedHeatParams overheatTemperature="100" />
          <fireActions>
            <SWeaponActionFireRapidParams name="Rapid" heatPerShot="10" />
          </fireActions>
        </Entity>
        """
    )

    out = gen_module.enhancements_weapon(root, {}, {}, None)

    assert "Heat: Auto 10/shot" in out


def test_weapon_formatter_reports_heat_gated_fire_rate_and_spinup(gen_module):
    root = _xml(
        """
        <Entity>
          <SWeaponSimplifiedHeatParams overheatTemperature="100" coolingPerSecond="10"
            timeTillCoolingStarts="1" />
          <fireActions>
            <SWeaponActionFireRapidParams name="Rapid" fireRate="600" heatPerShot="2.3">
              <launchParams><SProjectileLauncher heatCost="0" /></launchParams>
            </SWeaponActionFireRapidParams>
            <SWeaponActionDynamicConditionParams localisedName="@LOC_PLACEHOLDER">
              <conditionalWeaponActions>
                <SConditionalWeaponAction>
                  <condition><SWeaponConditionHeatLevel><comparer mode="Greater" value="0.4" /></SWeaponConditionHeatLevel></condition>
                  <weaponAction>
                    <SWeaponActionFireRapidParams name="Rapid" fireRate="222" heatPerShot="0">
                      <launchParams><SProjectileLauncher heatCost="20" /></launchParams>
                    </SWeaponActionFireRapidParams>
                  </weaponAction>
                </SConditionalWeaponAction>
              </conditionalWeaponActions>
              <defaultWeaponAction>
                <SWeaponActionFireRapidParams name="Rapid" fireRate="300" heatPerShot="2.3"
                  spinUpTime="1" />
              </defaultWeaponAction>
            </SWeaponActionDynamicConditionParams>
          </fireActions>
        </Entity>
        """
    )

    out = gen_module.enhancements_weapon(root, {}, {}, None)

    assert "Fire Rate: Auto 600 / Auto (1 s spin-up) 300 RPM" in out
    assert "Heat: Auto 2.3/shot" in out
    assert "Heat-gated fire: 222 RPM when heat level > 0.4; 20 heat/shot" in out


def test_fps_armor_formatter_keeps_fractional_precision(gen_module):
    root = _xml(
        """
        <Entity>
          <ItemSuitArmorSignatureParams signatureType="Infrared" signatureEmission="0"
            signatureReductionWeighted="46.6" signatureReductionAbsolute="0" />
        </Entity>
        """
    )
    out = gen_module.enhancements_fps_armor(root)
    assert "Weighted Reduction: 46.6" in out
    assert "Emission: 0 " in out


@pytest.mark.parametrize("primary", [False, True])
def test_spaceship_controller_loadout_fallback_preserves_primary(gen_module, tmp_path, primary):
    ships = tmp_path / "spaceships"
    controllers = tmp_path / "controllers"
    ships.mkdir()
    controllers.mkdir()
    (ships / "variant.xml").write_text(
        "<EntityClassDefinition.Example_Variant>"
        '<VehicleComponentParams vehicleDescription="@ship_desc"/>'
        '<SItemPortLoadoutEntryParams itemPortName="hardpoint_controller_flight" '
        'entityClassName="Controller_Flight_Example_Base"/>'
        "</EntityClassDefinition.Example_Variant>",
        encoding="utf-8",
    )
    (controllers / "controller_flight_example_base.xml").write_text(
        '<Controller><IFCSParams scmSpeed="220"/></Controller>',
        encoding="utf-8",
    )
    if primary:
        (controllers / "controller_flight_example_variant.xml").write_text(
            '<Controller><IFCSParams scmSpeed="330"/></Controller>',
            encoding="utf-8",
        )
    lookup = gen_module.build_controller_lookup(controllers)
    output = gen_module.scan_spaceships(ships, lookup, {"ship_desc": "Example ship"})
    assert "SCM:" in output["ship_desc"]
    assert ("330" if primary else "220") in output["ship_desc"]
    if primary:
        assert "220" not in output["ship_desc"]


def _vehicle_xml(path: Path, class_name: str, key: str, controller: str = "", crew: str = "1") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    loadout = (
        f'<SItemPortLoadoutEntryParams itemPortName="hardpoint_controller_flight" entityClassName="{controller}"/>'
        if controller
        else ""
    )
    path.write_text(
        f"<EntityClassDefinition.{class_name}>"
        f'<VehicleComponentParams vehicleDescription="@{key}" crewSize="{crew}"/>{loadout}'
        f"</EntityClassDefinition.{class_name}>",
        encoding="utf-8",
    )


def test_spaceship_shared_key_prefers_matching_entity_over_borrowed_controller(gen_module, tmp_path):
    ships = tmp_path / "spaceships"
    controllers = tmp_path / "controllers"
    controllers.mkdir()
    _vehicle_xml(ships / "aaa_objective.xml", "AAA_Objective", "vehicle_DescProbe_A", "Controller_Flight_Hauler")
    _vehicle_xml(ships / "probe_a.xml", "Probe_A", "vehicle_DescProbe_A", crew="2")
    (controllers / "controller_flight_hauler.xml").write_text(
        '<Controller><IFCSParams scmSpeed="170"/></Controller>', encoding="utf-8"
    )

    output = gen_module.scan_spaceships(
        ships, gen_module.build_controller_lookup(controllers), {"vehicle_DescProbe_A": "Probe"}
    )

    assert "Crew: 2" in output["vehicle_DescProbe_A"]
    assert "SCM:" not in output["vehicle_DescProbe_A"]


def test_scan_spaceships_includes_ground_vehicles_without_flight_stats(gen_module, tmp_path):
    ships = tmp_path / "spaceships"
    ground = tmp_path / "groundvehicles"
    ships.mkdir()
    _vehicle_xml(ground / "grin_rover.xml", "GRIN_Rover", "vehicle_DescGRIN_Rover", crew="2")

    output = gen_module.scan_spaceships((ships, ground), {}, {"vehicle_DescGRIN_Rover": "Rover"})

    assert output["vehicle_DescGRIN_Rover"].startswith("Rover")
    assert "Crew: 2" in output["vehicle_DescGRIN_Rover"]
    assert "SCM:" not in output["vehicle_DescGRIN_Rover"]


def test_scan_spaceships_records_dangling_flight_controller(gen_module, tmp_path, caplog):
    ships = tmp_path / "spaceships"
    _vehicle_xml(ships / "argo_hauler.xml", "ARGO_Hauler", "vehicle_DescARGO_Hauler", "Controller_Flight_ARGO_Hauler")
    missing: dict = {}

    with caplog.at_level("WARNING"):
        output = gen_module.scan_spaceships(ships, {}, {"vehicle_DescARGO_Hauler": "Hauler"}, None, missing)

    assert missing == {"Controller_Flight_ARGO_Hauler": {"count": 1, "sources": ["argo_hauler"]}}
    assert "Controller_Flight_ARGO_Hauler" in caplog.text
    assert "SCM:" not in output["vehicle_DescARGO_Hauler"]


def test_generated_mission_details_show_rank_and_named_chain_requirements(gen_module, tmp_path):
    forge = tmp_path / "forge"
    records = forge / "raw" / "libs" / "foundry" / "records"
    contractgen_dir = records / "contracts" / "contractgenerator"
    standings_dir = records / "reputation" / "standings"
    contractgen_dir.mkdir(parents=True)
    standings_dir.mkdir(parents=True)
    for filename, standing_ref, display_key in (
        ("minimum.xml", "standing-min", "rank_veteran"),
        ("maximum.xml", "standing-max", "rank_guildmaster"),
        ("other.xml", "standing-other", "rank_senior"),
    ):
        (standings_dir / filename).write_text(
            f'<Standing __ref="{standing_ref}" displayName="@{display_key}" />',
            encoding="utf-8",
        )
    (contractgen_dir / "missions.xml").write_text(
        """
        <Root>
          <ContractGeneratorHandler_Career debugName="Target_Stanton">
            <CareerContract debugName="Target_Stanton_First" minStanding="standing-min" maxStanding="standing-max">
              <ContractStringParam param="Title" value="@target_title" />
              <ContractStringParam param="Description" value="@target_desc" />
              <ContractPrerequisite_CompletedContractTags>
                <requiredCompletedContractTags><tags>
                  <Reference>unique-tag</Reference><Reference>unique-tag</Reference>
                  <Reference>ambiguous-tag</Reference><Reference>unresolved-tag</Reference>
                </tags></requiredCompletedContractTags>
              </ContractPrerequisite_CompletedContractTags>
              <ContractPrerequisite_ExcludedContractTags>
                <requiredExcludedContractTags><tags><Reference>excluded-tag</Reference></tags></requiredExcludedContractTags>
              </ContractPrerequisite_ExcludedContractTags>
            </CareerContract>
            <CareerContract debugName="Target_Stanton_Second" minStanding="standing-other">
              <ContractStringParam param="Title" value="@target_title" />
              <ContractStringParam param="Description" value="@target_desc" />
              <ContractPrerequisite_CompletedContractTags>
                <requiredCompletedContractTags><tags><Reference>second-tag</Reference></tags></requiredCompletedContractTags>
              </ContractPrerequisite_CompletedContractTags>
            </CareerContract>
          </ContractGeneratorHandler_Career>
          <ContractGeneratorHandler_List debugName="PrerequisiteSources">
            <Contract><ContractStringParam param="Title" value="@unique_title" />
              <ContractResult_CompletionTag tag="unique-tag" /></Contract>
            <Contract><ContractStringParam param="Title" value="@second_title" />
              <ContractResult_CompletionTag tag="second-tag" /></Contract>
            <Contract><ContractStringParam param="Title" value="@ambiguous_one" />
              <ContractResult_CompletionTag tag="ambiguous-tag" /></Contract>
            <Contract><ContractStringParam param="Title" value="@ambiguous_two" />
              <ContractResult_CompletionTag tag="ambiguous-tag" /></Contract>
            <Contract><ContractStringParam param="Title" value="@excluded_title" />
              <ContractResult_CompletionTag tag="excluded-tag" /></Contract>
          </ContractGeneratorHandler_List>
        </Root>
        """,
        encoding="utf-8",
    )
    base_ini = tmp_path / "base.ini"
    base_ini.write_text(
        "\n".join(
            (
                "target_title=Target mission",
                "target_desc=Target description",
                "rank_veteran=Veteran Contractor",
                "rank_guildmaster=Guildmaster",
                "rank_senior=Senior Contractor",
                "unique_title=Unique prerequisite mission",
                "second_title=Second prerequisite mission",
                "ambiguous_one=Ambiguous mission one",
                "ambiguous_two=Ambiguous mission two",
                "excluded_title=Excluded mission",
            )
        ),
        encoding="utf-8",
    )

    gen_module.main(base_ini, forge, categories={"mission_rewards"}, max_workers=1)

    output = gen_module.parse_ini(tmp_path / "mission_rewards_enhancements.ini")
    details = output["target_desc"]
    assert "Mission Type:</EM4> Chain" in details
    assert "Rank Requirements (varies by variant)" in details
    assert "Target_Stanton_First: Minimum Standing: Veteran Contractor, Maximum Standing: Guildmaster" in details
    assert "Target_Stanton_Second: Minimum Standing: Senior Contractor" in details
    assert "Completed Contract Prerequisites" not in details
    assert "Unique prerequisite mission" not in details
    assert "Second prerequisite mission" not in details
    assert "Ambiguous mission" not in details
    assert "Excluded mission" not in details
    assert "ambiguous-tag" not in details
    assert "unresolved-tag" not in details


def test_generated_mission_details_include_career_intro_contract(gen_module, tmp_path):
    forge = tmp_path / "forge"
    contractgen_dir = forge / "raw" / "libs" / "foundry" / "records" / "contracts" / "contractgenerator"
    contractgen_dir.mkdir(parents=True)
    (contractgen_dir / "intro.xml").write_text(
        """
        <Root>
          <ContractGeneratorHandler_Career debugName="Career_Stanton">
            <defaultAvailability hasPersonalCooldown="1" personalCooldownTime="20" />
            <introContracts>
              <Contract debugName="Career_Stanton_Intro">
                <ContractStringParam param="Title" value="@intro_title" />
                <ContractStringParam param="Description" value="@intro_desc" />
              </Contract>
            </introContracts>
          </ContractGeneratorHandler_Career>
        </Root>
        """,
        encoding="utf-8",
    )
    base_ini = tmp_path / "base.ini"
    base_ini.write_text("intro_title=Career introduction\nintro_desc=Intro description", encoding="utf-8")

    gen_module.main(base_ini, forge, categories={"mission_rewards"}, max_workers=1)

    output = gen_module.parse_ini(tmp_path / "mission_rewards_enhancements.ini")
    assert output["intro_desc"].startswith("Intro description")
    assert "Personal cooldown after success:</EM4> 20 min" in output["intro_desc"]


def test_contract_generator_uses_handler_strings_and_explicit_system(gen_module, tmp_path):
    forge = tmp_path / "forge"
    contractgen_dir = forge / "raw" / "libs" / "foundry" / "records" / "contracts" / "contractgenerator"
    contractgen_dir.mkdir(parents=True)
    (contractgen_dir / "bounty_career.xml").write_text(
        """
        <Root>
          <ContractGeneratorHandler_Career debugName="BountyHuntersGuild_CareerBoard_Regional">
            <contractParams>
              <stringParamOverrides>
                <ContractStringParam param="Title" value="@bounty_title" />
                <ContractStringParam param="Description" value="@bounty_desc" />
              </stringParamOverrides>
            </contractParams>
            <CareerContract debugName="CB_MG_R_BountyHuntersGuild_Bounty_VeryEasy_Planet">
              <paramOverrides>
                <propertyOverrides>
                  <MissionProperty extendedTextToken="System">
                    <value>
                      <MissionPropertyValue_StringHash>
                        <options>
                          <MissionPropertyValueOption_StringHash value="Nyx" textId="@Nyx_Star" />
                        </options>
                      </MissionPropertyValue_StringHash>
                    </value>
                  </MissionProperty>
                </propertyOverrides>
              </paramOverrides>
            </CareerContract>
          </ContractGeneratorHandler_Career>
        </Root>
        """,
        encoding="utf-8",
    )
    base_ini = tmp_path / "base.ini"
    base_ini.write_text("bounty_title=Verified bounty\nbounty_desc=Bounty description", encoding="utf-8")

    gen_module.main(base_ini, forge, categories={"mission_rewards"}, max_workers=1)

    output = gen_module.parse_ini(tmp_path / "mission_rewards_enhancements.ini")
    assert "Systems:</EM4> Nyx" in output["bounty_desc"]


def test_generated_mission_details_include_linear_pvp_and_tutorial_contracts(gen_module, tmp_path):
    forge = tmp_path / "forge"
    records = forge / "raw" / "libs" / "foundry" / "records"
    contractgen_dir = records / "contracts" / "contractgenerator"
    templates_dir = records / "contracts" / "contracttemplates"
    contractgen_dir.mkdir(parents=True)
    templates_dir.mkdir(parents=True)
    (contractgen_dir / "handlers.xml").write_text(
        """
        <Root>
          <ContractGeneratorHandler_LinearSeries debugName="Eckhart_Stanton">
            <defaultAvailability onceOnly="1" hasPersonalCooldown="1" personalCooldownTime="25" />
            <contracts>
              <Contract debugName="Eckhart_Stanton_CaptureGang">
                <ContractStringParam param="Title" value="@linear_title" />
                <ContractStringParam param="Description" value="@linear_desc" />
              </Contract>
            </contracts>
          </ContractGeneratorHandler_LinearSeries>
          <ContractGeneratorHandler_PVPBountyDef debugName="NorthRock_Stanton">
            <defaultAvailability onceOnly="1" hasPersonalCooldown="1" personalCooldownTime="35" />
            <PVPBountyContract debugName="NorthRock_Stanton_Bounty">
              <Contract debugName="NorthRock_Stanton_Bounty_One">
                <ContractStringParam param="Title" value="@pvp_title" />
                <ContractStringParam param="Description" value="@pvp_desc" />
              </Contract>
              <Contract debugName="NorthRock_Stanton_Bounty_Two">
                <ContractStringParam param="Title" value="@pvp_title_two" />
                <ContractStringParam param="Description" value="@pvp_desc_two" />
              </Contract>
            </PVPBountyContract>
          </ContractGeneratorHandler_PVPBountyDef>
          <ContractGeneratorHandler_TutorialSeriesDef debugName="Tutorial_Stanton">
            <defaultAvailability onceOnly="1" hasPersonalCooldown="1" personalCooldownTime="45" />
            <contracts>
              <Contract debugName="Tutorial_Stanton_Intro_One" template="tutorial-template-one" />
              <Contract debugName="Tutorial_Stanton_Intro_Two" template="tutorial-template-two" />
            </contracts>
          </ContractGeneratorHandler_TutorialSeriesDef>
        </Root>
        """,
        encoding="utf-8",
    )
    (templates_dir / "tutorial_one.xml").write_text(
        '<ContractTemplate __ref="tutorial-template-one">'
        '<LocID value="@Tutorial01_MissionTitle" /><LocID value="@Tutorial01_MissionDesc" />'
        "</ContractTemplate>",
        encoding="utf-8",
    )
    (templates_dir / "tutorial_two.xml").write_text(
        '<ContractTemplate __ref="tutorial-template-two">'
        '<LocID value="@Tutorial02_MissionTitle" /><LocID value="@Tutorial02_MissionDesc" />'
        "</ContractTemplate>",
        encoding="utf-8",
    )
    base_ini = tmp_path / "base.ini"
    base_ini.write_text(
        "\n".join(
            (
                "linear_title=Linear mission",
                "linear_desc=Linear description",
                "pvp_title=PVP bounty",
                "pvp_desc=PVP description",
                "pvp_title_two=Second PVP bounty",
                "pvp_desc_two=Second PVP description",
                "Tutorial01_MissionTitle=First tutorial mission",
                "Tutorial01_MissionDesc=First tutorial description",
                "Tutorial02_MissionTitle=Second tutorial mission",
                "Tutorial02_MissionDesc=Second tutorial description",
            )
        ),
        encoding="utf-8",
    )

    gen_module.main(base_ini, forge, categories={"mission_rewards"}, max_workers=1)

    output = gen_module.parse_ini(tmp_path / "mission_rewards_enhancements.ini")
    assert output["linear_title"].startswith("Linear mission")
    assert "Mission Type:</EM4> Unique" in output["linear_desc"]
    assert "Personal cooldown after success:</EM4> 25 min" in output["linear_desc"]
    assert output["pvp_title"].startswith("PVP bounty")
    assert "Mission Type:</EM4> Unique" in output["pvp_desc"]
    assert "Personal cooldown after success:</EM4> 35 min" in output["pvp_desc"]
    assert output["pvp_title_two"].startswith("Second PVP bounty")
    assert output["pvp_desc_two"].startswith("Second PVP description")
    assert "Mission Type:</EM4> Unique" in output["pvp_desc_two"]
    assert output["Tutorial01_MissionTitle"].startswith("First tutorial mission")
    assert "Mission Type:</EM4> Unique, Starter" in output["Tutorial01_MissionDesc"]
    assert "Personal cooldown after success:</EM4> 45 min" in output["Tutorial01_MissionDesc"]
    assert output["Tutorial02_MissionTitle"].startswith("Second tutorial mission")
    assert "Mission Type:</EM4> Unique, Starter" in output["Tutorial02_MissionDesc"]


def test_generated_nested_subcontract_details_use_child_description_and_inherited_metadata(gen_module, tmp_path):
    forge = tmp_path / "forge"
    records = forge / "raw" / "libs" / "foundry" / "records"
    contractgen_dir = records / "contracts" / "contractgenerator"
    standings_dir = records / "reputation" / "standings"
    contractgen_dir.mkdir(parents=True)
    standings_dir.mkdir(parents=True)
    (standings_dir / "parent.xml").write_text(
        '<Standing __ref="standing-parent" displayName="@rank_parent" />',
        encoding="utf-8",
    )
    (standings_dir / "child.xml").write_text(
        '<Standing __ref="standing-child" displayName="@rank_child" />',
        encoding="utf-8",
    )
    _write_mission_location_records(
        records,
        {"locality-stanton": ("star-stanton",)},
        {"star-stanton": "star_stanton_name"},
    )
    _write_mission_tag_records(
        records,
        {"tag-easy": "Easy", "tag-parent": "ParentDestination", "tag-child": "ChildDestination"},
    )
    (contractgen_dir / "nested.xml").write_text(
        """
        <Root>
          <ContractGeneratorHandler_List debugName="Handler_Stanton">
            <defaultAvailability hasPersonalCooldown="1" personalCooldownTime="20"
              personalCooldownTimeVariation="2" canReacceptAfterAbandoning="1"
              abandonedCooldownTime="10">
              <prerequisites><ContractPrerequisite_Locality localityAvailable="locality-stanton" /></prerequisites>
            </defaultAvailability>
            <propertyOverrides>
              <MissionProperty missionVariableName="MissionTargets_BP">
                <value><MissionPropertyValue_ShipSpawnDescriptions><spawnDescriptions>
                  <SpawnDescription_ShipGroup Name="Target"><ships><SpawnDescription_ShipOptions><options>
                    <SpawnDescription_Ship concurrentAmount="1"><tags><tags>
                      <Reference value="tag-easy" />
                    </tags></tags></SpawnDescription_Ship>
                  </options></SpawnDescription_ShipOptions></ships></SpawnDescription_ShipGroup>
                </spawnDescriptions></MissionPropertyValue_ShipSpawnDescriptions></value>
              </MissionProperty>
              <MissionProperty missionVariableName="DropoffLocation_BP1" extendedTextToken="Destination">
                <value><MissionPropertyValue_Location><matchConditions>
                  <DataSetMatchCondition_TagSearch><tagSearch><TagSearchTerm><positiveTags>
                    <Reference value="tag-parent" />
                  </positiveTags></TagSearchTerm></tagSearch></DataSetMatchCondition_TagSearch>
                </matchConditions></MissionPropertyValue_Location></value>
              </MissionProperty>
            </propertyOverrides>
            <Contract debugName="ParentContract" minStanding="standing-parent">
              <ContractStringParam param="Title" value="@parent_title" />
              <ContractStringParam param="Description" value="@parent_desc" />
              <ContractPrerequisite_CompletedContractTags>
                <requiredCompletedContractTags><tags><Reference value="unlock-tag" /></tags></requiredCompletedContractTags>
              </ContractPrerequisite_CompletedContractTags>
              <subContracts><SubContract debugName="ChildLeaf" maxStanding="standing-child">
                <stringParamOverrides>
                  <ContractStringParam param="Title" value="@child_title" />
                  <ContractStringParam param="Description" value="@child_desc" />
                </stringParamOverrides>
                <paramOverrides><intParamOverrides>
                  <ContractIntParam param="PersonalCooldownTime" value="45" />
                  <ContractIntParam param="PersonalCooldownTimeVariation" value="5" />
                </intParamOverrides></paramOverrides>
                <propertyOverrides>
                  <MissionProperty missionVariableName="DropoffLocation_BP1" extendedTextToken="Destination">
                    <value><MissionPropertyValue_Location><matchConditions>
                      <DataSetMatchCondition_TagSearch><tagSearch><TagSearchTerm><positiveTags>
                        <Reference value="tag-child" />
                      </positiveTags></TagSearchTerm></tagSearch></DataSetMatchCondition_TagSearch>
                    </matchConditions></MissionPropertyValue_Location></value>
                  </MissionProperty>
                </propertyOverrides>
              </SubContract></subContracts>
            </Contract>
            <Contract debugName="PrerequisiteSource">
              <ContractStringParam param="Title" value="@prerequisite_title" />
              <ContractResult_CompletionTag tag="unlock-tag" />
            </Contract>
          </ContractGeneratorHandler_List>
        </Root>
        """,
        encoding="utf-8",
    )
    base_ini = tmp_path / "base.ini"
    base_ini.write_text(
        "\n".join(
            (
                "parent_title=Parent mission",
                "parent_desc=Parent description",
                "child_title=Child mission",
                "child_desc=Child description",
                "prerequisite_title=Prerequisite mission",
                "rank_parent=Senior Contractor",
                "rank_child=Veteran Contractor",
                "star_stanton_name=Stanton",
            )
        ),
        encoding="utf-8",
    )

    gen_module.main(base_ini, forge, categories={"mission_rewards"}, max_workers=1)

    output = gen_module.parse_ini(tmp_path / "mission_rewards_enhancements.ini")
    child_details = output["child_desc"]
    assert child_details.startswith("Child description")
    assert "Personal cooldown after success:</EM4> 45 min (variation: 5 min)" in child_details
    assert "Abandoned cooldown:</EM4> 10 min" in child_details
    assert "Static availability locations:</EM4> Stanton" in child_details
    assert "Target (1 ship; filters: Easy)" in child_details
    assert "Possible Dropoff (order 1) pool: criteria: Child Destination" in child_details
    assert "Parent Destination" not in child_details
    assert "<EM4>Minimum Standing:</EM4> Senior Contractor" in child_details
    assert "<EM4>Maximum Standing:</EM4> Veteran Contractor" in child_details
    assert "Completed Contract Prerequisites" not in child_details
    assert "MISSION COOLDOWNS" in output["parent_desc"]


def test_titleless_contract_still_generates_nested_description_details(gen_module, tmp_path):
    forge = tmp_path / "forge"
    records = forge / "raw" / "libs" / "foundry" / "records"
    contractgen_dir = records / "contracts" / "contractgenerator"
    standings_dir = records / "reputation" / "standings"
    contractgen_dir.mkdir(parents=True)
    standings_dir.mkdir(parents=True)
    (standings_dir / "standing.xml").write_text(
        '<Standing __ref="standing-veteran" displayName="@rank_veteran" />',
        encoding="utf-8",
    )
    (contractgen_dir / "titleless.xml").write_text(
        """
        <Root>
          <ContractGeneratorHandler_List debugName="Titleless_Stanton">
            <defaultAvailability hasPersonalCooldown="1" personalCooldownTime="20"
              canReacceptAfterAbandoning="1" abandonedCooldownTime="10" />
            <Contract debugName="TitlelessContract" minStanding="standing-veteran">
              <ContractStringParam param="Description" value="@titleless_desc" />
              <ContractPrerequisite_CompletedContractTags>
                <requiredCompletedContractTags><tags><Reference value="unlock-tag" /></tags></requiredCompletedContractTags>
              </ContractPrerequisite_CompletedContractTags>
              <subContracts><SubContract debugName="TitlelessLeaf">
                <paramOverrides><intParamOverrides>
                  <ContractIntParam param="PersonalCooldownTime" value="45" />
                  <ContractIntParam param="PersonalCooldownTimeVariation" value="5" />
                </intParamOverrides></paramOverrides>
              </SubContract></subContracts>
            </Contract>
            <Contract debugName="PrerequisiteSource">
              <ContractStringParam param="Title" value="@prerequisite_title" />
              <ContractResult_CompletionTag tag="unlock-tag" />
            </Contract>
          </ContractGeneratorHandler_List>
        </Root>
        """,
        encoding="utf-8",
    )
    base_ini = tmp_path / "base.ini"
    base_ini.write_text(
        "titleless_desc=Titleless mission description\n"
        "rank_veteran=Veteran Contractor\n"
        "prerequisite_title=Prerequisite mission\n",
        encoding="utf-8",
    )

    gen_module.main(base_ini, forge, categories={"mission_rewards"}, max_workers=1)

    output = gen_module.parse_ini(tmp_path / "mission_rewards_enhancements.ini")
    details = output["titleless_desc"]
    assert details.startswith("Titleless mission description")
    assert "Personal cooldown after success:</EM4> 45 min (variation: 5 min)" in details
    assert "Abandoned cooldown:</EM4> 10 min" in details
    assert "Minimum Standing:</EM4> Veteran Contractor" in details
    assert "Completed Contract Prerequisites" not in details
    assert "titleless_title" not in output


@pytest.mark.parametrize(
    "entity_path",
    ["entities/spaceships/example.xml", "entities/groundvehicles/example.xml", "actor/actors/argo_atls_example.xml"],
)
@pytest.mark.parametrize("name_source", ["vehicle", "localization", "localized_name", "scitem", "missing", "sentinel"])
@pytest.mark.parametrize("export_mode", ["legacy", "sidecar", "ancillary"])
def test_mission_rewards_resolve_retained_spaceship_names(gen_module, tmp_path, name_source, entity_path, export_mode):
    forge = tmp_path / "forge"
    records = forge / "raw/libs/foundry/records"
    entity = records / entity_path
    contracts = records / "contracts/contractgenerator"
    scitem = records / "entities/scitem"
    for folder in (entity.parent, contracts, scitem):
        folder.mkdir(parents=True)
    pointer = "@ship_name" if name_source != "sentinel" else "@LOC_EMPTY"
    name_element = (
        f'<Localization Name="{pointer}"/>'
        if name_source == "localization"
        else f'<VehicleComponentParams vehicleName="{pointer}"/>'
    )
    if name_source == "localized_name":
        name_element = f'<localizedName value="{pointer}"/>'
    metadata = ""
    if export_mode != "legacy":
        metadata = f' __type="{"EntityClassDefinition" if export_mode == "sidecar" else "UseChannelArchetype"}" __path="libs/foundry/records/{entity_path}"'
        if entity_path.startswith("actor/"):
            entity.write_text('<Example __type="EntityClassDefinition"/>', encoding="utf-8")
        entity = entity.with_name("uuid.xml")
    entity.write_text(
        f'<Example __ref="ship-ref"{metadata}>{name_element}</Example>',
        encoding="utf-8",
    )
    if name_source == "scitem":
        (scitem / "example.xml").write_text(
            '<Entity __ref="ship-ref"><Localization Name="@scitem_name"/></Entity>',
            encoding="utf-8",
        )
    (contracts / "example.xml").write_text(
        '<ContractGenerator><ContractGeneratorHandler_List debugName="example_Stanton">'
        '<Contract debugName="example_Stanton"><ContractStringParam param="Title" value="@mission_title"/>'
        '<ContractStringParam param="Description" value="@mission_desc"/>'
        '<ContractResult_Item entityClass="ship-ref"/>'
        "</Contract></ContractGeneratorHandler_List></ContractGenerator>",
        encoding="utf-8",
    )
    base = tmp_path / "base.ini"
    base.write_text(
        "mission_title=Example mission\nmission_desc=Example description\nscitem_name=Primary item\nLOC_EMPTY=Placeholder\n"
        + ("" if name_source == "missing" else "ship_name=Example ship\n"),
        encoding="utf-8",
    )
    gen_module.main(base, forge, categories={"mission_rewards"}, max_workers=1)
    output = gen_module.parse_ini(tmp_path / "mission_rewards_enhancements.ini")
    description = output.get("mission_desc", "")
    if name_source in {"missing", "sentinel"} or (export_mode == "ancillary" and name_source != "scitem"):
        assert "ITEM REWARDS" not in description
    else:
        assert "ITEM REWARDS" in description
        assert ("Primary item" if name_source == "scitem" else "Example ship") in description
        if name_source == "scitem":
            assert "Example ship" not in description


def test_cooler_formatter_outputs_cooling_and_power(gen_module):
    root = _xml(
        """
        <Entity>
          <ItemResourceDeltaGeneration>
            <generation resource="Coolant"><resourceAmountPerSecond><SStandardResourceUnit standardResourceUnits="350" /></resourceAmountPerSecond></generation>
            <consumption resource="Power"><resourceAmountPerSecond><SPowerSegmentResourceUnit units="2.4" /></resourceAmountPerSecond></consumption>
          </ItemResourceDeltaGeneration>
          <itemResourceParams overheatTemperature="9000" />
          <SHealthComponentParams Health="1200" />
        </Entity>
        """
    )
    out = gen_module.enhancements_cooler(root)
    assert "Cooling Rate:" in out
    assert "Power Draw:" in out
    assert "Overheat Temp:" in out
    assert "Component HP:" in out


def test_powerplant_formatter_outputs_power_and_distortion(gen_module):
    root = _xml(
        """
        <Entity>
          <ItemResourceDeltaGeneration>
            <generation resource="Power"><resourceAmountPerSecond><SPowerSegmentResourceUnit units="18.5" /></resourceAmountPerSecond></generation>
          </ItemResourceDeltaGeneration>
          <itemResourceParams overheatTemperature="12000" />
          <SDistortionParams Maximum="650" />
          <SHealthComponentParams Health="1500" />
        </Entity>
        """
    )
    out = gen_module.enhancements_powerplant(root)
    assert "Power Output:" in out
    assert "Overheat Temp:" in out
    assert "Max Distortion:" in out
    assert "Component HP:" in out


def test_quantum_drive_formatter_outputs_core_metrics(gen_module):
    root = _xml(
        """
        <Entity>
          <SCItemQuantumDriveParams quantumFuelRequirement="0.0042" />
          <params __type="SQuantumDriveParams" driveSpeed="210000000" spoolUpTime="3" cooldownTime="9.5" calibrationRate="0.8" minCalibrationRequirement="100" maxCalibrationRequirement="500" stageOneAccelRate="12" stageTwoAccelRate="25" />
          <ItemResourceDeltaConversion>
            <consumption resource="Power"><resourceAmountPerSecond><SPowerSegmentResourceUnit units="4" /></resourceAmountPerSecond></consumption>
            <consumption resource="QuantumFuel"><resourceAmountPerSecond><SStandardResourceUnit standardResourceUnits="1.5" /></resourceAmountPerSecond></consumption>
          </ItemResourceDeltaConversion>
          <itemResourceParams overheatTemperature="18000" />
          <SDistortionParams Maximum="500" />
          <SHealthComponentParams Health="1000" />
        </Entity>
        """
    )
    out = gen_module.enhancements_quantum_drive(root)
    assert "QT Speed:" in out
    assert "Fuel/Gm:" in out
    assert "QT Fuel Use:" in out
    assert "Power Draw:" in out
    assert "Max Distortion:" in out


def test_quantum_drive_formatter_supports_tag_type_and_missing_spool(gen_module):
    root = _xml(
        """
        <Entity>
          <SCItemQuantumDriveParams quantumFuelRequirement="0.0010" />
          <SQuantumDriveParams driveSpeed="100000000" calibrationRate="0.5" />
        </Entity>
        """
    )
    out = gen_module.enhancements_quantum_drive(root)
    assert "QT Speed:" in out
    assert "Spool: ?" in out
    assert "Cal Rate:" in out


def test_cooler_formatter_skips_placeholder_overheat(gen_module):
    root = _xml(
        """
        <Entity>
          <ItemResourceDeltaGeneration>
            <generation resource="Coolant"><resourceAmountPerSecond><SStandardResourceUnit standardResourceUnits="120" /></resourceAmountPerSecond></generation>
          </ItemResourceDeltaGeneration>
          <itemResourceParams overheatTemperature="450000" />
        </Entity>
        """
    )
    out = gen_module.enhancements_cooler(root)
    assert "Cooling Rate:" in out
    assert "Overheat Temp:" not in out


def test_powerplant_formatter_includes_non_numeric_overheat(gen_module):
    root = _xml(
        """
        <Entity>
          <ItemResourceDeltaGeneration>
            <generation resource="Power"><resourceAmountPerSecond><SPowerSegmentResourceUnit units="9" /></resourceAmountPerSecond></generation>
          </ItemResourceDeltaGeneration>
          <itemResourceParams overheatTemperature="N/A" />
        </Entity>
        """
    )
    out = gen_module.enhancements_powerplant(root)
    assert "Power Output:" in out
    assert "Overheat Temp:" in out


def test_script_formatters_are_bound_to_extracted_module(gen_module):
    assert gen_module.enhancements_shield is enhancement_formatters.enhancements_shield
    assert gen_module.enhancements_missile is enhancement_formatters.enhancements_missile
    assert gen_module.enhancements_radar is enhancement_formatters.enhancements_radar
    assert gen_module.enhancements_mission is enhancement_formatters.enhancements_mission
    assert gen_module.enhancements_weapon is enhancement_formatters.enhancements_weapon
    assert gen_module.enhancements_ship_dataforge is enhancement_formatters.enhancements_ship_dataforge
    assert gen_module.enhancements_fps_attachment is enhancement_formatters.enhancements_fps_attachment
    assert gen_module.enhancements_ship_fuel is enhancement_formatters.enhancements_ship_fuel
    assert gen_module.enhancements_countermeasure is enhancement_formatters.enhancements_countermeasure
    assert gen_module.enhancements_lifesupport is enhancement_formatters.enhancements_lifesupport
    assert gen_module.enhancements_cooler is enhancement_formatters.enhancements_cooler
    assert gen_module.enhancements_powerplant is enhancement_formatters.enhancements_powerplant
    assert gen_module.enhancements_quantum_drive is enhancement_formatters.enhancements_quantum_drive
