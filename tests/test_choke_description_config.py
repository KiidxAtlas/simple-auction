"""Choke size and type in the generated description: part of the default
description layout, upgraded from the older defaults once, kept when the user
chooses otherwise, and only written for a shotgun Type."""

import json

import pytest

from simple_auction.models import Lot
from simple_auction.services.config import Config
from simple_auction.services.title_layout import (
    DEFAULT_DESC_FIELDS,
    FIELD_LABELS,
    PRE_CHOKE_DEFAULT_DESC_FIELDS,
    PREVIOUS_DEFAULT_DESC_FIELDS,
    desc_line_map,
    validate_desc,
)

OLD_DEFAULTS = [
    list(PREVIOUS_DEFAULT_DESC_FIELDS),
    list(PRE_CHOKE_DEFAULT_DESC_FIELDS),
]


def _write_settings(path, desc_fields, **extra):
    data = {"base_dir": str(path.parent), "photos_dir": str(path.parent)}
    if desc_fields is not None:
        data["desc_fields"] = desc_fields
    data.update(extra)
    path.write_text(json.dumps(data))
    return path


def test_default_description_lists_choke_after_barrel_length():
    assert Config().desc_fields == [
        "caliber",
        "gun_type",
        "barrel_length",
        "choke_size",
        "choke_type",
    ]


@pytest.mark.parametrize("old", OLD_DEFAULTS)
def test_untouched_old_default_upgrades_to_current_default(tmp_path, old):
    path = _write_settings(tmp_path / "config.json", old)
    assert Config.load(path).desc_fields == list(DEFAULT_DESC_FIELDS)


@pytest.mark.parametrize(
    "custom",
    [[], ["caliber"], ["gun_type", "caliber"], ["caliber", "gun_type", "choke_size"]],
)
def test_custom_and_empty_descriptions_are_preserved(tmp_path, custom):
    path = _write_settings(tmp_path / "config.json", custom)
    assert Config.load(path).desc_fields == custom


def test_missing_setting_uses_current_default(tmp_path):
    path = _write_settings(tmp_path / "config.json", None)
    assert Config.load(path).desc_fields == list(DEFAULT_DESC_FIELDS)


@pytest.mark.parametrize("old", OLD_DEFAULTS)
def test_intentional_removal_of_choke_survives_reload(tmp_path, old):
    # Saving a former default subset with the marker is a choice, not an old file.
    path = tmp_path / "config.json"
    Config(base_dir=tmp_path, photos_dir=tmp_path, desc_fields=list(old)).save(path)
    assert Config.load(path).desc_fields == list(old)


def test_marked_settings_keep_a_former_default_subset(tmp_path):
    path = _write_settings(
        tmp_path / "config.json",
        ["caliber", "gun_type", "barrel_length"],
        desc_fields_configurable=True,
    )
    assert Config.load(path).desc_fields == ["caliber", "gun_type", "barrel_length"]


def test_saved_settings_write_the_upgrade_marker(tmp_path):
    path = tmp_path / "config.json"
    Config(base_dir=tmp_path, photos_dir=tmp_path).save(path)
    assert json.loads(path.read_text())["desc_fields_configurable"] is True


def test_choke_fields_are_valid_built_in_description_fields():
    assert all(key in FIELD_LABELS for key in DEFAULT_DESC_FIELDS)
    assert validate_desc(list(DEFAULT_DESC_FIELDS)) == list(DEFAULT_DESC_FIELDS)


def test_shotgun_choke_lines_are_written_in_layout_order():
    lot = Lot(
        1,
        gun_type="Pump Shotgun",
        caliber="12 ga",
        barrel_length="28",
        choke_size="Full",
        choke_type="Screw-in",
    )
    lines = desc_line_map(lot, list(DEFAULT_DESC_FIELDS), FIELD_LABELS)
    assert list(lines.values()) == [
        "Caliber: 12 ga",
        "Type: Pump Shotgun",
        "Barrel length: 28",
        "Choke size: Full",
        "Choke type: Screw-in",
    ]


@pytest.mark.parametrize("gun_type", ["Rifle", "Handgun", ""])
def test_hidden_choke_values_do_not_reach_non_shotgun_descriptions(gun_type):
    lot = Lot(
        1,
        gun_type=gun_type,
        caliber="",
        choke_size="Full",
        choke_type="Screw-in",
    )
    assert desc_line_map(lot, list(DEFAULT_DESC_FIELDS), FIELD_LABELS) == (
        {"gun_type": f"Type: {gun_type}"} if gun_type else {}
    )
