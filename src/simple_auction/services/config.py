"""App settings, and where files live.

<main folder>/
    auctions/   41000.xlsx, 42000.xlsx, ...
    data/       41000 details.json, serial_years.json, conditions.yaml
    photos/     auction 41000 photos/ ...   (photos folder is its own setting)
"""

import json
import logging
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from simple_auction.constants import AUCTION_STEP, PHOTO_FOLDER_NAME
from simple_auction.services import conditions, serial_links, storage
from simple_auction.services.conditions import ConditionOption, ConditionsFileError
from simple_auction.services.network import Sharing
from simple_auction.services.serial_links import SerialLink
from simple_auction.services.shipping_pricing import validate_rules
from simple_auction.services.title_layout import (
    DEFAULT_DESC_FIELDS,
    DEFAULT_FIELDS,
    LEGACY_DEFAULT_FIELDS,
    PRE_CHOKE_DEFAULT_DESC_FIELDS,
    PREVIOUS_DEFAULT_DESC_FIELDS,
    PREVIOUS_DEFAULT_FIELDS,
    CustomField,
    custom_fields_from_json,
    custom_fields_to_json,
    validate,
    validate_desc,
)

log = logging.getLogger(__name__)

CONFIG_PATH = Path.home() / ".config" / "simple-auction" / "config.json"


def _default_base_dir() -> Path:
    return Path.home() / "Documents" / "simple-auction"


def _default_photos_dir() -> Path:
    return _default_base_dir() / "photos"


class ConfigFileError(ValueError):
    """Settings need explicit recovery; never silently switch data folders."""


@dataclass
class Config:
    base_dir: Path = field(default_factory=_default_base_dir)
    photos_dir: Path = field(default_factory=_default_photos_dir)
    step: int = AUCTION_STEP
    # Set in Settings to continue from your real series; see next_auction().
    start_at: int | None = None
    # Links shown under the Serial # field.
    serial_links: list[SerialLink] = field(
        default_factory=lambda: list(serial_links.DEFAULT_LINKS)
    )
    # Condition choices, in dropdown order. New lots start with none.
    # Kept in data/conditions.yaml (see load_conditions), not config.json.
    conditions: list[ConditionOption] = field(
        default_factory=lambda: list(conditions.DEFAULT_CONDITIONS)
    )
    # Why conditions.yaml couldn't be read at startup, if it couldn't.
    conditions_error: str | None = field(default=None, compare=False)
    # None keeps the OS theme for settings created before the manual toggle.
    dark_mode: bool | None = None
    dyslexic_font: bool = False
    font_size: str = "medium"
    sharing: Sharing = field(default_factory=Sharing)
    title_fields: list[str] = field(default_factory=lambda: list(DEFAULT_FIELDS))
    # Fields written as "Label: value" lines at the top of the description.
    desc_fields: list[str] = field(default_factory=lambda: list(DEFAULT_DESC_FIELDS))
    # Fields added in Settings → Listing fields (values are kept per lot).
    custom_fields: list[CustomField] = field(default_factory=list)
    # Unlocked by entering the access key in Settings → Research; shows the
    # Output (history) page in the header.
    history_access: bool = False
    shipping_markup_rules: list[dict[str, str]] = field(default_factory=list)

    @property
    def auctions_dir(self) -> Path:
        """The auction Excel files."""
        return self.base_dir / "auctions"

    @property
    def conditions_path(self) -> Path:
        return self.data_dir / conditions.FILE_NAME

    @property
    def data_dir(self) -> Path:
        """The app's own JSON files (lot details, serial table)."""
        return self.base_dir / "data"

    def auction_photos_dir(self, auction_no: int) -> Path:
        """e.g. <photos_dir>/auction 41000 photos"""
        return self.photos_dir / PHOTO_FOLDER_NAME.format(auction=auction_no)

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> Config:
        if not path.exists():
            config = cls()
            config.conditions_error = config.load_conditions()
            return config
        try:
            config, data = cls._from_bytes(path.read_bytes())
        except (ValueError, TypeError, OSError) as e:
            raise ConfigFileError(f"Cannot load settings from {path}: {e}") from e
        # 0.1.1 kept conditions in config.json; they move to conditions.yaml.
        config.conditions_error = config.load_conditions(data.get("conditions"))
        return config

    @classmethod
    def _from_bytes(cls, raw: bytes) -> tuple[Config, dict]:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise TypeError("settings must be an object")
        base = data.get("base_dir") or data.get("auctions_dir") or _default_base_dir()
        photos = data.get("photos_dir", _default_photos_dir())
        step = int(data.get("step", AUCTION_STEP))
        start = data.get("start_at")
        dark_mode = data.get("dark_mode")
        if dark_mode is not None and type(dark_mode) is not bool:
            raise TypeError("dark_mode must be true, false or null")
        dyslexic_font = data.get("dyslexic_font", False)
        history_access = data.get("history_access", False)
        if type(history_access) is not bool:
            raise TypeError("history_access must be true or false")
        font_size = data.get("font_size", "medium")
        if type(dyslexic_font) is not bool:
            raise TypeError("dyslexic_font must be true or false")
        if not isinstance(font_size, str) or font_size not in (
            "small",
            "medium",
            "large",
        ):
            raise ValueError("font_size must be small, medium or large")
        if step <= 0 or (start is not None and (type(start) is not int or start < 0)):
            raise ValueError("invalid auction numbering settings")
        sharing = Sharing(**data.get("sharing", {}))
        sharing.validate()
        custom = custom_fields_from_json(data.get("custom_fields"))
        title_fields = validate(data.get("title_fields", list(DEFAULT_FIELDS)), custom)
        # Earlier built-in defaults become the current one; a layout the user
        # changed is kept as it is.
        if title_fields in (list(LEGACY_DEFAULT_FIELDS), list(PREVIOUS_DEFAULT_FIELDS)):
            title_fields = list(DEFAULT_FIELDS)
        desc_fields = validate_desc(
            data.get("desc_fields", list(DEFAULT_DESC_FIELDS)), custom
        )
        # Settings written before the marker below are upgraded once; after that
        # the saved list is what the user chose, even if it matches an old default.
        if data.get("desc_fields_configurable") is not True and desc_fields in (
            list(PREVIOUS_DEFAULT_DESC_FIELDS),
            list(PRE_CHOKE_DEFAULT_DESC_FIELDS),
        ):
            desc_fields = list(DEFAULT_DESC_FIELDS)
        config = cls(
            base_dir=Path(base),
            photos_dir=Path(photos),
            step=step,
            start_at=start,
            serial_links=serial_links.from_json(
                data.get("serial_links"),
                add_official=data.get("serial_links_configurable") is not True,
            ),
            dark_mode=dark_mode,
            dyslexic_font=dyslexic_font,
            history_access=history_access,
            font_size=font_size,
            sharing=sharing,
            title_fields=title_fields,
            desc_fields=desc_fields,
            custom_fields=custom,
            shipping_markup_rules=validate_rules(data.get("shipping_markup_rules", [])),
        )
        return config, data

    @classmethod
    def recover(cls, path: Path, replacement: Config | None = None) -> Config:
        """Explicit recovery: preserve damaged settings before replacing them.

        Without a replacement, restore the last known-good settings backup.
        """
        if replacement is None:
            raw = path.with_suffix(".json.bak").read_bytes()
            replacement, _ = cls._from_bytes(raw)
        else:
            raw = replacement._encode()
        if path.exists():
            preserved = path.with_name(f"{path.name}.invalid-{uuid.uuid4().hex}")
            storage.atomic_write(preserved, path.read_bytes())
        storage.atomic_write(path, raw)
        replacement.conditions_error = replacement.load_conditions()
        return replacement

    def _encode(self) -> bytes:
        data = {
            "base_dir": str(self.base_dir),
            "photos_dir": str(self.photos_dir),
            "step": self.step,
            "start_at": self.start_at,
            "serial_links": serial_links.to_json(self.serial_links),
            "serial_links_configurable": True,
            "dark_mode": self.dark_mode,
            "dyslexic_font": self.dyslexic_font,
            "font_size": self.font_size,
            "history_access": self.history_access,
            "sharing": vars(self.sharing),
            "title_fields": self.title_fields,
            "desc_fields": self.desc_fields,
            "desc_fields_configurable": True,
            "custom_fields": custom_fields_to_json(self.custom_fields),
            "shipping_markup_rules": validate_rules(self.shipping_markup_rules),
        }
        return json.dumps(data, indent=2).encode("utf-8")

    def save(self, path: Path = CONFIG_PATH) -> None:
        raw = self._encode()
        self._from_bytes(raw)  # validate before replacing any settings
        if path.exists():
            previous = path.read_bytes()
            try:
                self._from_bytes(previous)
            except ValueError, TypeError:
                raise ConfigFileError(
                    f"Cannot overwrite damaged settings at {path}; recover them first."
                ) from None
            storage.atomic_write(path.with_suffix(".json.bak"), previous)
        storage.atomic_write(path, raw)

    def load_conditions(self, legacy: object = None) -> str | None:
        """Read data/conditions.yaml into `conditions`.

        Missing files use the current list or migrated legacy settings.
        Exact unmodified starter lists are upgraded to today's empty-note defaults,
        including in existing YAML files; custom lists are preserved. Unreadable
        files are left untouched and the problem is returned as a message.
        """
        path = self.conditions_path
        if path.exists():
            try:
                self.conditions = conditions.load_file(path)
            except ConditionsFileError as e:
                log.warning("%s", e)
                return str(e)
            if self.conditions in (
                conditions.LEGACY_DEFAULT_CONDITIONS,
                conditions.PREVIOUS_DEFAULT_CONDITIONS,
            ):
                self.conditions = list(conditions.DEFAULT_CONDITIONS)
                self.save_conditions()
            return None
        if legacy is not None:
            self.conditions = conditions.from_json(legacy)
        if self.conditions in (
            conditions.LEGACY_DEFAULT_CONDITIONS,
            conditions.PREVIOUS_DEFAULT_CONDITIONS,
        ):
            self.conditions = list(conditions.DEFAULT_CONDITIONS)
        self.save_conditions()
        return None

    def save_conditions(self) -> None:
        try:
            conditions.save_file(self.conditions_path, self.conditions)
        except OSError as e:
            log.warning("Couldn't write %s: %s", self.conditions_path, e)

    def move_old_files(self) -> None:
        """Move files from the old flat layout into auctions/ and data/.

        Only moves a file if nothing with that name is already at the new place.
        """
        if not self.base_dir.is_dir():
            return
        moves = []
        for p in self.base_dir.iterdir():
            if p.suffix == ".xlsx" and p.stem.isdigit():
                moves.append((p, self.auctions_dir / p.name))
            elif p.name == "serial_years.json" or p.name.endswith(" details.json"):
                moves.append((p, self.data_dir / p.name))
        for src, dest in moves:
            if dest.exists():
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dest)
            log.info("Moved %s to %s", src.name, dest.parent)
