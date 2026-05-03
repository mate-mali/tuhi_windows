# tuhi/win/userconfig.py — User-facing YAML configuration loader.
#
# Settings are read from tuhi.yaml.  The file is searched in order:
#   1. The path given with --config on the CLI
#   2. Next to tuhi-win.py (repo root)
#   3. %LOCALAPPDATA%\tuhi\tuhi.yaml
#
# All fields are optional.  CLI flags always override config-file values.

import logging
import os
from pathlib import Path

logger = logging.getLogger('tuhi.win.userconfig')

_CREDENTIAL_TARGET = 'tuhi_azure_vision'

# Default search order when no explicit path is given.
_SEARCH_PATHS = [
    Path(__file__).parents[2] / 'tuhi.yaml',                          # repo root
    Path(os.environ.get('LOCALAPPDATA', '~')) / 'tuhi' / 'tuhi.yaml', # %LOCALAPPDATA%\tuhi\
]


class UserConfig:
    """Settings loaded from tuhi.yaml.  All attributes default to None."""

    def __init__(self):
        self.device_address: str | None = None   # BT address of the folio
        self.drawings_dir: Path | None = None    # SVG / PNG / JSON output
        self.notes_dir: Path | None = None       # daily notes-YYYY-MM-DD.md output
        self.ocr_enabled: bool = False           # True when azure credentials are present
        self.azure_endpoint: str | None = None   # Azure AI Vision endpoint URL
        self.azure_key: str | None = None        # Azure subscription key
        self.save_json: bool = False             # save raw .json alongside SVG


def load(path: Path = None) -> UserConfig:
    """
    Load tuhi.yaml from *path* (or search default locations).
    Returns an empty UserConfig if no file is found or YAML is unavailable.
    """
    cfg = UserConfig()

    # --- locate the file ---
    if path is None:
        for candidate in _SEARCH_PATHS:
            if candidate.exists():
                path = candidate
                break

    if path is None:
        return cfg   # no config file found — use all defaults

    # --- parse ---
    try:
        import yaml
    except ImportError:
        logger.warning(
            'PyYAML is not installed; tuhi.yaml will be ignored. '
            'Run: pip install pyyaml'
        )
        return cfg

    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = yaml.safe_load(fh) or {}
    except Exception as exc:
        logger.warning(f'Could not read {path}: {exc}')
        return cfg

    logger.debug(f'Loaded user config from {path}')

    if addr := data.get('device_address'):
        cfg.device_address = str(addr).upper().strip()

    if d := data.get('drawings_dir'):
        cfg.drawings_dir = Path(d)

    if n := data.get('notes_dir'):
        cfg.notes_dir = Path(n)

    ocr = data.get('ocr') or {}
    if e := ocr.get('azure_endpoint'):
        cfg.azure_endpoint = str(e)
    if k := ocr.get('azure_key'):
        cfg.azure_key = str(k)
    if cfg.azure_endpoint and cfg.azure_key:
        cfg.ocr_enabled = True

    # Fill in any missing credentials from Windows Credential Manager.
    if not (cfg.azure_endpoint and cfg.azure_key):
        _load_credential_manager(cfg)

    if data.get('save_json'):
        cfg.save_json = True

    return cfg


def _load_credential_manager(cfg: 'UserConfig') -> None:
    """Try to fill missing Azure credentials from Windows Credential Manager."""
    try:
        import keyring
        cred = keyring.get_credential(_CREDENTIAL_TARGET, None)
        if cred:
            if not cfg.azure_endpoint:
                cfg.azure_endpoint = cred.username
            if not cfg.azure_key:
                cfg.azure_key = cred.password
            if cfg.azure_endpoint and cfg.azure_key:
                cfg.ocr_enabled = True
                logger.debug('Azure credentials loaded from Windows Credential Manager')
    except Exception as exc:
        logger.debug(f'Credential Manager lookup skipped: {exc}')
