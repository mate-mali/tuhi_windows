#!/usr/bin/env python3
"""
tuhi-daemon.py — Continuous sync daemon for Wacom SmartPad on Windows.

Loops every N minutes (default 5), downloads new drawings, exports them as
timestamped PNG/SVG/JSON files, and appends OCR transcriptions to a daily
markdown file.  Designed to run indefinitely via Task Scheduler or manually.

Usage:
    python tuhi-daemon.py                  # uses tuhi.yaml for all settings
    python tuhi-daemon.py --interval 10    # poll every 10 minutes
    python tuhi-daemon.py --once           # run one sync cycle then exit
    python tuhi-daemon.py --config D:\\path\\to\\tuhi.yaml

Task Scheduler tip — create a basic task with:
    Program:   pythonw.exe          (no console window)
    Arguments: D:\\path\\to\\tuhi-daemon.py
    Start in:  D:\\path\\to\\tuhi\\

Requirements:
    pip install bleak svgwrite pycairo pyyaml google-generativeai
"""

import argparse
import json
import logging
import sys, os
import time
from datetime import datetime, timezone
from pathlib import Path

# ── make tuhi package importable when run from the repo root ──────────────────
sys.path.insert(0, str(Path(__file__).parent))

from tuhi.win import userconfig
from tuhi.win.ble import WinBleDevice
from tuhi.win.config import TuhiConfig, _addr_to_dir
from tuhi.win.export import JsonPng, JsonSvg
from tuhi.win.wacom import make_device

# ── logging ───────────────────────────────────────────────────────────────────
LOG_FORMAT = '%(asctime)s %(levelname)-8s %(name)s: %(message)s'
LOG_DATEFMT = '%Y-%m-%d %H:%M:%S'

logging.basicConfig(format=LOG_FORMAT, datefmt=LOG_DATEFMT, level=logging.WARNING)
logger = logging.getLogger('tuhi-daemon')

# ── constants ─────────────────────────────────────────────────────────────────
MAX_ITERATIONS = 1_000_000
MAX_CONNECT_ATTEMPTS = 15
RETRY_DELAY_SECONDS = 0  # wait between BLE connection retries


# ─────────────────────────────────────────────────────────────────────────────
# BLE helpers
# ─────────────────────────────────────────────────────────────────────────────

def _connect_with_retry(address: str, device_name: str) -> WinBleDevice | None:
    """
    Try to connect to the BLE device up to MAX_CONNECT_ATTEMPTS times.
    Returns a connected WinBleDevice, or None if all attempts fail.
    """
    print(f'[BLE] Connecting to {device_name} ({address})...')
    for attempt in range(1, MAX_CONNECT_ATTEMPTS + 1):
        print(f'[BLE] Attempt {attempt}/{MAX_CONNECT_ATTEMPTS}...', end=' ', flush=True)
        ble = WinBleDevice(address, device_name)
        try:
            ble.connect(timeout=45.0)
            print('OK')
            logger.info(f'Connected to {address} (attempt {attempt})')
            return ble
        except Exception as exc:
            reason = str(exc) or type(exc).__name__
            # Disconnect to release any half-open BLE connection before
            # the next attempt — prevents "Characteristic not found" errors
            # caused by stale connection state on the Windows BLE stack.
            try:
                ble.disconnect()
            except Exception:
                pass
            if attempt < MAX_CONNECT_ATTEMPTS:
                print(f'FAILED — {reason}')
                print(
                    f'[BLE] Waiting {RETRY_DELAY_SECONDS}s before retry '
                    f'({MAX_CONNECT_ATTEMPTS - attempt} attempt(s) left)...'
                )
                time.sleep(RETRY_DELAY_SECONDS)
            else:
                print(f'FAILED — {reason}')
                print(
                    f'[BLE] Could not connect after {MAX_CONNECT_ATTEMPTS} attempts. '
                    f'Skipping this cycle.'
                )
                logger.warning(
                    f'Sync error: could not connect to {address} after '
                    f'{MAX_CONNECT_ATTEMPTS} attempts. Last error: {exc}'
                )
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Export helpers
# ─────────────────────────────────────────────────────────────────────────────

def _timestamp_stem(unix_ts: float) -> str:
    """Return a filesystem-safe timestamp string: 20260423-143052."""
    dt = datetime.fromtimestamp(unix_ts, tz=timezone.utc)
    return dt.strftime('%Y%m%d-%H%M%S')


def _export_drawing(drawing, drawings_dir: Path,
                    orientation: str = 'portrait',
                    save_json: bool = False,
                    needs_png: bool = False) -> Path | None:
    """
    Save drawing as SVG (and optionally JSON/PNG) in *drawings_dir*.
    Filenames use the drawing's timestamp so they sort chronologically.
    Returns the path to the PNG file if needs_png is True, else None.
    """
    drawings_dir.mkdir(parents=True, exist_ok=True)
    stem = _timestamp_stem(drawing.timestamp)

    json_str = drawing.to_json()
    json_data = json.loads(json_str)

    if save_json:
        json_path = drawings_dir / f'{stem}.json'
        with open(json_path, 'w', encoding='utf-8') as fh:
            fh.write(json_str)

    svg_path = drawings_dir / f'{stem}.svg'
    JsonSvg(json_data, orientation, str(svg_path))
    logger.info(f'Exported drawing → {svg_path}')

    if needs_png:
        png_path = drawings_dir / f'{stem}.png'
        JsonPng(json_data, orientation, str(png_path))
        return png_path

    return None


# ─────────────────────────────────────────────────────────────────────────────
# OCR helpers
# ─────────────────────────────────────────────────────────────────────────────

def _run_ocr(png_path: Path, drawing_ts: float,
             endpoint: str, api_key: str,
             notes_dir: Path) -> None:
    """
    Transcribe *png_path* and append the result to the daily notes file.
    The same timestamp used in the filename is prepended to the note so you
    can match every entry back to its source image.
    """
    from tuhi.win.ocr import transcribe

    try:
        text = transcribe(png_path, endpoint=endpoint, api_key=api_key)
    except Exception as exc:
        logger.warning(f'OCR failed for {png_path.name}: {exc}')
        return

    if not text:
        logger.info(f'OCR: no text detected in {png_path.name}')
        return

    notes_dir.mkdir(parents=True, exist_ok=True)

    dt = datetime.fromtimestamp(drawing_ts, tz=timezone.utc)
    date_str = dt.strftime('%Y-%m-%d')
    time_str = dt.strftime('%H:%M:%S')
    stem = _timestamp_stem(drawing_ts)           # same stem as the image file
    notes_file = notes_dir / f'notes-{date_str}.md'

    with open(notes_file, 'a', encoding='utf-8') as fh:
        # Timestamp header links back to the source image by filename
        fh.write(f'## {time_str}  <!-- {stem}.png -->\n\n{text}\n\n---\n\n')

    logger.info(f'OCR: appended to {notes_file.name}')


# ─────────────────────────────────────────────────────────────────────────────
# One sync cycle
# ─────────────────────────────────────────────────────────────────────────────

def run_sync_cycle(cfg: userconfig.UserConfig, tuhi_cfg: TuhiConfig,
                   orientation: str) -> int:
    """
    Connect, download all pending drawings, #export and OCR them.
    Returns the number of drawings processed (0 on failure or nothing new).
    """
    address = cfg.device_address
    print(f'Running sync cycle for device: {address or "(not set)"}')
    if not address:
        logger.error('No device_address configured in tuhi.yaml — skipping cycle')
        return 0

    if address not in tuhi_cfg.devices:
        logger.error(
            f'Device {address} is not registered. '
            f'Run: python tuhi-win.py pair {address}'
        )
        return 0

    device_name = tuhi_cfg.devices[address].get('Name', address)

    # ── connect ───────────────────────────────────────────────────────────────
    ble = _connect_with_retry(address, device_name)
    if ble is None:
        return 0   # warning already logged inside _connect_with_retry

    # ── download drawings ─────────────────────────────────────────────────────
    drawings_received: list = []
    try:
        wacom = make_device(ble, tuhi_cfg.devices[address])
        wacom.on_drawing = drawings_received.append
        wacom.on_battery = lambda pct, chg: logger.info(
            f'Battery: {pct}% ({"charging" if chg else "discharging"})'
        )
        wacom.retrieve_data()
    except Exception as exc:
        logger.warning(f'Sync error during data retrieval: {exc}')
    finally:
        try:
            ble.disconnect()
        except Exception:
            pass

    if not drawings_received:
        logger.info('No new drawings on device.')
        return 0

    logger.info(f'{len(drawings_received)} drawing(s) downloaded.')

    # ── resolve output directories ────────────────────────────────────────────
    default_dir = Path(tuhi_cfg.log_dir) / _addr_to_dir(address) / 'drawings'
    drawings_dir: Path = cfg.drawings_dir or default_dir
    notes_dir: Path = cfg.notes_dir or drawings_dir

    # # ── resolve OCR settings ──────────────────────────────────────────────────
    # azure_endpoint = cfg.azure_endpoint or os.environ.get('AZURE_VISION_ENDPOINT')
    # azure_key      = cfg.azure_key      or os.environ.get('AZURE_VISION_KEY')
    # ocr_enabled    = bool(azure_endpoint and azure_key)

    # ── export + OCR each drawing ─────────────────────────────────────────────
    for drawing in drawings_received:
        tuhi_cfg.store_drawing(address, drawing)

        try:
            png_path = _export_drawing(
                drawing, drawings_dir, orientation,
                save_json=cfg.save_json,
                needs_png=False, #true
            ) 
        except Exception as exc:
            logger.warning(f'Export failed for drawing {drawing.timestamp}: {exc}')
            continue

        # if ocr_enabled and png_path:
        #     _run_ocr(
        #         png_path, drawing.timestamp,
        #         endpoint=azure_endpoint,
        #         api_key=azure_key,
        #         notes_dir=notes_dir,
        #     )

    return len(drawings_received)


# ─────────────────────────────────────────────────────────────────────────────
# Main loop
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description='Tuhi continuous sync daemon — polls the Wacom folio, '
                    'exports drawings and transcribes handwriting via AI OCR.',
    )
    parser.add_argument(
        '--config', metavar='FILE',
        help='Path to tuhi.yaml (default: auto-detect next to this script)',
    )
    parser.add_argument(
        '--interval', type=float, default=0.2, metavar='MINUTES',
        help='Polling interval in minutes (default: 0.2)',
    )
    parser.add_argument(
        '--once', action='store_true',
        help='Run a single sync cycle then exit (useful for Task Scheduler)',
    )
    parser.add_argument(
        '--orientation',
        choices=['landscape', 'portrait', 'reverse-landscape', 'reverse-portrait'],
        default='portrait',
    )
    parser.add_argument(
        '-v', '--verbose', action='store_true',
        help='Enable DEBUG logging',
    )
    parser.add_argument(
        '--log-file', metavar='FILE',
        help='Append log output to this file instead of (or in addition to) stderr',
    )
    args = parser.parse_args()

    # ── logging setup ─────────────────────────────────────────────────────────
    root_logger = logging.getLogger()

    if args.verbose:
        root_logger.setLevel(logging.DEBUG)
        console_h = logging.StreamHandler(sys.stdout)
        console_h.setLevel(logging.DEBUG)
        console_h.setFormatter(logging.Formatter(fmt=LOG_FORMAT, datefmt=LOG_DATEFMT))
        root_logger.addHandler(console_h)

    if args.log_file:
        fh = logging.FileHandler(args.log_file, encoding='utf-8')
        fh.setFormatter(logging.Formatter(fmt=LOG_FORMAT, datefmt=LOG_DATEFMT))
        root_logger.addHandler(fh)
        # In daemon mode (no console) make the file handler the only sink
        if args.log_file and not args.verbose:
            root_logger.setLevel(logging.INFO)

    # ── load config ───────────────────────────────────────────────────────────
    cfg = userconfig.load(Path(args.config) if args.config else None)
    tuhi_cfg = TuhiConfig()

    interval_secs = args.interval * 60

    if args.once:
        logger.info('Running single sync cycle...')
        run_sync_cycle(cfg, tuhi_cfg, args.orientation)
        return

    # ── daemon loop ───────────────────────────────────────────────────────────
    logger.info(
        f'Daemon started — polling every {args.interval:.1f} min, '
        f'device: {cfg.device_address or "(not set)"}'
    )

    for iteration in range(1, MAX_ITERATIONS + 1):
        cycle_start = time.monotonic()
        logger.debug(f'--- Cycle {iteration} ---')

        run_sync_cycle(cfg, tuhi_cfg, args.orientation)

        if iteration >= MAX_ITERATIONS:
            logger.info(f'Reached {MAX_ITERATIONS} iterations — exiting.')
            break

        # sleep for the remainder of the interval
        elapsed = time.monotonic() - cycle_start
        sleep_secs = max(0.0, interval_secs - elapsed)
        logger.debug(f'Sleeping {sleep_secs:.1f}s until next cycle...')
        try:
            time.sleep(sleep_secs)
        except KeyboardInterrupt:
            logger.info('Interrupted — stopping daemon.')
            break


if __name__ == '__main__':
    main()
