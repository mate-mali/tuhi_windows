#!/usr/bin/env python3
#
# Windows BLE transport layer using bleak.
# Replaces tuhi/ble.py (BlueZ) with WinRT-based BLE via the bleak library.
#
# The asyncio event loop runs in a background daemon thread.
# All BLE operations are dispatched to that loop; the public API is
# fully synchronous so the existing protocol layer needs no changes.
#

import asyncio
import logging
import threading
import time

from bleak import BleakClient, BleakScanner
from bleak.exc import BleakError

from tuhi.protocol import NordicData, UnexpectedDataError

logger = logging.getLogger('tuhi.win.ble')

# ─── GATT UUIDs ────────────────────────────────────────────────────────────────
NORDIC_UART_SERVICE_UUID           = '6e400001-b5a3-f393-e0a9-e50e24dcca9e'
NORDIC_UART_CHRC_TX_UUID           = '6e400002-b5a3-f393-e0a9-e50e24dcca9e'
NORDIC_UART_CHRC_RX_UUID           = '6e400003-b5a3-f393-e0a9-e50e24dcca9e'
WACOM_OFFLINE_SERVICE_UUID         = 'ffee0001-bbaa-9988-7766-554433221100'
WACOM_OFFLINE_CHRC_PEN_DATA_UUID   = 'ffee0003-bbaa-9988-7766-554433221100'
SYSEVENT_NOTIFICATION_SERVICE_UUID = '3a340720-c572-11e5-86c5-0002a5d5c51b'
SYSEVENT_NOTIFICATION_CHRC_UUID    = '3a340721-c572-11e5-86c5-0002a5d5c51b'

# Wacom manufacturer IDs used to identify devices during scanning
WACOM_COMPANY_IDS = {0x4755, 0x4157, 0x424d}


# ─── Scanning ──────────────────────────────────────────────────────────────────

async def _async_scan(timeout: float) -> list:
    """Return a list of (BLEDevice, AdvertisementData) for Wacom devices."""
    results = []

    def _detection_cb(device, adv):
        uuids = [u.lower() for u in adv.service_uuids]
        mfr_ids = set(adv.manufacturer_data.keys())
        if (NORDIC_UART_SERVICE_UUID in uuids or
                bool(mfr_ids & WACOM_COMPANY_IDS)):
            results.append((device, adv))

    scanner = BleakScanner(detection_callback=_detection_cb)
    await scanner.start()
    await asyncio.sleep(timeout)
    await scanner.stop()
    return results


def scan_for_devices(timeout: float = 10.0) -> list:
    """Synchronous scan. Returns list of (BLEDevice, AdvertisementData)."""
    return asyncio.run(_async_scan(timeout))


# ─── Device abstraction ────────────────────────────────────────────────────────

class WinBleDevice:
    """
    Wraps a bleak BleakClient and exposes a *synchronous* interface
    compatible with the Wacom protocol layer.

    The asyncio event loop runs in a dedicated daemon thread so that the
    synchronous protocol callbacks can block without stalling the loop.
    """

    def __init__(self, address: str, name: str):
        self.address = address
        self.name = name

        # Asyncio loop running in background thread
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever,
            name=f'ble-loop-{address}',
            daemon=True,
        )
        self._thread.start()

        self._client: BleakClient = None
        self.has_sysevent: bool = False

        # Nordic UART RX accumulator — mirrors WacomProtocolLowLevelComm
        self._nordic_answer: list = []
        self._nordic_event = threading.Semaphore(value=0)

        # Offline pen data buffer — drained by wait_for_end_read()
        self.pen_data_buffer: list = []
        self._last_pen_data_time: float = time.time() - 5

        # Optional callback invoked on SYSEVENT (used by watch mode)
        self.on_sysevent = None   # callable()

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------

    def connect(self, timeout: float = 15.0) -> None:
        """Connect and start all relevant GATT notifications."""
        future = asyncio.run_coroutine_threadsafe(
            self._async_connect(), self._loop
        )
        try:
            future.result(timeout=timeout)
        except Exception:
            # Cancel the coroutine so it doesn't keep running in the
            # background and leave a half-open BLE connection.
            future.cancel()
            raise

    async def _async_connect(self) -> None:
        self._client = BleakClient(self.address)
        await self._client.connect()
        logger.info(f'Connected to {self.name} ({self.address})')

        # Determine device type before subscribing
        char_uuids = {
            c.uuid.lower()
            for s in self._client.services
            for c in s.characteristics
        }
        self.has_sysevent = SYSEVENT_NOTIFICATION_CHRC_UUID in char_uuids

        # Nordic UART RX — always present
        await self._client.start_notify(
            NORDIC_UART_CHRC_RX_UUID, self._on_nordic_rx
        )

        # Offline pen data — present but only fires when in paper mode
        if WACOM_OFFLINE_CHRC_PEN_DATA_UUID in char_uuids:
            await self._client.start_notify(
                WACOM_OFFLINE_CHRC_PEN_DATA_UUID, self._on_pen_data
            )

        # SysEvent — Slate and IntuosPro only
        if self.has_sysevent:
            await self._client.start_notify(
                SYSEVENT_NOTIFICATION_CHRC_UUID, self._on_sysevent
            )

    def disconnect(self) -> None:
        if self._client is None:
            return
        future = asyncio.run_coroutine_threadsafe(
            self._client.disconnect(), self._loop
        )
        try:
            future.result(timeout=5)
        except Exception as exc:
            logger.warning(f'Error during disconnect: {exc}')
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)

    # ------------------------------------------------------------------
    # GATT notification callbacks (called in the event-loop thread)
    # ------------------------------------------------------------------

    def _on_nordic_rx(self, sender, data: bytearray) -> None:
        logger.debug(f'{self.address} RX <-- {list(data)}')
        self._nordic_answer += list(data)
        self._nordic_event.release()

    def _on_pen_data(self, sender, data: bytearray) -> None:
        logger.debug(f'{self.address} PEN <-- {list(data)}')
        self.pen_data_buffer.extend(list(data))
        self._last_pen_data_time = time.time()

    def _on_sysevent(self, sender, data: bytearray) -> None:
        logger.debug(f'{self.address} SYSEVENT <-- {list(data)}')
        if self.on_sysevent is not None:
            self.on_sysevent()

    # ------------------------------------------------------------------
    # Nordic UART TX write (synchronous)
    # ------------------------------------------------------------------

    def _write_nordic(self, data: list, write_timeout: float = 10.0) -> None:
        future = asyncio.run_coroutine_threadsafe(
            self._client.write_gatt_char(
                NORDIC_UART_CHRC_TX_UUID, bytes(data), response=True
            ),
            self._loop,
        )
        future.result(timeout=write_timeout)

    # ------------------------------------------------------------------
    # Message framing — matches WacomProtocolLowLevelComm.pop_next_message
    # ------------------------------------------------------------------

    def _pop_next_message(self) -> NordicData:
        answer = self._nordic_answer
        if len(answer) < 2:
            raise UnexpectedDataError(
                answer, 'Not enough bytes for message header'
            )
        length = answer[1]
        if length > len(answer) - 2:
            raise UnexpectedDataError(
                answer,
                f'Incomplete message: header says {length} bytes, '
                f'buffer has {len(answer) - 2}',
            )
        msg = NordicData(answer[: length + 2])
        self._nordic_answer = self._nordic_answer[length + 2:]
        return msg

    # ------------------------------------------------------------------
    # Protocol callback — drop-in for nordic_data_exchange in protocol.py
    # ------------------------------------------------------------------

    def nordic_data_exchange(
        self,
        request,
        requires_reply: bool = False,
        userdata=None,
        timeout=None,
    ):
        """
        Synchronous send/receive callback consumed by tuhi.protocol.Protocol.

        Matches the signature expected by Msg.execute() in protocol.py.
        """
        if request is not None:
            data = [request.opcode, len(request), *request]
            logger.debug(f'{self.address} TX --> {data}')
            self._write_nordic(data)

        if requires_reply:
            wait = timeout if timeout is not None else 5
            if not self._nordic_event.acquire(timeout=wait):
                return None
            return self._pop_next_message()

        return None
