#!/usr/bin/env python3
#
# tuhi-win.py — Windows-native CLI for Tuhi (Wacom SmartPad sync tool)
#
# Usage:
#   python tuhi-win.py scan
#   python tuhi-win.py pair   <address>
#   python tuhi-win.py sync   <address> [--peek]
#   python tuhi-win.py watch  <address>
#   python tuhi-win.py list   [address]
#   python tuhi-win.py export <file.json> [--format svg|png] [--output out.svg]
#                             [--orientation landscape|portrait|...]
#
# Requirements (all install with pip, no compiler needed):
#   pip install bleak svgwrite pycairo
#

import argparse
import json
import logging
import sys, os
import threading
import uuid as _uuid_mod
from pathlib import Path

# Ensure the tuhi package is importable when running from the repo root.
sys.path.insert(0, str(Path(__file__).parent))

import time as _time

from tuhi.win.ble import WinBleDevice, scan_for_devices
from tuhi.win.config import TuhiConfig, _addr_to_dir
from tuhi.win.export import JsonSvg, JsonPng
from tuhi.win.wacom import WacomRegisterWin, make_device
from tuhi.win import userconfig

logging.basicConfig(
    format='%(asctime)s %(levelname)-8s %(name)s: %(message)s',
    datefmt='%H:%M:%S',
    level=logging.WARNING,
)
logger = logging.getLogger('tuhi-win')


# ─── Helpers ───────────────────────────────────────────────────────────────────

def _export_drawing(drawing, output_dir: Path, orientation: str = 'portrait',
                    ocr_endpoint: str = None, ocr_api_key: str = None,
                    notes_dir: Path = None, save_json: bool = False):
    """Save a Drawing object to SVG (and optionally JSON) in *output_dir*."""
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = str(drawing.timestamp)

    json_data = json.loads(drawing.to_json())

    if save_json:
        json_path = output_dir / f'{stem}.json'
        with open(json_path, 'w') as fh:
            fh.write(drawing.to_json())

    svg_path = output_dir / f'{stem}.svg'
    JsonSvg(json_data, orientation, str(svg_path))

    print(f'  Saved {svg_path}')

    if ocr_endpoint:
        png_path = output_dir / f'{stem}.png'
        JsonPng(json_data, orientation, str(png_path))
        _transcribe_drawing(
            png_path, drawing,
            notes_dir=notes_dir or output_dir,
            endpoint=ocr_endpoint,
            api_key=ocr_api_key,
        )


def _transcribe_drawing(png_path: Path, drawing, notes_dir: Path,
                        endpoint: str, api_key: str):
    """Run OCR on *png_path* and append transcribed text to today's notes file."""
    notes_dir.mkdir(parents=True, exist_ok=True)
    try:
        from tuhi.win.ocr import transcribe
        text = transcribe(png_path, endpoint=endpoint, api_key=api_key)
    except Exception as exc:
        print(f'  [OCR] Error: {exc}')
        return

    if not text:
        print('  [OCR] No text detected')
        return

    ts_str = _time.strftime('%H:%M:%S', _time.gmtime(drawing.timestamp))
    date_str = _time.strftime('%Y-%m-%d', _time.gmtime(drawing.timestamp))
    notes_file = notes_dir / f'notes-{date_str}.md'

    with open(notes_file, 'a', encoding='utf-8') as fh:
        fh.write(f'## {ts_str}\n\n{text}\n\n---\n\n')

    print(f'  [OCR] Appended to {notes_file.name}')


def _connect(address: str, timeout: float = 15.0) -> WinBleDevice:
    config = TuhiConfig()
    if address not in config.devices:
        sys.exit(
            f'Device {address} is not registered.  Run: python tuhi-win.py pair {address}'
        )
    name = config.devices[address].get('Name', address)
    ble = WinBleDevice(address, name)
    print(f'Connecting to {address}...', end=' ', flush=True)
    try:
        ble.connect(timeout=timeout)
    except Exception as exc:
        print('FAILED')
        sys.exit(f'Could not connect: {exc}')
    print('OK')
    return ble


# ─── Command: scan ─────────────────────────────────────────────────────────────

def cmd_scan(args):
    """Discover nearby Wacom BLE devices."""
    secs = args.timeout
    print(f'Scanning for Wacom devices ({secs}s)...')
    found = scan_for_devices(timeout=secs)
    if not found:
        print('No Wacom devices found.')
        return

    config = TuhiConfig()
    print(f'\nFound {len(found)} device(s):\n')
    for device, adv in found:
        registered = ' [registered]' if device.address in config.devices else ''
        name = device.name or '(unknown)'
        rssi = adv.rssi if hasattr(adv, 'rssi') else '?'
        print(f'  {device.address}   {name:<30} RSSI {rssi}{registered}')
    print()


# ─── Command: pair ─────────────────────────────────────────────────────────────

def cmd_pair(args):
    """Register (pair) a Wacom device for the first time."""
    address = args.address.upper()
    config = TuhiConfig()

    if address in config.devices:
        print(f'Device {address} is already registered.')
        if not args.force:
            print('Use --force to re-register.')
            return

    print(f'Connecting to {address} for registration...')
    ble = WinBleDevice(address, address)
    try:
        ble.connect()
    except Exception as exc:
        sys.exit(f'Connection failed: {exc}')

    new_uuid = _uuid_mod.uuid4().hex[:12]
    helper = WacomRegisterWin(ble)

    print('\n>>> Press the button on the device now <<<\n')
    print('(Waiting up to 30 seconds for button press...)')
    try:
        protocol_version = helper.register_device(new_uuid)
    except Exception as exc:
        ble.disconnect()
        sys.exit(f'Registration failed: {exc}')

    config.new_device(address, new_uuid, protocol_version)

    print(f'\nDevice registered!')
    print(f'  Address:  {address}')
    print(f'  UUID:     {new_uuid}')
    print(f'  Protocol: {protocol_version.name}')

    # Finish registration (sends time, reads firmware info, etc.)
    print('\nFinalising registration...')
    try:
        wacom = make_device(ble, config.devices[address])
        wacom.register_device_finish()
    except Exception as exc:
        logger.warning(f'register_device_finish raised {exc} — device may still work')

    ble.disconnect()
    print('Done.  You can now run:  python tuhi-win.py sync', address)


# ─── Command: sync ─────────────────────────────────────────────────────────────

def cmd_sync(args):
    """Download all pending drawings from a registered device."""
    cfg = args.user_config
    address = ((args.address or '').upper()) or cfg.device_address
    if not address:
        sys.exit(
            'No device address — provide it as an argument or set '
            'device_address in tuhi.yaml'
        )
    ble = _connect(address)
    config = TuhiConfig()

    output_dir = (
        Path(args.output) if args.output
        else cfg.drawings_dir
        or Path(config.log_dir) / _addr_to_dir(address) / 'drawings'
    )
    notes_dir = cfg.notes_dir or output_dir
    ocr_endpoint = cfg.azure_endpoint or os.environ.get('AZURE_VISION_ENDPOINT')
    ocr_api_key  = cfg.azure_key      or os.environ.get('AZURE_VISION_KEY')

    drawings_received = []

    wacom = make_device(ble, config.devices[address])
    wacom.on_drawing = lambda d: drawings_received.append(d)
    wacom.on_battery = lambda pct, chg: print(
        f'  Battery: {pct}% ({"charging" if chg else "discharging"})'
    )

    print('Syncing...')
    try:
        wacom.retrieve_data()
    except Exception as exc:
        logger.error(f'Sync failed: {exc}')
    finally:
        ble.disconnect()

    if not drawings_received:
        print('No new drawings on device.')
        return

    print(f'\n{len(drawings_received)} drawing(s) downloaded:')
    for drawing in drawings_received:
        config.store_drawing(address, drawing)
        _export_drawing(
            drawing, output_dir,
            orientation=args.orientation,
            ocr_endpoint=ocr_endpoint,
            ocr_api_key=ocr_api_key,
            notes_dir=notes_dir,
            save_json=args.save_json or cfg.save_json,
        )

    print(f'\nFiles saved to: {output_dir}')
    if notes_dir != output_dir:
        print(f'Notes saved to: {notes_dir}')


# ─── Command: watch ────────────────────────────────────────────────────────────

def cmd_watch(args):
    """
    Stay connected to the device and automatically sync whenever a new
    drawing session ends (triggered by the SysEvent notification on
    Slate/IntuosPro devices, or polled every --interval seconds on Spark).
    """
    cfg = args.user_config
    address = ((args.address or '').upper()) or cfg.device_address
    if not address:
        sys.exit(
            'No device address — provide it as an argument or set '
            'device_address in tuhi.yaml'
        )
    ble = _connect(address)
    config = TuhiConfig()
    output_dir = (
        Path(args.output) if args.output
        else cfg.drawings_dir
        or Path(config.log_dir) / _addr_to_dir(address) / 'drawings'
    )
    notes_dir = cfg.notes_dir or output_dir
    ocr_endpoint = cfg.azure_endpoint or os.environ.get('AZURE_VISION_ENDPOINT')
    ocr_api_key  = cfg.azure_key      or os.environ.get('AZURE_VISION_KEY')

    wacom = make_device(ble, config.devices[address])
    wacom.on_battery = lambda pct, chg: print(
        f'  Battery: {pct}% ({"charging" if chg else "discharging"})'
    )

    sync_event = threading.Event()

    def _on_new_drawing(drawing):
        config.store_drawing(address, drawing)
        _export_drawing(
            drawing, output_dir,
            ocr_endpoint=ocr_endpoint,
            ocr_api_key=ocr_api_key,
            notes_dir=notes_dir,
            save_json=args.save_json or cfg.save_json,
        )

    def _on_sysevent():
        logger.debug('SysEvent received — scheduling sync')
        sync_event.set()

    wacom.on_drawing = _on_new_drawing
    ble.on_sysevent = _on_sysevent

    print(f'Watching {address} — press Ctrl+C to stop\n')
    interval = args.interval

    try:
        # Initial sync on connect
        print('Initial sync...')
        try:
            wacom.retrieve_data()
        except Exception as exc:
            logger.warning(f'Initial sync error: {exc}')

        print(f'Waiting for drawings... (polling every {interval}s)')
        while True:
            triggered = sync_event.wait(timeout=interval)
            sync_event.clear()
            if triggered:
                print('\nNew drawing session detected — syncing...')
            else:
                logger.debug('Polling...')
            try:
                wacom.retrieve_data()
            except Exception as exc:
                logger.warning(f'Sync error: {exc}')

    except KeyboardInterrupt:
        print('\nStopping...')
    finally:
        ble.disconnect()


# ─── Command: list ─────────────────────────────────────────────────────────────

def cmd_list(args):
    """List drawings stored on disk."""
    config = TuhiConfig()
    addresses = (
        [args.address.upper()]
        if args.address
        else list(config.devices.keys())
    )

    if not addresses:
        print('No registered devices.')
        return

    for address in addresses:
        drawings = config.load_drawings(address)
        name = config.devices.get(address, {}).get('Name', address)
        print(f'\n{address}  ({name})')
        if not drawings:
            print('  (no drawings stored)')
            continue
        for d in sorted(drawings, key=lambda x: x.timestamp if x else 0):
            if d is None:
                continue
            ts = _time.strftime('%Y-%m-%d %H:%M:%S', _time.gmtime(d.timestamp))
            print(f'  [{ts}]  {len(d.strokes)} strokes   {d.timestamp}.json')


# ─── Command: export ───────────────────────────────────────────────────────────

def cmd_export(args):
    """Convert a saved JSON drawing file to SVG or PNG."""
    input_path = Path(args.filename)
    if not input_path.exists():
        sys.exit(f'File not found: {input_path}')

    fmt = args.format.lower()
    if args.output:
        output_path = args.output
    else:
        output_path = str(input_path.with_suffix(f'.{fmt}'))

    with open(input_path) as fh:
        json_data = json.load(fh)

    if fmt == 'svg':
        JsonSvg(json_data, args.orientation, output_path)
    elif fmt == 'png':
        JsonPng(json_data, args.orientation, output_path)
    else:
        sys.exit(f'Unknown format: {fmt}')

    print(f'Exported to: {output_path}')


# ─── Command: credentials ──────────────────────────────────────────────────────

_CREDENTIAL_TARGET = userconfig._CREDENTIAL_TARGET


def cmd_credentials(args):
    """Manage Azure Vision credentials in Windows Credential Manager."""
    try:
        import keyring
    except ImportError:
        sys.exit('keyring is not installed. Run: pip install keyring')

    action = args.cred_action

    if action == 'set':
        import getpass
        endpoint = input('Azure Vision endpoint URL: ').strip()
        if not endpoint:
            sys.exit('Endpoint cannot be empty.')
        key = getpass.getpass('Azure Vision key: ').strip()
        if not key:
            sys.exit('Key cannot be empty.')
        keyring.set_password(_CREDENTIAL_TARGET, endpoint, key)
        print(f'Credentials stored in Windows Credential Manager under "{_CREDENTIAL_TARGET}".')

    elif action == 'show':
        cred = keyring.get_credential(_CREDENTIAL_TARGET, None)
        if cred:
            masked = cred.password[:4] + '****' if len(cred.password) > 4 else '****'
            print(f'Endpoint : {cred.username}')
            print(f'Key      : {masked}')
        else:
            print(f'No credentials found under "{_CREDENTIAL_TARGET}".')

    elif action == 'delete':
        cred = keyring.get_credential(_CREDENTIAL_TARGET, None)
        if cred:
            keyring.delete_password(_CREDENTIAL_TARGET, cred.username)
            print('Credentials deleted from Windows Credential Manager.')
        else:
            print(f'No credentials found under "{_CREDENTIAL_TARGET}".')


# ─── Argument parser ───────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='Tuhi Windows CLI — sync Wacom SmartPad drawings over BLE',
    )
    parser.add_argument(
        '--config',
        metavar='FILE',
        help='Path to tuhi.yaml config file '
             '(default: tuhi.yaml next to this script)',
    )
    parser.add_argument(
        '--config-dir',
        metavar='PATH',
        help='Override the default config/data directory',
    )
    parser.add_argument(
        '-v', '--verbose',
        action='store_true',
        help='Enable verbose (DEBUG) logging',
    )

    sub = parser.add_subparsers(dest='command', required=True)

    # scan
    p_scan = sub.add_parser('scan', help='Discover nearby Wacom BLE devices')
    p_scan.add_argument(
        '--timeout', type=float, default=10.0,
        metavar='SECONDS', help='Scan duration (default: 10)',
    )

    # pair
    p_pair = sub.add_parser('pair', help='Register a device for the first time')
    p_pair.add_argument('address', help='Bluetooth address (e.g. AA:BB:CC:DD:EE:FF)')
    p_pair.add_argument('--force', action='store_true',
                        help='Re-register even if already paired')

    # sync
    p_sync = sub.add_parser('sync', help='Download drawings from a device')
    p_sync.add_argument(
        'address', nargs='?', default=None,
        help='Bluetooth address (default: device_address from tuhi.yaml)',
    )
    p_sync.add_argument(
        '--peek', action='store_true',
        help='Download but do not delete drawings from the device',
    )
    p_sync.add_argument(
        '--output', metavar='DIR',
        help='Directory for saved drawings (default: <config-dir>/<address>/drawings)',
    )
    p_sync.add_argument(
        '--orientation',
        choices=['landscape', 'portrait', 'reverse-landscape', 'reverse-portrait'],
        default='portrait',
        help='Drawing orientation for SVG/PNG export (default: portrait)',
    )
    p_sync.add_argument(
        '--save-json',
        action='store_true',
        default=False,
        help='Also save raw drawing data as a .json file (default: off)',
    )

    # watch
    p_watch = sub.add_parser(
        'watch',
        help='Stay connected and sync automatically when new drawings arrive',
    )
    p_watch.add_argument(
        'address', nargs='?', default=None,
        help='Bluetooth address (default: device_address from tuhi.yaml)',
    )
    p_watch.add_argument(
        '--interval', type=float, default=60.0, metavar='SECONDS',
        help='Poll interval in seconds (default: 60); also triggers on SysEvent',
    )
    p_watch.add_argument(
        '--output', metavar='DIR',
        help='Directory for saved drawings',
    )
    p_watch.add_argument(
        '--save-json',
        action='store_true',
        default=False,
        help='Also save raw drawing data as a .json file (default: off)',
    )

    # list
    p_list = sub.add_parser('list', help='List stored drawings')
    p_list.add_argument(
        'address', nargs='?', default=None,
        help='Filter to a specific device (optional)',
    )

    # export
    p_export = sub.add_parser('export', help='Convert a JSON drawing file to SVG or PNG')
    p_export.add_argument('filename', help='Path to .json drawing file')
    p_export.add_argument(
        '--format', choices=['svg', 'png'], default='svg',
        help='Output format (default: svg)',
    )
    p_export.add_argument(
        '--output', metavar='FILE',
        help='Output file path (default: same name as input with new extension)',
    )
    p_export.add_argument(
        '--orientation',
        choices=['landscape', 'portrait', 'reverse-landscape', 'reverse-portrait'],
        default='portrait',
    )

    # credentials
    p_cred = sub.add_parser(
        'credentials',
        help='Manage Azure Vision credentials in Windows Credential Manager',
    )
    p_cred.add_argument(
        'cred_action',
        choices=['set', 'show', 'delete'],
        help='set: store credentials  |  show: display stored credentials  |  delete: remove credentials',
    )

    return parser


# ─── Entry point ───────────────────────────────────────────────────────────────

COMMANDS = {
    'scan':        cmd_scan,
    'pair':        cmd_pair,
    'sync':        cmd_sync,
    'watch':       cmd_watch,
    'list':        cmd_list,
    'export':      cmd_export,
    'credentials': cmd_credentials,
}


def main():
    parser = build_parser()
    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    if args.config_dir:
        TuhiConfig.set_base_path(args.config_dir)

    args.user_config = userconfig.load(
        Path(args.config) if args.config else None
    )

    COMMANDS[args.command](args)


if __name__ == '__main__':
    main()
