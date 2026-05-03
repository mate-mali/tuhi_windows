#!/usr/bin/env python3
#
# Windows Wacom protocol layer — no GObject, no BlueZ.
# Mirrors the class hierarchy of tuhi/wacom.py but uses WinBleDevice
# as transport and plain Python callbacks instead of GObject signals.
#

import binascii
import logging
import time
import uuid as _uuid_mod

import tuhi.protocol
from tuhi.protocol import (
    Interactions,
    Mode,
    ProtocolVersion,
    StrokeFile,
    AuthorizationError,
    DeviceError,
    MissingReplyError,
    UnexpectedDataError,
)
from tuhi.win.drawing import Drawing

logger = logging.getLogger('tuhi.win.wacom')


# ─── Protocol map ──────────────────────────────────────────────────────────────

# Populated at the bottom of this file after all classes are defined.
PROTOCOL_MAP: dict = {}


# ─── Base class ────────────────────────────────────────────────────────────────

class WacomWinBase:
    """
    Protocol operations shared across all device families.
    Do not instantiate directly — use the subclass for your device type or
    :func:`make_device`.

    Parameters
    ----------
    ble_device:
        A connected :class:`~tuhi.win.ble.WinBleDevice`.
    uuid_str:
        The 12-character hex UUID assigned to (or retrieved for) this device.
    protocol_version:
        The :class:`~tuhi.protocol.ProtocolVersion` to use.
    """

    protocol = ProtocolVersion.ANY

    # Physical dimensions — overridden in subclasses
    width = 0
    height = 0
    point_size = 10
    pressure = 1023

    def __init__(self, ble_device, uuid_str: str,
                 protocol_version: ProtocolVersion = ProtocolVersion.ANY):
        self.ble = ble_device
        self._uuid = uuid_str
        self._timestamp = 0
        self.p = tuhi.protocol.Protocol(
            protocol_version, ble_device.nordic_data_exchange
        )

        # Plain callbacks — set these before calling retrieve_data / register.
        # on_drawing(drawing)  called once per downloaded drawing
        # on_battery(percent: int, is_charging: bool)
        self.on_drawing = None
        self.on_battery = None

    # ------------------------------------------------------------------
    # Elementary protocol commands
    # ------------------------------------------------------------------

    def check_connection(self) -> None:
        self.p.execute(Interactions.CONNECT, self._uuid)

    def e3_command(self) -> None:
        self.p.execute(Interactions.UNKNOWN_E3)

    def set_time(self) -> None:
        self.p.execute(Interactions.SET_TIME, time.time())

    def read_time(self) -> None:
        ts = self.p.execute(Interactions.GET_TIME).timestamp
        t = time.gmtime(ts)
        logger.debug(f'Device time: UTC {time.strftime("%Y-%m-%d %H:%M:%S", t)}')
        delta = time.mktime(time.gmtime()) - time.mktime(t)
        if abs(delta) > 300:
            logger.warning('Device clock is off by more than 5 minutes')

    def get_battery_info(self) -> tuple:
        msg = self.p.execute(Interactions.GET_BATTERY)
        pct = msg.battery_percent
        chg = msg.battery_is_charging
        status = 'charging' if chg else 'discharging'
        logger.info(f'Battery: {pct}% ({status})')
        if self.on_battery:
            self.on_battery(pct, chg)
        return pct, chg

    def get_firmware_version(self) -> str:
        fw = self.p.execute(Interactions.GET_FIRMWARE).firmware
        logger.info(f'Firmware: {fw}')
        return fw

    def get_name(self) -> str:
        name = self.p.execute(Interactions.GET_NAME).name
        logger.info(f'Device name: {name}')
        return name

    def update_dimensions(self) -> tuple:
        w = self.p.execute(Interactions.GET_WIDTH).width
        h = self.p.execute(Interactions.GET_HEIGHT).height
        ps = self.p.execute(Interactions.GET_POINT_SIZE).point_size
        self.point_size = ps
        self.width = w * ps
        self.height = h * ps
        logger.info(f'Dimensions: {self.width}×{self.height} ({w}×{h} @ {ps} µm/point)')
        return w, h

    def select_transfer_gatt(self) -> None:
        self.p.execute(Interactions.SET_FILE_TRANSFER_REPORTING_TYPE)

    def set_paper_mode(self) -> None:
        self.p.execute(Interactions.SET_MODE, Mode.PAPER)

    def count_available_files(self) -> int:
        n = self.p.execute(Interactions.AVAILABLE_FILES_COUNT).count
        logger.debug(f'Files available on device: {n}')
        return n

    def get_stroke_data(self) -> tuple:
        msg = self.p.execute(Interactions.GET_STROKES)
        return msg.count, msg.timestamp

    def start_downloading_oldest_file(self) -> None:
        self.p.execute(Interactions.DOWNLOAD_OLDEST_FILE)

    def wait_for_end_read(self, timeout: float = 5) -> list:
        """Wait until the device signals end-of-file, then return pen data."""
        while True:
            try:
                msg = self.p.execute(Interactions.WAIT_FOR_END_READ)
                break
            except MissingReplyError as exc:
                if time.time() - self.ble._last_pen_data_time > timeout:
                    raise exc

        pen_data = self.ble.pen_data_buffer[:]
        self.ble.pen_data_buffer.clear()

        expected_crc = msg.crc
        actual_crc = binascii.crc32(bytes(pen_data))
        if expected_crc != actual_crc:
            raise UnexpectedDataError(
                pen_data,
                message=f'CRC mismatch: expected {expected_crc:#010x}, got {actual_crc:#010x}',
            )
        return pen_data

    def delete_oldest_file(self) -> None:
        self.p.execute(Interactions.DELETE_OLDEST_FILE)

    # ------------------------------------------------------------------
    # Drawing reconstruction
    # ------------------------------------------------------------------

    def parse_pen_data(self, data: list, timestamp: int) -> Drawing:
        f = StrokeFile(data)
        drawing = Drawing(self.ble.name, (self.width, self.height), timestamp)
        drawing.session_id = _uuid_mod.uuid4().hex[:12]
        ps = self.point_size

        def _normalize(p):
            return 0x10000 * p / self.pressure

        for s in f.strokes:
            stroke = drawing.new_stroke()
            for p in s.points:
                stroke.new_abs((p.x * ps, p.y * ps), _normalize(p.p))
            stroke.seal()
        drawing.seal()
        return drawing

    # ------------------------------------------------------------------
    # High-level offline data retrieval
    # ------------------------------------------------------------------

    def read_offline_data(self, peek: bool = False) -> bool:
        """
        Download and emit all pending drawings.

        Returns True if at least one drawing was found, False otherwise.
        """
        self.set_paper_mode()
        file_count = self.count_available_files()
        found_any = file_count > 0

        while file_count > 0:
            count, timestamp = self.get_stroke_data()
            ts_str = time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(timestamp))
            logger.info(f'Downloading {count} bytes drawn at {ts_str} UTC')
            self.start_downloading_oldest_file()
            pen_data = self.wait_for_end_read()
            drawing = self.parse_pen_data(pen_data, timestamp)
            if drawing and self.on_drawing:
                self.on_drawing(drawing)
            file_count -= 1
            if peek:
                logger.info('Peek mode — drawing not deleted from device')
                break
            self.delete_oldest_file()

        return found_any

    # ------------------------------------------------------------------
    # Registration finish — overridden in Slate/IntuosPro
    # ------------------------------------------------------------------

    def register_device_finish(self) -> None:
        self.p.execute(Interactions.REGISTER_COMPLETE)
        self.set_time()
        self.read_time()
        self.get_name()
        self.get_firmware_version()
        self.update_dimensions()

    # ------------------------------------------------------------------
    # Full sync — overridden in subclasses
    # ------------------------------------------------------------------

    def retrieve_data(self) -> None:
        """Connect, check battery, download all pending drawings."""
        try:
            self.check_connection()
            self.e3_command()
            self.set_time()
            self.get_battery_info()
            self.update_dimensions()
            if not self.read_offline_data():
                logger.info('No drawings available on device')
        except DeviceError as exc:
            if exc.errorcode == DeviceError.ErrorCode.INVALID_STATE:
                logger.warning(
                    'Device is in the wrong state — make sure the LED is blue '
                    'and press the button to switch it back to green'
                )
            else:
                raise


# ─── Device-family subclasses ──────────────────────────────────────────────────

class WacomWinSpark(WacomWinBase):
    """Wacom Spark family."""

    width = 21000
    height = 14800
    pressure = 1023
    point_size = 10
    protocol = ProtocolVersion.SPARK

    def __init__(self, ble_device, uuid_str: str,
                 protocol_version: ProtocolVersion = ProtocolVersion.SPARK):
        super().__init__(ble_device, uuid_str, protocol_version=protocol_version)


class WacomWinSlate(WacomWinSpark):
    """Wacom Slate family."""

    width = 21600
    height = 14800
    pressure = 2047
    point_size = 10
    protocol = ProtocolVersion.SLATE

    def __init__(self, ble_device, uuid_str: str,
                 protocol_version: ProtocolVersion = ProtocolVersion.SLATE):
        super().__init__(ble_device, uuid_str, protocol_version=protocol_version)

    def register_device_finish(self) -> None:
        self.set_time()
        self.read_time()
        self.select_transfer_gatt()
        self.get_name()
        self.update_dimensions()
        self.get_firmware_version()
        self.get_battery_info()

    def retrieve_data(self) -> None:
        try:
            self.check_connection()
            self.set_time()
            self.get_battery_info()
            self.update_dimensions()
            self.get_firmware_version()
            self.select_transfer_gatt()
            if not self.read_offline_data():
                logger.info('No drawings available on device')
        except DeviceError as exc:
            if exc.errorcode == DeviceError.ErrorCode.INVALID_STATE:
                logger.warning(
                    'Device is in the wrong state — make sure the LED is blue '
                    'and press the button to switch it back to green'
                )
            else:
                raise


class WacomWinIntuosPro(WacomWinSlate):
    """Wacom Intuos Pro family."""

    width = 44800
    height = 29600
    pressure = 8192
    point_size = 5
    protocol = ProtocolVersion.INTUOS_PRO

    def __init__(self, ble_device, uuid_str: str,
                 protocol_version: ProtocolVersion = ProtocolVersion.INTUOS_PRO):
        super().__init__(ble_device, uuid_str, protocol_version=protocol_version)


# ─── Protocol map ──────────────────────────────────────────────────────────────

PROTOCOL_MAP = {
    ProtocolVersion.SPARK: WacomWinSpark,
    ProtocolVersion.SLATE: WacomWinSlate,
    ProtocolVersion.INTUOS_PRO: WacomWinIntuosPro,
}


def make_device(ble_device, config_section) -> WacomWinBase:
    """
    Instantiate the correct protocol class for a registered device.

    Parameters
    ----------
    ble_device:
        Connected :class:`~tuhi.win.ble.WinBleDevice`.
    config_section:
        The configparser section proxy from :class:`~tuhi.win.config.TuhiConfig`
        ``devices[address]``.
    """
    device_uuid = config_section['UUID']
    try:
        protocol = ProtocolVersion.from_string(config_section['Protocol'])
    except (KeyError, ValueError):
        raise ValueError(
            f'Missing or invalid Protocol entry in config for {ble_device.address}'
        )

    if protocol not in PROTOCOL_MAP:
        raise NotImplementedError(f'Protocol {protocol.name!r} is not implemented')

    cls = PROTOCOL_MAP[protocol]
    return cls(ble_device, device_uuid, protocol_version=protocol)


# ─── Registration helper ───────────────────────────────────────────────────────

class WacomRegisterWin:
    """
    Handles first-time pairing of a device.

    Usage::

        helper = WacomRegisterWin(ble_device)
        print('Press the button on the device now...')
        protocol_version = helper.register_device(new_uuid)
        config.new_device(address, new_uuid, protocol_version)

        wacom = make_device(ble_device, config.devices[address])
        wacom.register_device_finish()
    """

    def __init__(self, ble_device):
        self.ble = ble_device

    def register_device(self, uuid_str: str) -> ProtocolVersion:
        """
        Perform the registration handshake.  The caller must print a prompt
        *before* calling this method — the device will wait for a button press.

        Returns the detected :class:`~tuhi.protocol.ProtocolVersion`.
        """
        if not self.ble.has_sysevent:
            # Spark device
            p = tuhi.protocol.Protocol(
                ProtocolVersion.SPARK, self.ble.nordic_data_exchange
            )
            try:
                p.execute(Interactions.CONNECT, uuid_str)
            except AuthorizationError:
                pass    # expected on Spark
            except DeviceError as exc:
                if exc.errorcode != DeviceError.ErrorCode.GENERAL_ERROR:
                    raise
            p.execute(Interactions.REGISTER_PRESS_BUTTON)
        else:
            # Slate / IntuosPro
            p = tuhi.protocol.Protocol(
                ProtocolVersion.SLATE, self.ble.nordic_data_exchange
            )
            p.execute(Interactions.REGISTER_PRESS_BUTTON, uuid_str)

        protocol_version = p.execute(
            Interactions.REGISTER_WAIT_FOR_BUTTON
        ).protocol_version

        if protocol_version == ProtocolVersion.ANY:
            raise RuntimeError(
                f'Device returned an unknown protocol version: {protocol_version!r}'
            )

        logger.info(f'Registration complete — protocol: {protocol_version.name}')
        return protocol_version
