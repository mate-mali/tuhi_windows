#!/usr/bin/env python3
#
# Plain-Python replacement for tuhi/config.py — no GObject dependency.
# Stores device registrations and drawings under %LOCALAPPDATA%\tuhi.
#

import configparser
import logging
import os
import re
from pathlib import Path

from tuhi.protocol import ProtocolVersion
from tuhi.win.drawing import Drawing

logger = logging.getLogger('tuhi.win.config')

_BTADDR_RE = re.compile(r'^([0-9A-F]{2}[:\-]){5}[0-9A-F]{2}$')


def is_btaddr(addr: str) -> bool:
    return _BTADDR_RE.match(addr) is not None


def _addr_to_dir(addr: str) -> str:
    """Convert a BT address to a Windows-safe directory name (colons → hyphens)."""
    return addr.replace(':', '-')


def _dir_to_addr(dirname: str) -> str:
    """Reverse of _addr_to_dir — hyphens back to colons."""
    return dirname.replace('-', ':')


def _default_base_path() -> Path:
    local_app_data = os.environ.get('LOCALAPPDATA')
    if local_app_data:
        return Path(local_app_data) / 'tuhi'
    return Path.home() / 'AppData' / 'Local' / 'tuhi'


class TuhiConfig:
    """
    Singleton that manages persisted device configuration and stored drawings.
    Configuration lives under %LOCALAPPDATA%\\tuhi\\<BT-address>\\settings.ini.
    Drawings are stored as JSON files in the same directory.
    """

    _instance = None
    _base_path: Path = None

    def __new__(cls):
        if cls._instance is None:
            inst = super().__new__(cls)
            inst._devices = {}
            inst.peek_at_drawing = False
            inst._base_path = cls._base_path or _default_base_path()
            inst._base_path.mkdir(parents=True, exist_ok=True)
            logger.debug(f'Config directory: {inst._base_path}')
            inst._scan_config_dir()
            cls._instance = inst
        return cls._instance

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def log_dir(self) -> Path:
        """Directory used for raw YAML communication logs."""
        return self._base_path

    @property
    def devices(self) -> dict:
        """Dict keyed by Bluetooth address → configparser section proxy."""
        return self._devices

    def new_device(self, address: str, device_uuid: str, protocol: ProtocolVersion) -> None:
        """Persist a newly paired device to disk."""
        if not is_btaddr(address):
            raise ValueError(f'Invalid Bluetooth address: {address!r}')
        if len(device_uuid) != 12:
            raise ValueError(f'UUID must be 12 hex characters, got {len(device_uuid)!r}')
        if protocol == ProtocolVersion.ANY:
            raise ValueError('Cannot persist ProtocolVersion.ANY')

        path = self._base_path / _addr_to_dir(address)
        path.mkdir(exist_ok=True)
        ini_path = path / 'settings.ini'

        writer = configparser.ConfigParser()
        writer.optionxform = str          # preserve case
        writer.read(ini_path)
        writer['Device'] = {
            'Address': address,
            'UUID': device_uuid,
            'Protocol': protocol.name.lower(),
        }
        with open(ini_path, 'w') as fh:
            writer.write(fh)

        reader = configparser.ConfigParser()
        reader.read(ini_path)
        self._devices[address.upper()] = reader['Device']
        logger.debug(f'{address}: device configuration saved')

    def store_drawing(self, address: str, drawing: Drawing) -> None:
        """Write a Drawing object to disk as JSON."""
        if not is_btaddr(address):
            raise ValueError(f'Invalid Bluetooth address: {address!r}')
        if address not in self._devices:
            logger.error(f'{address}: cannot store drawing — device not registered')
            return
        out = self._base_path / _addr_to_dir(address) / f'{drawing.timestamp}.json'
        with open(out, 'w') as fh:
            fh.write(drawing.to_json())
        logger.debug(f'{address}: drawing {drawing.timestamp} saved to {out}')

    def load_drawings(self, address: str) -> list:
        """Load all stored drawings for *address* from disk."""
        if not is_btaddr(address):
            raise ValueError(f'Invalid Bluetooth address: {address!r}')
        if address not in self._devices:
            return []
        device_dir = self._base_path / _addr_to_dir(address)
        return [Drawing.from_json(p) for p in device_dir.glob('*.json')]

    # ------------------------------------------------------------------
    # Class-level helpers
    # ------------------------------------------------------------------

    @classmethod
    def set_base_path(cls, path) -> None:
        """Must be called *before* the singleton is first accessed."""
        if cls._instance is not None:
            logger.error('set_base_path called after singleton was created — ignored')
            return
        cls._base_path = Path(path)

    @classmethod
    def reset(cls) -> None:
        """Destroy the singleton (for testing)."""
        cls._instance = None
        cls._base_path = None

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _scan_config_dir(self) -> None:
        for directory in self._base_path.iterdir():
            if not directory.is_dir():
                continue
            # Directory name uses hyphens; convert back to colon form for validation
            btaddr = _dir_to_addr(directory.name)
            if not is_btaddr(btaddr):
                continue
            ini_path = directory / 'settings.ini'
            if not ini_path.is_file():
                continue
            config = configparser.ConfigParser()
            config.read(ini_path)
            stored_addr = config['Device']['Address']
            if stored_addr.upper() != btaddr.upper():
                logger.warning(f'{btaddr}: address mismatch in settings.ini — skipped')
                continue
            if 'Protocol' not in config['Device']:
                config['Device']['Protocol'] = ProtocolVersion.ANY.name.lower()
            # Always key by canonical colon form
            self._devices[stored_addr.upper()] = config['Device']
            logger.debug(f'{stored_addr}: loaded configuration')
