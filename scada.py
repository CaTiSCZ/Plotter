# -*- coding: utf-8 -*-
"""multi_device_plotter.py – full-featured multi-device UDP client & visualiser
==============================================================================
Features:
  - Logging with timestamped pane
  - Enable/disable individual devices
  - Dynamic default IPs and ports based on first device entry
  - Automatic receiver address set from first device
  - Sample count input, Start/StopSampling and Trigger commands
  - Leader/follower selection (none = all followers)
  - Packet order checking per device
  - Display legend with device/channel colors
  - Clean Graf functionality
  - Save Data per device to CSV
  - Reset Counter command (code 10)
  - UDP I/O via selector-based asyncio loop (Windows compatible)
"""
from __future__ import annotations
import argparse
import json
import base64
import logging
import logger
import importlib
import math
import asyncio, struct, socket, sys, time, threading, csv, os, tempfile
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from collections import deque
from dataclasses import dataclass
from typing import Dict, Tuple, List, Callable
from datetime import datetime, timezone
from contextlib import ExitStack

import numpy as np
os.environ.setdefault('PYQTGRAPH_QT_LIB', 'PyQt5') # ensure PyQt5 is used for pyqtgraph in case of PyQt6 also being installed
import pyqtgraph as pg
import pyqtgraph.exporters
from PyQt5.QtWidgets import (
    QApplication, QWidget, QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QFormLayout,
    QPushButton, QLineEdit, QLabel, QSpinBox, QDoubleSpinBox, QCheckBox, QTextEdit,
    QPlainTextEdit, QSlider, QScrollArea, QRadioButton, QButtonGroup,
    QFileDialog, QMessageBox, QComboBox, QAbstractButton, QSizePolicy, QLayout
)
from PyQt5.QtCore import Qt, QTimer, pyqtSignal, QPoint, QObject, QBuffer, QIODevice
from PyQt5.QtGui import QFont, QTextDocument

# Shared FDDS protocol core (vendored copy of the firmware repo's utils/fdds).
# Single source of truth for packet/command enums, struct layouts and CRC so the
# protocol stays in sync with the firmware. Re-copy fdds/ from the FW repo when
# the wire protocol changes.
from fdds.protocol import (
    PACKET, CMD, STRUCT,
    SAVE_KEY, CALIBRATION_INFO_DATA_SIZE,
    SAMPLES_PER_PACKET as FDDS_SAMPLES_PER_PACKET,
    GATHERING_DEVICES as FDDS_GATHERING_DEVICES,
    ACQUISITION_CHANNELS as FDDS_ACQUISITION_CHANNELS,
    MAX_RECEIVERS as FDDS_MAX_RECEIVERS,
    RECEIVER_TYPE_DATA, RECEIVER_TYPE_LOG, RECEIVER_TYPE_DBG,
    DIGITAL_CHANNEL_FLAG_CURRENT, DIGITAL_CHANNEL_FLAG_LATCHED,
    UDP_CMD_PORT, UDP_DATA_PORT,
    WIDE_CH_POS, WIDE_CH_NEG, wide_record_bytes,
    ISOMON_INVALID_RESISTANCE_ZERO, ISOMON_INVALID_RESISTANCE_NAN,
    ISOMON_INVALID_RESISTANCE_RAW,
)
from fdds.crc import crc16_ccitt
from fdds import alg_config as fdds_alg_config
from remote_control import APIError, RemoteControlServer

APPLICATION_NAME = 'Eaton FDDS SCADA'
APPLICATION_VERSION = '1.16.7'
APPLICATION_TITLE = f"{APPLICATION_NAME} v{APPLICATION_VERSION}"

# Constants (protocol-level values sourced from the shared fdds core)
DEFAULT_CMD_PORT   = UDP_CMD_PORT
DEFAULT_DATA_PORT  = UDP_DATA_PORT
RECV_TIMEOUT_S     = 0.3
SAMPLES_PER_PACKET = FDDS_SAMPLES_PER_PACKET
PACKET_RATE_HZ     = 1000
SAMPLING_PERIOD    = 1/(SAMPLES_PER_PACKET*PACKET_RATE_HZ)
PACKET_PERIOD      = 1/(PACKET_RATE_HZ)
NS_PER_SAMPLE      = round(SAMPLING_PERIOD*1e9)  # per-sample PTP step in nanoseconds (5 us)
GATHERING_DEVICES  = FDDS_GATHERING_DEVICES   # CCU result packet: number of nodes the CCU gathers from
ACQUISITION_CHANNELS = FDDS_ACQUISITION_CHANNELS # CCU result packet: ADC channels per node
# Per-device sample-buffer length (max record length). Backed by preallocated numpy
# ring buffers (np.empty -> OS commits resident pages lazily), so a larger value
# only raises the worst-case footprint, not the steady-state RAM of short records.
# Overridable via default_settings.py.
BUFFER_LENGTH_S    = 30
BUFFER_SIZE        = int(BUFFER_LENGTH_S*SAMPLES_PER_PACKET*PACKET_RATE_HZ)
MAX_CAPTURE_PACKETS = BUFFER_SIZE // SAMPLES_PER_PACKET  # max pre+post packets that fit the sample buffer
# Plot re-sorting overlap. The per-sample time-index column is appended in packet
# ARRIVAL order, so UDP reordering leaves only LOCAL inversions near where packets
# joined. The buffer is append-only within a capture, so each frame we only re-check
# (and, if needed, re-sort) the newly arrived tail plus this much overlap before it,
# instead of argsort-ing the whole multi-million-sample buffer every frame. Must be
# >= the worst-case packet reordering distance; 100 ms (=100 packets) is generous.
PLOT_SORT_MARGIN_SAMPLES = max(SAMPLES_PER_PACKET, int(round(0.1 / SAMPLING_PERIOD)))
DEFAULT_AVG_LEN_MS = 1000 # could be overwritten by default_settings.py
# GUI refresh interval in ms: how often the plot, fault indicators and analog value
# labels are redrawn. 100 ms = 10 Hz. Overridable via default_settings.py.
GUI_REFRESH_INTERVAL_MS = 100
CCU_DEVICE_INDEX   = 0
# ISOMON: an additional device type. It sits directly below Node 4 with the next
# consecutive IP. SCADA registers itself as its data/log receiver during init, but the
# CCU is NOT registered on it and the CCU is not told about it (see _register_ccu).
ISOMON_DEVICE_INDEX = 5
# GUI row labels: index 0 = CCU, 1..4 = Node 1..4, 5 = ISOMON.
DEVICE_LABELS = ['CCU', 'Node 1', 'Node 2', 'Node 3', 'Node 4', 'ISOMON']
DEFAULT_SOCKET_BACKEND = 'auto'
DATA_SOCKET_RECV_TIMEOUT_S = 0.02
DATA_SOCKET_DRAIN_TIMEOUT_S = 0.3
# OS UDP receive buffer (SO_RCVBUF) for the data socket. The default Windows value
# (~64 KB, ~80 packets) overflows during the synchronous trigger flush burst
# (pretrigger+post packets x devices re-parsed in one go), dropping the odd packet
# on a single device. A large buffer absorbs the burst. Overridable via default_settings.py.
DATA_SOCKET_RCVBUF_BYTES = 16 * 1024 * 1024
PTP_TRIGGER_RING_PACKETS = 500  # default pre-trigger ring size; overridable via default_settings.py
# Extra post-trigger packets captured beyond the requested window. The capture is
# bounded by a packet COUNT, but UDP reordering (a pre-trigger packet arriving after
# the trigger), duplicates or bad-CRC packets each consume a capture slot without
# landing in the window, which would otherwise truncate the tail (last window packet
# never stored -> 199/200). This margin absorbs such strays; the plot/CSV trim back
# to exactly samples_awaited so the extra packets are harmless. Overridable via default_settings.py.
TRIGGER_CAPTURE_MARGIN_PACKETS = 16
ISOMON_ALG_SAMPLE_RATE_HZ = 200000.0
# isomon_stream.stream_enable bitmask (FW contract):
#   bit0 -> WIDE stream, bit1 -> ISO_RESULT stream.
ISOMON_STREAM_ENABLE_WIDE = 0x01
ISOMON_STREAM_ENABLE_ISO_RESULT = 0x02
# Firewall penetration mode for the stall diagnostic (overridable via default_settings.py):
#   'off'     - never attempt firewall penetration; treat the stall as genuine.
#   'on'      - send a silent ping through the data socket (default).
#   'verbose' - same, but the ping is not silent so it shows up in the device log.
FIREWALL_PENETRATION_MODES = ('off', 'on', 'verbose')
FIREWALL_PENETRATION = 'on'
# Device logs (PACKET_LOG) are delivered to SCADA's data socket, but the firmware sends
# them FROM the device's COMMAND port (cmd_upcb), not its data port. A stateful firewall
# keys the pinhole on both endpoints' ports, so the data stream's pinhole (data socket
# <-> device data port) does NOT cover logs (data socket <-> device command port). SCADA
# therefore keeps a separate pinhole open for logs by sending a ping out of the data
# socket to the device command port whenever a device has been silent (no data/log/ACK)
# for this long; the firewall closes an idle pinhole after ~this timeout and a log may
# not arrive that often. Gated by FIREWALL_PENETRATION ('off' disables it entirely;
# 'verbose' makes the ping non-silent so it shows up in the device log). Set at or
# slightly below the real firewall idle timeout. Overridable via default_settings.py.
FIREWALL_KEEPALIVE_TIMEOUT_S = 25

# Render plot curves with OpenGL (GPU). Off by default (CPU painter); can be much
# faster for very large traces but needs a working OpenGL driver. Overridable via
# default_settings.py (USE_OPENGL).
USE_OPENGL = False
REMOTE_CONTROL_ENABLED = False
REMOTE_CONTROL_ADDR_PORT = '127.0.0.1:8765'
REMOTE_CONTROL_TOKEN = ''

# Whether ISOMON is enabled in default settings. Used to decide if the
# ISOMON-specific resistance plot row should be shown.
ISOMON_ENABLED = False

# WIDE packet AGPIO bits display mask: which AGPIO bits to show in digital signals plot
# AGPIO has bits 0-4 (5 bits total), mask 0x1F shows all of them. Overridable via default_settings.py.
WIDE_AGPIO_DISPLAY_MASK = 0x1F  # bits 0-4: all AGPIO lines

# System startup control (command codes sourced from the shared fdds CMD enum)
CMD_GET_RECEIVERS         = int(CMD.GET_RECEIVERS)
CMD_GET_ACQUISITION_STATE = int(CMD.GET_ACQUISITION_STATE)
CMD_GET_SYSTEM_STATE      = int(CMD.GET_SYSTEM_STATE)
CMD_STARTUP_CONTROL       = int(CMD.STARTUP_CONTROL)
CMD_STOP_SYSTEM           = int(CMD.STOP_SYSTEM)
MAX_RECEIVERS = FDDS_MAX_RECEIVERS
SYSTEM_STATE_IDLE    = 0
SYSTEM_STATE_RUNNING = 9
SYSTEM_STATE_FAILED  = 10
SYSTEM_STARTUP_STATE_NAMES = {
    0: 'IDLE', 1: 'PINGING', 2: 'REGISTERING', 3: 'GETTING_IDS', 4: 'VERIFYING_CLOCKS',
    5: 'WAITING_SYNC', 6: 'RESETTING_COUNTERS', 7: 'STARTING_GATHERING',
    8: 'STARTING_MEASUREMENT', 9: 'RUNNING', 10: 'FAILED',
}
SYSTEM_STARTUP_ERROR_NAMES = {
    0: 'NONE', 1: 'NO_NODES', 2: 'PING_TIMEOUT', 3: 'REGISTER_FAILED', 4: 'GET_ID_FAILED',
    5: 'CLOCK_MISMATCH', 6: 'CLOCK_FREQ', 7: 'SYNC_TIMEOUT', 8: 'COUNTER_RESET_FAILED',
    9: 'GATHERING_FAILED', 10: 'START_MEAS_FAILED', 11: 'ABORTED',
}
SYSTEM_ERROR_CLOCK_FREQ = 6
SYSTEM_CLOCK_FREQ_MIN = 396000
SYSTEM_CLOCK_FREQ_MAX = 404000
SYSTEM_STATUS_POLL_INTERVAL_MS = 1000
SYSTEM_STATUS_POLL_MAX = 120          # ~2 min, like the FW CLI
SYSTEM_WATCHDOG_INTERVAL_MS = 1000
SYSTEM_DATA_STALL_TIMEOUT_S = 2.0     # no data for this long => read state by command
SYSTEM_DIAG_WAIT_MS = 600             # wait after a diagnostic step to see if data resumes
# System status label colours (matches the green/red device-label scheme)
SYSTEM_STATUS_COLOR_OK    = 'green'     # RUNNING
SYSTEM_STATUS_COLOR_ERROR = 'red'       # FAILED / no CCU / no ACK / data stalled / timeout
SYSTEM_STATUS_COLOR_BUSY  = '#ffb84d'   # startup in progress / starting / no response (transient)
SYSTEM_STATUS_COLOR_IDLE  = '#cfcfcf'   # IDLE / stopped (neutral)

# Brief blue flash on the device label when a trigger packet arrives from it
TRIGGER_FLASH_MS = 250
TRIGGER_FLASH_STYLE = 'background-color: #2196f3; color: white'
SAMPLING_INDICATOR_STYLE_ACTIVE = 'background-color: #35d24a; color: black'
SAMPLING_INDICATOR_STYLE_WAIT_PRETRIGGER = 'background-color: #9ad8ff; color: black'
SAMPLING_INDICATOR_STYLE_RENDER = 'background-color: #ffd84d; color: black'
SAMPLING_PRETRIGGER_WAIT_POLL_MS = 100

FAULT_INDICATOR_SIZE = 20
FAULT_INDICATOR_COLORS = {
    (0, 0): '#2e7d32',
    (0, 1): '#f4d03f',
    (1, 0): '#e67e22',
    (1, 1): '#c0392b',
}
FAULT_INDICATOR_UNKNOWN = '#bdbdbd'

# ISOMON HW debug panel: algorithm enable + AGPIO0..4 read/toggle via CMD_GPIO_DIAG.
# AGPIO0..4 map to GPIO port E, pins 7..11 (see FW App/system/hw_profile.cpp
# hw_profile_agpio()); only AGPIO1 (S2)/AGPIO2 (S3) are driven by the isomon_iso
# algorithm, the rest are sampled as inputs, but all 5 are addressable for debug.
ISOMON_AGPIO_PORT = 4          # GPIO port E (0=A,1=B,...)
ISOMON_AGPIO_PINS = (7, 8, 9, 10, 11)  # AGPIO0..AGPIO4
DEBUG_BTN_COLOR_ON = '#2e7d32'
DEBUG_BTN_COLOR_OFF = '#c0392b'
DEBUG_BTN_COLOR_UNKNOWN = FAULT_INDICATOR_UNKNOWN
DEBUG_ALG_POLL_INTERVAL_MS = 2000
ANALOG_VALUE_FONT_STYLE = 'font-family: Consolas, "Courier New", monospace; font-size: 16px; font-weight: 600;'
# Muted style for analog labels with no live data (shows the '--' placeholder greyed
# out so a stalled channel is not mistaken for a valid last value).
ANALOG_VALUE_NO_DATA_STYLE = ANALOG_VALUE_FONT_STYLE + ' color: #9e9e9e;'
ISO_VALUE_WIDTH = 9  # -4.3: sign + four integer digits + decimal point + three decimals
ISO_VALUE_DECIMALS = 3

# Stream keys used across capture gating, order tracking and statistics.
STREAM_DATA = 'data'
STREAM_RESULT = 'result'
STREAM_WIDE = 'wide'
STREAM_ISO_RESULT = 'iso_result'
STREAM_KEYS = (STREAM_DATA, STREAM_RESULT, STREAM_WIDE, STREAM_ISO_RESULT)

# Features
FCN_QT_LOGGING = True  # Enable Qt logging handler

CLOCK_FORCED = ['', 'Forced ']
CLOCK_SOURCES = ['Internal', 'External', 'PTP HW', 'PTP SW']
CLOKC_OUTPUTS = ['', ' OUT']
CLOCK_SETTINGS = []
for f in CLOCK_FORCED:
    for s in CLOCK_SOURCES:
        for o in CLOKC_OUTPUTS:
            CLOCK_SETTINGS.append(f"{f}{s}{o}")

# Trigger config byte: bit0 enable, bits2:1 edge, bits4:3 pull (FW trigger.h)
TRIGGER_EDGES = ['Rising', 'Falling', 'Both']
TRIGGER_PULLS = ['No-Pull', 'Pull-Up', 'Pull-Down']
TRIGGER_SETTINGS = ['Disabled']  # index 0 = trigger disabled
for e in TRIGGER_EDGES:
    for p in TRIGGER_PULLS:
        TRIGGER_SETTINGS.append(f"{e} {p}")

def trigger_index_to_byte(index: int) -> int:
    """TRIGGER_SETTINGS list index -> FW config byte."""
    if index <= 0:
        return 0  # disabled
    edge = (index - 1) // len(TRIGGER_PULLS)
    pull = (index - 1) % len(TRIGGER_PULLS)
    return 0x01 | ((edge & 0x03) << 1) | ((pull & 0x03) << 3)

def trigger_byte_to_index(b: int) -> int:
    """FW config byte -> TRIGGER_SETTINGS list index."""
    if not (b & 0x01):
        return 0
    edge = (b >> 1) & 0x03
    pull = (b >> 3) & 0x03
    return 1 + edge * len(TRIGGER_PULLS) + pull

def _resolve_buffered_socket_class(backend: str):
    backend = (backend or DEFAULT_SOCKET_BACKEND).strip().lower()

    if backend in ('auto', 'cpp'):
        try:
            import cppimport
            mod = cppimport.imp('buffered_socket.buffered_socket_cpp')
            return mod.BufferedSocket, 'cpp'
        except BaseException as e:
            if isinstance(e, (KeyboardInterrupt, GeneratorExit)):
                raise
            if backend == 'cpp':
                raise
            logging.getLogger(__name__).warning(
                f"C++ buffered socket import failed ({type(e).__name__}: {e}). Falling back to Python backend."
            )

    if backend in ('auto', 'py', 'python'):
        from buffered_socket_py import BufferedSocket as PyBufferedSocket
        return PyBufferedSocket, 'python'

    raise ValueError(f"Unknown socket backend '{backend}'. Expected one of: auto, cpp, py")

# CRC-16/CCITT checksum and packet struct layouts are provided by the shared fdds
# core (fdds.crc.crc16_ccitt imported above, fdds.protocol.STRUCT below).
CRC_STRUCT = STRUCT.CRC

def _verify_crc(pkt: bytes) -> bytes|None:
    if not pkt or len(pkt)<2:
        return None
    data, recv_crc = pkt[:-2], CRC_STRUCT.unpack(pkt[-2:])[0]
    return data if crc16_ccitt(data)==recv_crc else False

def _signed_u16_delta(new: int, old: int) -> int:
        return ((new - old + 0x8000) & 0xFFFF) - 0x8000

# Packet struct layouts (shared fdds core; TRIGGER has no shared layout yet so stays local)
ID_HEADER_STRUCT = STRUCT.ID_V4         # <HH HBB HBBI3I HBBI HH (last HH = channels_count + _reserved)
ID_HEADER_STRUCT_V5 = STRUCT.ID_V5      # <HH HBB HBBI3I HBBI HBB (channels_count + fault counts)
CHANNEL_HEADER_STRUCT = STRUCT.CHANNEL  # <4s ff (unit, offset, gain)
DATA_HEADER_STRUCT = STRUCT.DATA_HEADER # <HHII (packet_type, packet_num, ptp_seconds, ptp_nanoseconds)
TRIGGER_PACKET_STRUCT = struct.Struct("<HHB3xII") # packet_type, packet_num, sample_num, ptp_seconds, ptp_nanoseconds
# PACKET_ISO_RESULT fixed leading fields (ignore any trailing FW-extension bytes):
# type(H), num(H), ptp_s(I), ptp_ns(I), 10x float (u*, r*), fault_state(H), fault_latched(H)
ISO_RESULT_PREFIX_STRUCT = struct.Struct("<HHII10fHH")
ISO_U_FIELDS = (
    'u1_baseline', 'u2_baseline', 'u1_s2', 'u2_s2', 'u1_s3', 'u2_s3',
)
ISO_R_FIELDS = (
    'r1_via_r3', 'r2_via_r3', 'r1_via_r4', 'r2_via_r4',
)
ISO_LIVE_ROW_1_FIELDS = (
    'r1_via_r3', 'r2_via_r3', 'u1_baseline', 'u1_s2', 'u1_s3', 'u_pos',
)
ISO_LIVE_ROW_2_FIELDS = (
    'r1_via_r4', 'r2_via_r4', 'u2_baseline', 'u2_s2', 'u2_s3', 'u_neg',
)
ISO_LIVE_LABELS = {
    'r1_via_r3': ('R1<sub>R3</sub>', 'R1R3'),
    'r2_via_r3': ('R2<sub>R3</sub>', 'R2R3'),
    'r1_via_r4': ('R1<sub>R4</sub>', 'R1R4'),
    'r2_via_r4': ('R2<sub>R4</sub>', 'R2R4'),
    'u1_baseline': ('U1<sub>base</sub>', 'U1base'),
    'u2_baseline': ('U2<sub>base</sub>', 'U2base'),
    'u1_s2': ('U1<sub>S2</sub>', 'U1S2'),
    'u2_s2': ('U2<sub>S2</sub>', 'U2S2'),
    'u1_s3': ('U1<sub>S3</sub>', 'U1S3'),
    'u2_s3': ('U2<sub>S3</sub>', 'U2S3'),
    'u_pos': ('U<sub>POS</sub>', 'UPOS'),
    'u_neg': ('U<sub>NEG</sub>', 'UNEG'),
}

# Precomputed vectors for vectorised DATA-packet parsing (Phase 2 fast path).
_DATA_SAMPLE_INDEX = np.arange(SAMPLES_PER_PACKET, dtype=np.int64)
# Per-sample PTP step back from the packet's last-sample timestamp.
_DATA_PTP_BACK_STEPS = np.arange(SAMPLES_PER_PACKET - 1, -1, -1, dtype=np.int64) * NS_PER_SAMPLE

def _uses_v5_packet_format(info: dict | None) -> bool:
    return bool(info and info.get('fw_ver_major', 0) >= 5)

def _decode_c_string(raw) -> str:
    """Decode a fixed-size C string (NUL-terminated) to a Python str.

    Only the bytes before the first NUL are valid; the field's remaining bytes
    are padding. Non-bytes input is returned stringified/stripped unchanged.
    """
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw).split(b'\x00', 1)[0].decode('ascii', errors='ignore').strip()
    return str(raw).strip()

def parse_id_packet(data):
    if len(data) < ID_HEADER_STRUCT.size:
        raise ValueError("[ERR]: ID packet is short")
    old_fields = ('packet_type',
                  'state',
                  'fw_id',
                  'fw_ver_major',
                  'fw_ver_minor',
                  'hw_id',
                  'hw_ver_major',
                  'hw_ver_minor',
                  'mcu_serial',
                  'cpu_uid0',
                  'cpu_uid1',
                  'cpu_uid2',
                  'adc_hw_id',
                  'adc_ver_major',
                  'adc_ver_minor',
                  'adc_serial',
                  'channels_count',
                  'reserved')
    unpacked = ID_HEADER_STRUCT.unpack(data[:ID_HEADER_STRUCT.size])
    info = dict(zip(old_fields, unpacked))
    if _uses_v5_packet_format(info):
        v5_fields = old_fields[:-1] + ('fault_state_count', 'fault_latched_count')
        unpacked = ID_HEADER_STRUCT_V5.unpack(data[:ID_HEADER_STRUCT_V5.size])
        info = dict(zip(v5_fields, unpacked))
    else:
        info['fault_state_count'] = info['channels_count']
        info['fault_latched_count'] = 0
    channels_info = ('unit', 'offset', 'gain')
    info['cpu_uid'] = (info.pop('cpu_uid0'), info.pop('cpu_uid1'), info.pop('cpu_uid2'))
    # channels_count may exceed the number of channel_info entries the device
    # actually ships (e.g. the CCU reports fault_output_get_count() but only
    # carries ACQUISITION_CHANNELS channel_info slots), so only parse the
    # entries that are present to avoid reading past the packet.
    available_channels = (len(data) - ID_HEADER_STRUCT.size) // CHANNEL_HEADER_STRUCT.size
    parsed_channels = max(0, min(info['channels_count'], available_channels))
    info['channels'] = [dict(zip(channels_info, CHANNEL_HEADER_STRUCT.unpack(data[ID_HEADER_STRUCT.size+i*CHANNEL_HEADER_STRUCT.size:ID_HEADER_STRUCT.size+(i+1)*CHANNEL_HEADER_STRUCT.size]))) for i in range(parsed_channels)]
    # Decode each channel's fixed 4-byte unit C string once, here, so the rest of
    # the app can treat info['channels'][i]['unit'] as a ready Python str.
    for ch in info['channels']:
        ch['unit'] = _decode_c_string(ch.get('unit', b''))
    return info

class NumpyRing:
    """Fixed-capacity ring buffer backed by a preallocated numpy array.

    Drop-in replacement for the per-sample ``deque`` columns of ``DeviceBuffer``:
    supports ``extend(seq)``, ``clear()``, ``len()``/``bool()``, iteration (yields
    python scalars in arrival order) and ``np.asarray()``/``np.array()`` (returns
    the ordered contiguous array, optionally cast to a dtype).

    The backing store is allocated once via ``np.empty`` so the OS commits resident
    pages lazily (memory grows only as data is written) while still guaranteeing a
    fixed worst-case footprint with no reallocation/copy stalls in the packet hot
    path. Reading is a single contiguous copy instead of the O(N) python-level
    iteration that ``np.array(deque)`` performs, which is the main plot/CSV speedup.
    """
    __slots__ = ('_buf', '_cap', '_start', '_count', '_dtype')

    def __init__(self, capacity:int, dtype):
        self._cap = max(1, int(capacity))
        self._dtype = np.dtype(dtype)
        self._buf = np.empty(self._cap, dtype=self._dtype)
        self._start = 0
        self._count = 0

    def __len__(self):
        return self._count

    def __bool__(self):
        return self._count > 0

    def clear(self):
        self._start = 0
        self._count = 0

    def extend(self, seq):
        src = np.asarray(seq, dtype=self._dtype)
        n = src.size
        if n == 0:
            return
        cap = self._cap
        if n >= cap:
            # Only the most recent ``cap`` elements survive (matches deque(maxlen)).
            self._buf[:] = src[-cap:]
            self._start = 0
            self._count = cap
            return
        end = (self._start + self._count) % cap   # one past the logical end
        first = min(n, cap - end)
        self._buf[end:end + first] = src[:first]
        if first < n:                              # wrapped around the end
            self._buf[:n - first] = src[first:]
        new_count = self._count + n
        if new_count > cap:                        # overwrote the oldest elements
            self._start = (self._start + (new_count - cap)) % cap
            self._count = cap
        else:
            self._count = new_count

    def extend_const(self, value, n:int):
        """Append ``n`` copies of a single ``value`` (equivalent to
        ``extend([value]*n)`` but without building the intermediate python list).
        Used for the per-channel error column where one packet contributes the same
        parity-error count to every sample of the packet."""
        if n <= 0:
            return
        cap = self._cap
        if n >= cap:
            self._buf[:] = value
            self._start = 0
            self._count = cap
            return
        end = (self._start + self._count) % cap
        first = min(n, cap - end)
        self._buf[end:end + first] = value
        if first < n:
            self._buf[:n - first] = value
        new_count = self._count + n
        if new_count > cap:
            self._start = (self._start + (new_count - cap)) % cap
            self._count = cap
        else:
            self._count = new_count

    def _ordered(self):
        """Contiguous copy of the valid elements in arrival (oldest-first) order."""
        if self._count == 0:
            return np.empty(0, dtype=self._dtype)
        cap = self._cap
        end = self._start + self._count
        if end <= cap:
            return self._buf[self._start:end].copy()
        return np.concatenate((self._buf[self._start:], self._buf[:end - cap]))

    def tail(self, k:int):
        """Last ``k`` elements in arrival order (fewer if the ring holds < k), as a
        contiguous array. O(k) -- avoids materialising the whole buffer the way
        ``np.asarray(ring)`` / ``list(ring)`` do, for cheap 'recent samples' stats."""
        if k <= 0 or self._count == 0:
            return np.empty(0, dtype=self._dtype)
        k = min(int(k), self._count)
        start = (self._start + self._count - k) % self._cap
        end = start + k
        if end <= self._cap:
            return self._buf[start:end].copy()
        return np.concatenate((self._buf[start:], self._buf[:end - self._cap]))

    def __array__(self, dtype=None, copy=None):
        arr = self._ordered()
        if dtype is not None:
            arr = arr.astype(dtype, copy=False)
        return arr

    def __iter__(self):
        # Yield python scalars in arrival order (matches deque iteration so list()
        # and slicing behave identically to the previous deque-backed columns).
        return iter(self._ordered().tolist())

# Buffer container
@dataclass
class DeviceBuffer:
    def __init__(self, channels:int=3):
        self._logger = logging.getLogger(__class__.__name__ if logger.application_logger is None else f'{logger.application_logger}.{__class__.__name__}')
        self.lock = threading.Lock()
        # Per-sample columns backed by preallocated numpy ring buffers. signal[0] is
        # the per-sample time index (int64); channel samples need int32 because WIDE
        # ISOMON values are aggregated/scaled and can exceed the raw ADC int16 range.
        self.time   = NumpyRing(BUFFER_SIZE, np.int64)
        self.signal = [NumpyRing(BUFFER_SIZE, np.int64)] + [NumpyRing(BUFFER_SIZE, np.int32) for _ in range(channels)]
        self.error  = [NumpyRing(BUFFER_SIZE, np.int16) for _ in range(channels)]
        # PTP timestamp per row in integer nanoseconds (mirrors the packet PTP time)
        self.ptp    = NumpyRing(BUFFER_SIZE, np.int64)
        # CCU RESULT-packet metadata (one entry per result packet; empty for nodes).
        # These hold python tuples/ints (one per packet, not per sample) so they stay
        # as deques rather than numeric rings.
        self.result_fault_state    = deque(maxlen=BUFFER_SIZE)  # tuple per row: per-node fault_state[GATHERING_DEVICES]
        self.result_fault_latched  = deque(maxlen=BUFFER_SIZE)  # tuple per row: per-node fault_latched[GATHERING_DEVICES]
        self.result_parity_errors  = deque(maxlen=BUFFER_SIZE)  # tuple per row: parity_errors[GATHERING_DEVICES][ACQUISITION_CHANNELS]
        self.result_crc_error_mask = deque(maxlen=BUFFER_SIZE)  # int per row
        # WIDE packet metadata (Isomon wide-aggregated data; empty for nodes).
        # One entry per WIDE sample record, stored as deques of ints.
        self.wide_sums       = [deque(maxlen=BUFFER_SIZE) for _ in range(channels)]  # per-channel sum per row
        self.wide_present    = [deque(maxlen=BUFFER_SIZE) for _ in range(channels)]  # per-channel presence flag per row
        self.wide_agg_counts = deque(maxlen=BUFFER_SIZE)  # aggregation count per row
        self.wide_agpio_bits = deque(maxlen=BUFFER_SIZE)  # AGPIO logical-level snapshot per row
        # PACKET_ISO_RESULT series (Isomon): time-indexed float values.
        self.iso_time = NumpyRing(BUFFER_SIZE, np.int64)
        self.iso_ptp = NumpyRing(BUFFER_SIZE, np.int64)
        self.iso_u = {name: NumpyRing(BUFFER_SIZE, np.float32) for name in ISO_U_FIELDS}
        self.iso_r = {name: NumpyRing(BUFFER_SIZE, np.float32) for name in ISO_R_FIELDS}
        self.iso_fault_state = NumpyRing(BUFFER_SIZE, np.int32)
        self.iso_fault_latched = NumpyRing(BUFFER_SIZE, np.int32)
        # Monotonic change counter bumped on every append; lets the plot skip a
        # redraw when nothing new has arrived (e.g. a finished trigger/new-sampling
        # capture that already holds all the data it wanted).
        self.revision = 0

    def extend(self, t:List[int], samples:List[List[int]], errs:List[int], ptp:List[int]):
        with self.lock:
            self.time.extend(t)
            for ch, sig in enumerate(samples):
                self.signal[ch+1].extend(sig)
                self.error[ch].extend_const(errs[ch], len(sig))
            self.signal[0].extend(t)
            self.ptp.extend(ptp)
            self.revision += 1

    def extend_result(self, t:List[int], samples:List[List[int]], errs:List[int], ptp:List[int],
                      fault_state:Tuple[int, ...], fault_latched:Tuple[int, ...],
                      parity_errors:Tuple[int, ...], crc_error_mask:int):
        with self.lock:
            self.time.extend(t)
            for ch, sig in enumerate(samples):
                self.signal[ch+1].extend(sig)
                self.error[ch].extend_const(errs[ch], len(sig))
            self.signal[0].extend(t)
            self.ptp.extend(ptp)
            self.result_fault_state.extend([fault_state]*len(t))
            self.result_fault_latched.extend([fault_latched]*len(t))
            self.result_parity_errors.extend([parity_errors]*len(t))
            self.result_crc_error_mask.extend([crc_error_mask]*len(t))
            self.revision += 1

    def extend_wide(self, t:List[int], samples:List[List[int]], ptp:List[int],
                    wide_sums:List[Tuple[int, ...]], wide_present:List[Tuple[bool, ...]],
                    agg_counts:List[int], agpio_bits_list:List[int]):
        """Extend buffer with WIDE packet aggregated data.
        
        Args:
            t: time indices (sample numbers)
            samples: averaged samples per channel (sum/agg_count) as int32 per channel
            ptp: PTP timestamps in nanoseconds
            wide_sums: original sums per channel per sample
            agg_counts: aggregation count per sample
            agpio_bits_list: AGPIO bits snapshot per sample
        """
        with self.lock:
            self.time.extend(t)
            for ch, sig in enumerate(samples):
                self.signal[ch+1].extend(sig)
                self.error[ch].extend_const(0, len(sig))  # no parity errors for WIDE
            self.signal[0].extend(t)
            self.ptp.extend(ptp)
            # Store WIDE metadata
            for ch_idx in range(len(self.wide_sums)):
                if wide_sums and ch_idx < len(wide_sums[0]):
                    # Extract ch_idx-th sum from each wide_sums tuple.
                    self.wide_sums[ch_idx].extend(w[ch_idx] for w in wide_sums)
                else:
                    # Keep all WIDE metadata columns length-aligned for CSV export
                    # even when this channel is not present in a given packet.
                    self.wide_sums[ch_idx].extend([0] * len(t))
                if wide_present and ch_idx < len(wide_present[0]):
                    self.wide_present[ch_idx].extend(bool(w[ch_idx]) for w in wide_present)
                else:
                    self.wide_present[ch_idx].extend([False] * len(t))
            self.wide_agg_counts.extend(agg_counts)
            self.wide_agpio_bits.extend(agpio_bits_list)
            self.revision += 1

    def extend_iso_result(self, t:int, ptp_ns:int, u_vals:dict, r_vals:dict, fault_state:int, fault_latched:int):
        with self.lock:
            self.iso_time.extend([int(t)])
            self.iso_ptp.extend([int(ptp_ns)])
            for name in ISO_U_FIELDS:
                self.iso_u[name].extend([float(u_vals.get(name, np.nan))])
            for name in ISO_R_FIELDS:
                self.iso_r[name].extend([float(r_vals.get(name, np.nan))])
            self.iso_fault_state.extend([int(fault_state)])
            self.iso_fault_latched.extend([int(fault_latched)])
            self.revision += 1


def _is_sorted(a) -> bool:
    """True if the 1-D array is non-decreasing (a[i] <= a[i+1] for all i)."""
    return a.size < 2 or bool(np.all(a[1:] >= a[:-1]))


def _capture_window_bounds(trigger_index, pre_packets, post_packets, result_rows=False):
    if trigger_index is None:
        return 0, 0, None
    if result_rows:
        trigger_packet = trigger_index / SAMPLES_PER_PACKET
        return (trigger_packet - pre_packets,
                trigger_packet + post_packets,
                round(trigger_packet) * PACKET_PERIOD)
    return (trigger_index - pre_packets * SAMPLES_PER_PACKET,
            trigger_index + post_packets * SAMPLES_PER_PACKET,
            None)


def _timestamp_window_slice(timestamps, lower, upper):
    """Include the nearest packet strictly outside each time-window boundary."""
    start = max(0, int(np.searchsorted(timestamps, lower, side='left')) - 1)
    stop = min(len(timestamps), int(np.searchsorted(timestamps, upper, side='right')) + 1)
    return slice(start, stop)


def _clip_curve_window(x, y, lower, upper):
    """Clip line segments, interpolating boundary points without extrapolation."""
    if not len(x):
        return x, y
    inside = (x >= lower) & (x <= upper)
    boundaries = [bound for bound in dict.fromkeys((lower, upper))
                  if x[0] < bound < x[-1] and not np.any(x == bound)]
    clipped_x = np.sort(np.concatenate((x[inside], boundaries)))
    return clipped_x, np.interp(clipped_x, x, y)


def plot_sort_order(idx0, state, margin=PLOT_SORT_MARGIN_SAMPLES):
    """Stable argsort of an append-only, locally-reordered index column, computed
    incrementally so each call only sorts the newly appended tail plus ``margin``
    samples of overlap (the junction) instead of the whole buffer.

    ``idx0`` is the current arrival-order index array (1-D, integer). ``state`` is
    the dict returned by the previous call for the same device (or ``None`` on the
    first call / after a reset). Returns ``(order, new_state)`` where ``order`` is
    either:
      * ``None`` -- ``idx0`` is already ascending, so the identity order applies and
        the caller can skip reordering entirely (the common case), or
      * an int ``ndarray`` permutation mapping sorted position -> raw arrival index,
        byte-for-byte equal to ``np.argsort(idx0, kind='stable')`` as long as no
        packet was reordered by more than ``margin`` samples.

    Correctness relies on the column being append-only (detected via endpoint
    sentinels); any non-append change (clear, ring wrap, shrink) transparently
    falls back to a full sort.
    """
    n = int(idx0.size)
    if n == 0:
        return None, {'n': 0, 'first': 0, 'last': 0, 'order': None}

    append_ok = (state is not None and state['n'] > 0 and n >= state['n']
                 and idx0[0] == state['first'] and idx0[state['n'] - 1] == state['last'])

    def _state(order):
        return {'n': n, 'first': int(idx0[0]), 'last': int(idx0[n - 1]), 'order': order}

    if not append_ok:
        order = None if _is_sorted(idx0) else np.argsort(idx0, kind='stable')
        return order, _state(order)

    prev_n = state['n']
    if n == prev_n:                      # nothing appended since last frame
        return state['order'], state
    prev_order = state['order']
    lo = max(0, prev_n - margin)         # start of the region that may still move

    if prev_order is None:
        # The whole previous buffer was already sorted (identity). If appending the
        # new tail keeps it sorted across the junction, it stays identity.
        window = idx0[lo:]
        joins = (lo == 0) or (window[0] >= idx0[lo - 1])
        if joins and _is_sorted(window):
            return None, _state(None)
        keep_head = np.arange(lo)
        tail_old = np.arange(lo, prev_n)
    else:
        keep_head = prev_order[:max(0, prev_n - margin)]
        tail_old = prev_order[max(0, prev_n - margin):]

    new_raw = np.arange(prev_n, n)
    combine = np.concatenate((tail_old, new_raw))
    w = np.argsort(idx0[combine], kind='stable')
    order = np.concatenate((keep_head, combine[w]))
    return order, _state(order)


# Async UDP socket
class AsyncSocket:
    def __init__(self, loop, local_port:int, label:str, backend: str = DEFAULT_SOCKET_BACKEND,
                 rcvbuf: int = DATA_SOCKET_RCVBUF_BYTES):
        self._logger = logging.getLogger(__class__.__name__ if logger.application_logger is None else f'{logger.application_logger}.{__class__.__name__}')
        self.loop = loop
        self.queue = asyncio.Queue()
        self._closed = False
        self._recv_task = None
        self.backend_name = 'unknown'

        socket_cls, self.backend_name = _resolve_buffered_socket_class(backend)
        self.sock = socket_cls(max_size=4096, name=label)
        self.sock.bind(port=local_port)
        self.sock.settimeout(DATA_SOCKET_RECV_TIMEOUT_S)

        # Grow the OS UDP receive buffer so a synchronous processing burst (the
        # trigger flush) cannot overflow it and drop packets.
        if rcvbuf and hasattr(self.sock, 'set_recv_buffer'):
            try:
                applied = self.sock.set_recv_buffer(rcvbuf)
                self._logger.info(f'AsyncSocket SO_RCVBUF requested={rcvbuf} applied={applied}')
            except Exception as e:
                self._logger.warning(f'Failed to set SO_RCVBUF={rcvbuf}: {e}')

        self._recv_task = loop.create_task(self._recv_loop())
        self._logger.info(f'AsyncSocket backend={self.backend_name}')

    async def _recv_loop(self):
        while not self._closed:
            try:
                data, addr = self.sock.recvfrom(4096)
                self.queue.put_nowait((data, addr))
                await asyncio.sleep(0)
            except socket.timeout:
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                break
            except Exception as e:
                if self._closed:
                    break
                self._logger.warning(f'AsyncSocket recv loop exception: {e}')
                await asyncio.sleep(0.01)

    def sendto(self, data:bytes, target:Tuple[str,int]):
        self.sock.sendto(data, target)

    async def stop_receiver(self):
        if self._recv_task and not self._recv_task.done():
            self._recv_task.cancel()
            await asyncio.gather(self._recv_task, return_exceptions=True)
        self._recv_task = None

    async def aclose(self):
        if self._closed:
            return
        self._closed = True
        await self.stop_receiver()
        try:
            if self.sock:
                self.sock.close()
        finally:
            self.sock = None
    
    def clear_queue(self):
        while True:
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break

# PTP mode container
class PTPMode:
    enabled: bool = True
    device_manager: DeviceManager = None
    
    def __init__(self):
        self._logger = logging.getLogger(__class__.__name__ if logger.application_logger is None else f'{logger.application_logger}.{__class__.__name__}')
        self.samples_awaited = 0
        self.pretrigger_packets = 0
        self.posttrigger_ms = 0
        self.pretrigger_ms = 0
        self.trigger_sample_num = 0
        self.waiting_for_trigger = False
        self.trigger_mode = False
        self.immediate_trigger = False

    def fire_trigger(self, trigger_order:int|None = None, trigger_ptp_ns:int|None = None):
        if not self.enabled:
            return
        if not self.trigger_mode:
            return
        if not self.waiting_for_trigger:
            return
        self.waiting_for_trigger = False
        self.device_manager.ptp_trigger(trigger_order, trigger_ptp_ns=trigger_ptp_ns)


def _packets_from_ms_ceil(ms: int | float, rate_hz: float) -> int:
    """Convert a capture window in ms to packet count with upward rounding."""
    if ms <= 0 or rate_hz <= 0:
        return 0
    return int(math.ceil((float(ms) * float(rate_hz)) / 1000.0))

ptp_mode = PTPMode()

# Single device client
class Device:
    # Packet type ids sourced from the shared fdds PACKET enum
    PKT_TYPE_ACK = int(PACKET.ACK)
    PKT_TYPE_ID = int(PACKET.ID)
    PKT_TYPE_DATA = int(PACKET.DATA)
    PKT_TYPE_TRIGGER = int(PACKET.TRIGGER)
    PKT_TYPE_LOG  = int(PACKET.LOG)
    PKT_TYPE_RESULT  = int(PACKET.RESULT)
    PKT_TYPE_WIDE = int(PACKET.WIDE_DATA)
    PKT_TYPE_ISO_RESULT = 10

    def __init__(self, ip:str, cmd_port:int, data_port:int, loop, manager=None):
        self._logger = logging.getLogger(__class__.__name__ if logger.application_logger is None else f'{logger.application_logger}.{__class__.__name__}')
        self.ip, self.cmd_port, self.data_port, self.loop = ip,cmd_port,data_port,loop
        self.manager = manager
        self.channels = 2
        self.result_channels = 2
        self._cmd_lock = threading.Lock()
        self.cmd_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.cmd_sock.settimeout(RECV_TIMEOUT_S)
        self.cmd_sock.connect((ip, cmd_port))
        self.buffer = DeviceBuffer(max(self.channels, self.result_channels))
        self.id = int(ip.split('.')[3])
        self.header_struct = struct.Struct('<HH')
        self.silent_ping = False
        self.role = 'node'
        self.is_isomon = False
        self.stream_enable_mask = ISOMON_STREAM_ENABLE_WIDE | ISOMON_STREAM_ENABLE_ISO_RESULT
        self.stream_rate_hz = {
            STREAM_DATA: float(PACKET_RATE_HZ),
            STREAM_RESULT: float(PACKET_RATE_HZ),
            STREAM_WIDE: float(PACKET_RATE_HZ),
            STREAM_ISO_RESULT: 0.0,  # Variable cadence: capture uses PTP timestamps.
        }
        self.capture_active = False
        self.capture_counters = {k: 0 for k in STREAM_KEYS}
        self.capture_limits = {k: 0 for k in STREAM_KEYS}
        self.ptp_triggered = False
        self.received_last = 0
        self.last_data_time = 0.0
        # Time of the last packet of ANY type received from this device (data, result,
        # log or ACK). Used by the firewall keepalive to decide when the pinhole for the
        # data/log port needs re-opening; distinct from last_data_time (which must only
        # track real data for the stall watchdog, not logs/ACKs).
        self.last_recv_time = 0.0
        self.last_ack_time = 0.0
        self.input_packet_rings = {k: deque(maxlen=PTP_TRIGGER_RING_PACKETS) for k in STREAM_KEYS}
        self.first_order_by_stream = {k: None for k in STREAM_KEYS}
        self.last_order_by_stream = {k: None for k in STREAM_KEYS}
        self.packet_index_by_stream = {k: 0 for k in STREAM_KEYS}
        self.trigger_order_by_stream = {k: None for k in STREAM_KEYS}
        self.trigger_time_index_by_stream = {k: None for k in STREAM_KEYS}
        self.trigger_sample_num = 0
        self.pretrigger_packets_by_stream = {k: 0 for k in STREAM_KEYS}
        self.capture_expected_by_stream = {k: 0 for k in STREAM_KEYS}
        self.last_flush_info_by_stream = {k: None for k in STREAM_KEYS}
        self.last_fault_state = 0
        self.last_fault_latched = 0
        self.last_fault_valid = False
        self.last_agpio_bits = 0    # ISOMON AGPIO0..4 live level snapshot (bits 0-4)
        self.last_agpio_valid = False
        # Bumped on every incoming packet that refreshes the live fault/analog values,
        # even when nothing is appended to the plot buffer (e.g. PTP mode waiting for a
        # trigger). Lets the GUI refresh the indicators/labels independently of
        # buffer.revision (which only advances while data is captured into the plot).
        self.live_revision = 0
        self.digital_channels = []  # descriptors from CMD_GET_DIGITAL_CHANNELS
        self.last_analog_values = [0.0] * self.channels
        self.last_analog_valid = False
        self.analog_units = ['-'] * self.channels
        self.analog_decimals = [3] * self.channels
        self.analog_widths = [8] * self.channels
        self.wide_channel_mask = WIDE_CH_POS | WIDE_CH_NEG
        self._wide_last_raw = [0] * self.channels
        self._iso_first_ptp_ns = None
        self.iso_trigger_ptp_ns: int | None = None
        self.iso_capture_window_ns: tuple[int, int] | None = None
        self.iso_capture_done = False
        self.iso_live_valid = False
        self.iso_live_values = {name: np.nan for name in (*ISO_U_FIELDS, *ISO_R_FIELDS)}
        self._unknown_pkt_types_logged = set()
        
    def _set_input_ring_maxlen(self, stream_key: str, maxlen: int):
        maxlen = max(1, int(maxlen))
        ring = self.input_packet_rings.get(stream_key)
        if ring is None or ring.maxlen == maxlen:
            return
        self.input_packet_rings[stream_key] = deque(ring, maxlen=maxlen)
        
    def _refresh_isomon_ring_sizes(self):
        if not (self.role == 'isomon' or self.is_isomon):
            return
        wide_packet_factor = max(1, int(bool(self.wide_channel_mask & WIDE_CH_POS)) + int(bool(self.wide_channel_mask & WIDE_CH_NEG)))
        self._set_input_ring_maxlen(STREAM_WIDE, int(PTP_TRIGGER_RING_PACKETS) * wide_packet_factor)

    def _parse_iso_result_packet(self, data: bytes):
        """Parse PACKET_ISO_RESULT payload prefix and return dict or None."""
        if len(data) < ISO_RESULT_PREFIX_STRUCT.size:
            return None
        vals = ISO_RESULT_PREFIX_STRUCT.unpack_from(data, 0)
        (_ptype, packet_num, ptp_sec, ptp_ns,
         u1_baseline, u2_baseline, u1_s2, u2_s2, u1_s3, u2_s3,
         r1_via_r3, r2_via_r3, r1_via_r4, r2_via_r4,
         fault_state, fault_latched) = vals
        return {
            'packet_num': packet_num,
            'ptp_ns_total': int(ptp_sec) * 1_000_000_000 + int(ptp_ns),
            'u1_baseline': float(u1_baseline),
            'u2_baseline': float(u2_baseline),
            'u1_s2': float(u1_s2),
            'u2_s2': float(u2_s2),
            'u1_s3': float(u1_s3),
            'u2_s3': float(u2_s3),
            'r1_via_r3': float(r1_via_r3),
            'r2_via_r3': float(r2_via_r3),
            'r1_via_r4': float(r1_via_r4),
            'r2_via_r4': float(r2_via_r4),
            'fault_state': int(fault_state),
            'fault_latched': int(fault_latched),
        }

    def active_capture_streams(self) -> List[str]:
        if self.role == 'ccu':
            return [STREAM_RESULT]
        if self.role == 'isomon' or self.is_isomon:
            streams = []
            if self.stream_enable_mask & ISOMON_STREAM_ENABLE_WIDE:
                streams.append(STREAM_WIDE)
            if self.stream_enable_mask & ISOMON_STREAM_ENABLE_ISO_RESULT:
                streams.append(STREAM_ISO_RESULT)
            return streams or [STREAM_WIDE, STREAM_ISO_RESULT]
        return [STREAM_DATA]

    def stream_rate(self, stream_key: str) -> float:
        return max(1.0, float(self.stream_rate_hz.get(stream_key, PACKET_RATE_HZ)))

    def _track_order(self, stream_key: str, order: int) -> int:
        """Track packet order for one stream.

        Returns:
          1  -> new/advanced order (time index advances)
          0  -> duplicate order (same logical time step)
         -1  -> late/out-of-order packet (older than last accepted order)
        """
        first = self.first_order_by_stream[stream_key]
        if first is None:
            self.first_order_by_stream[stream_key] = order
            self.last_order_by_stream[stream_key] = order
            self.packet_index_by_stream[stream_key] = 0
            return 1
        last = self.last_order_by_stream[stream_key]
        delta = _signed_u16_delta(order, last)
        if delta < 0:
            return -1
        if delta == 0:
            return 0
        if delta > 1000:
            self._logger.warning(
                f"Dev {self.ip} large {stream_key} packet jump: order={order}, "
                f"last={last}, delta={delta}"
            )
        self.packet_index_by_stream[stream_key] += delta
        self.last_order_by_stream[stream_key] = order
        return 1

    def _capture_limit_reached(self, stream_key: str) -> bool:
        if stream_key == STREAM_ISO_RESULT and self.iso_capture_window_ns is not None:
            return self.iso_capture_done
        limit = int(self.capture_limits.get(stream_key, 0))
        if limit <= 0:
            return False
        return int(self.capture_counters.get(stream_key, 0)) >= limit

    def _capture_count_packet(self, stream_key: str):
        if (int(self.capture_limits.get(stream_key, 0)) > 0
                or (stream_key == STREAM_ISO_RESULT and self.iso_capture_window_ns is not None)):
            self.capture_counters[stream_key] = int(self.capture_counters.get(stream_key, 0)) + 1

    def _capture_accept_packet(self, stream_key: str):
        """Mark one packet as accepted into capture for the given stream."""
        self._capture_count_packet(stream_key)
        if self.capture_active and self._capture_all_streams_done():
            stream_windows = []
            for key in self.active_capture_streams():
                trig = self.trigger_order_by_stream.get(key)
                first = self.first_order_by_stream.get(key)
                last = self.last_order_by_stream.get(key)
                if trig is None or first is None or last is None:
                    stream_windows.append(f"{key}:n/a")
                    continue
                pre_eff = int(_signed_u16_delta(trig, first))
                post_eff = int(_signed_u16_delta(last, trig))
                stream_windows.append(f"{key}:pre={pre_eff},post={post_eff}")
            self._logger.info(
                f"PTP capture done dev {self.id}: "
                f"counters={self.capture_counters}, limits={self.capture_limits}, "
                f"windows=[{', '.join(stream_windows)}]"
            )
            self.capture_active = False

    def _capture_all_streams_done(self) -> bool:
        streams = self.active_capture_streams()
        if not streams:
            return True
        for stream_key in streams:
            if stream_key == STREAM_ISO_RESULT and self.iso_capture_window_ns is not None:
                if not self.iso_capture_done:
                    return False
                continue
            limit = int(self.capture_limits.get(stream_key, 0))
            if limit > 0 and int(self.capture_counters.get(stream_key, 0)) < limit:
                return False
        return True

    def _set_isomon_stream_config(self, stream_enable_mask: int, agg_count: int, avg_samples: int):
        self.is_isomon = True
        self.role = 'isomon'
        self.stream_enable_mask = int(stream_enable_mask) & 0xFF
        agg = max(1, int(agg_count))
        self._refresh_isomon_ring_sizes()
        self.stream_rate_hz[STREAM_WIDE] = float(PACKET_RATE_HZ) / float(agg)

    def _send_cmd(self, code:int, payload:bytes=b'', expect:bool=True, socket_ = None,
                  port:int|None = None,
                  response_matcher: Callable[[bytes], bool] | None = None):
        with self._cmd_lock:
            pkt = struct.pack('<I', code) + payload
            if socket_ is None:
                self.cmd_sock.send(pkt)
            else:
                socket_.sendto(pkt, (self.ip, port or self.cmd_port))
            if not expect:
                return None
            receive_socket = socket_ or self.cmd_sock
            original_timeout = receive_socket.gettimeout()
            deadline = time.monotonic() + (
                original_timeout if original_timeout is not None else RECV_TIMEOUT_S)
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    receive_socket.settimeout(remaining)
                    response = receive_socket.recv(2048)
                    if len(response) >= STRUCT.ACK.size:
                        packet_type, state, ack_cmd = STRUCT.ACK.unpack_from(response)
                        if packet_type == self.PKT_TYPE_ACK and ack_cmd != code:
                            self._logger.warning(
                                f'Dev {self.ip}: skipping unrelated ACK cmd={ack_cmd} '
                                f'while waiting for cmd={code}, state=0x{state:04X}, '
                                f'RX[{len(response)} B]={response[:64].hex(" ")}')
                            continue
                        if (packet_type == self.PKT_TYPE_ACK and ack_cmd == code
                                and response_matcher is not None
                                and not response_matcher(response)):
                            self._logger.warning(
                                f'Dev {self.ip}: skipping mismatched ACK cmd={ack_cmd} '
                                f'while waiting for cmd={code}, state=0x{state:04X}, '
                                f'RX[{len(response)} B]={response[:64].hex(" ")}')
                            continue
                    return response
            except socket.timeout:
                return None
            finally:
                receive_socket.settimeout(original_timeout)
        
    def ping(self, socket_=None, silent=False, port:int|None = None)->bool:
        self.silent_ping = silent
        return bool(self._send_cmd(0, struct.pack('?', silent), expect=socket_ is None, socket_=socket_, port=port))

    def _parse_id(self, pkt:bytes | None):
        try:
            if pkt is None:
                self._logger.warning(f"Dev {self.ip} did not respond to get ID cmd.")
                return None
            pkt = _verify_crc(pkt)
            if pkt is None:
                self._logger.warning(f"Dev {self.ip} returned too short ID packet.")
                return None
            elif pkt is False:
                self._logger.warning(f"Dev {self.ip} returned ID packet with incorrect CRC.")
                return None
            info = parse_id_packet(pkt)
            self.channels = int(info['channels_count'])
            self.result_channels = int(info.get('fault_state_count', self.channels))
            self.buffer = DeviceBuffer(max(self.channels, self.result_channels))
            self.info = info
            self._build_analog_display_meta()
            self._log_channel_calibration()
            return info
        except Exception as e:
            self._logger.warning(f"Dev {self.ip} failed to parse ID packet: {e}")
            return None

    def get_id(self)->dict|None:
        return self._parse_id(self._send_cmd(1) or b'')

    def get_fw_info(self) -> dict | None:
        """CMD_GET_FW_ID -> parsed fw_info fields, or None on comm/format errors."""
        res = self._send_cmd_with_ack(int(CMD.GET_FW_ID))
        if res is None:
            self._logger.warning(f"Dev {self.ip} failed to get FW info (no/invalid ACK).")
            return None
        _state, extra = res
        if len(extra) < STRUCT.FW_INFO.size:
            self._logger.warning(f"Dev {self.ip} FW info reply too short ({len(extra)}).")
            return None
        fields = STRUCT.FW_INFO.unpack(extra[:STRUCT.FW_INFO.size])
        (fw_ver_id, fw_ver_major, fw_ver_minor,
         build_number, _build_cfg_raw, build_time_raw, built_by_raw,
         _variant_id, _boot_bank, _reserved,
         _uptime_ms, _reset_reason) = fields
        build_time = build_time_raw.split(b'\x00', 1)[0].decode('utf-8', errors='replace')
        built_by = built_by_raw.split(b'\x00', 1)[0].decode('utf-8', errors='replace')
        return {
            'fw_id': int(fw_ver_id),
            'fw_ver_major': int(fw_ver_major),
            'fw_ver_minor': int(fw_ver_minor),
            'build_number': int(build_number),
            'build_time': build_time,
            'built_by': built_by,
        }

    @staticmethod
    def _parse_alg_get(extra: bytes) -> dict | None:
        """Parse CMD_GET_ALG_CONFIG ACK payload: tag, schema, section, body."""
        if len(extra) < 5:
            return None
        tag, schema, section = struct.unpack_from('<HHB', extra, 0)
        return {'tag': tag, 'schema': schema, 'section': section, 'body': extra[5:]}

    def get_alg_config_section(self, section_id: int) -> dict | None:
        """Read one section of current (RAM) algorithm parameters."""
        self.last_alg_config_error = None
        expected_section = section_id & 0xFF
        ignored_replies = []

        def matches_requested_section(response: bytes) -> bool:
            if (len(response) < STRUCT.ACK.size + 5
                    or response[12] != expected_section):
                ignored_replies.append(response)
                return False
            return True

        res = self._send_cmd_with_ack(
            int(CMD.GET_ALG_CONFIG), bytes([expected_section]),
            response_matcher=matches_requested_section)
        if res is None:
            self.last_alg_config_error = getattr(self, 'last_ack_error', None) or 'Chybí platná ACK odpověď.'
            if ignored_replies:
                ignored = ', '.join(
                    response[:64].hex(' ') for response in ignored_replies[-3:])
                self.last_alg_config_error += (
                    f' Ignorováno {len(ignored_replies)} ACK s jinou/chybějící sekcí: {ignored}.')
                self._logger.warning(
                    f'Dev {self.ip} GET_ALG_CONFIG: {self.last_alg_config_error}')
            return None
        state, extra = res
        parsed = self._parse_alg_get(extra)
        if parsed is None:
            self.last_alg_config_error = (
                f'ACK přišla, ale alg_config payload má {len(extra)} B, minimum je 5 B '
                f'(state=0x{state:04X}, payload={extra.hex(" ") or "<prázdný>"}). '
                'Příčina není v ACK uvedena; možný nepodporovaný požadavek nebo jiné FW rozhraní.')
        elif parsed['section'] != (section_id & 0xFF):
            self.last_alg_config_error = (
                f'ACK obsahuje jinou sekci: 0x{parsed["section"]:02X}, '
                f'očekávána 0x{section_id & 0xFF:02X} '
                f'(tag=0x{parsed["tag"]:04X}, schema={parsed["schema"]}, state=0x{state:04X}).')
        else:
            return parsed
        self._logger.warning(f'Dev {self.ip} GET_ALG_CONFIG: {self.last_alg_config_error}')
        return None

    @staticmethod
    def _parse_alg_get_saved(extra: bytes) -> dict | None:
        if len(extra) < 6:
            return None
        tag, schema, section, valid = struct.unpack_from('<HHBB', extra, 0)
        return {'tag': tag, 'schema': schema, 'section': section,
                'valid': bool(valid), 'body': extra[6:]}

    def get_alg_config_saved_section(self, section_id: int) -> dict | None:
        """Read one persisted algorithm-config section."""
        res = self._send_cmd_with_ack(
            int(CMD.GET_ALG_CONFIG_SAVED), bytes([section_id & 0xFF]))
        if res is None:
            return None
        _state, extra = res
        return self._parse_alg_get_saved(extra)

    def save_alg_config(self) -> bool | None:
        """Persist the current algorithm config to flash."""
        res = self._send_cmd_with_ack(int(CMD.SAVE_ALG_CONFIG), bytes([SAVE_KEY]))
        if res is None:
            return None
        _state, extra = res
        return bool(extra[0]) if extra else False

    def get_calibration(self, source: int = 0) -> dict | None:
        """Read device calibration: source 0 is effective RAM, 1 is stored flash."""
        res = self._send_cmd_with_ack(int(CMD.GET_CALIBRATION), bytes([source & 0xFF]))
        if res is None:
            return None
        _state, extra = res
        if len(extra) < 3:
            return None
        actual_source, channel_count = struct.unpack_from('<BH', extra, 0)
        offset = 3
        channels = []
        for _ in range(channel_count):
            end = offset + STRUCT.CHANNEL.size
            if end > len(extra):
                return None
            unit_bytes, ch_offset, ch_gain = STRUCT.CHANNEL.unpack(extra[offset:end])
            channels.append({
                'unit': unit_bytes.decode('utf-8', errors='replace').rstrip('\x00'),
                'offset': ch_offset,
                'gain': ch_gain,
            })
            offset = end
        calibration_info = None
        if offset + CALIBRATION_INFO_DATA_SIZE <= len(extra):
            cal_time, cal_id = STRUCT.CALIBRATION_INFO.unpack(
                extra[offset:offset + CALIBRATION_INFO_DATA_SIZE])
            calibration_info = {'time': cal_time, 'id': cal_id}
            offset += CALIBRATION_INFO_DATA_SIZE
        isomon_resistors = None
        if offset + 6 * struct.calcsize('<f') <= len(extra):
            resistor_values = struct.unpack_from('<6f', extra, offset)
            isomon_resistors = dict(zip(
                ('r3', 'r4', 'r5', 'r6', 'r7', 'r8'), resistor_values))
        return {
            'source': actual_source,
            'channels': channels,
            'calibration_info': calibration_info,
            'isomon_resistors': isomon_resistors,
        }

    def get_ccu_calibration(self, device_idx: int) -> list[dict] | None:
        """Read the calibration cached by the CCU for one node slot."""
        if not 0 <= device_idx < GATHERING_DEVICES:
            raise ValueError(f'Neplatný index CCU slotu: {device_idx}.')
        res = self._send_cmd_with_ack(
            int(CMD.GET_CCU_CALIBRATION), bytes([device_idx]))
        if res is None:
            return None
        state, extra = res
        if state != 0:
            raise RuntimeError(
                f'CCU odmítla čtení kalibrace slotu {device_idx} (stav 0x{state:04X}).')
        if len(extra) < 3:
            return None
        actual_idx, channel_count = struct.unpack_from('<BH', extra)
        if actual_idx != device_idx or channel_count > ACQUISITION_CHANNELS:
            return None

        channels = []
        offset = 3
        for _ in range(channel_count):
            end = offset + STRUCT.CHANNEL.size
            if end > len(extra):
                return None
            unit_bytes, ch_offset, ch_gain = STRUCT.CHANNEL.unpack(extra[offset:end])
            channels.append({
                'unit': unit_bytes.decode('utf-8', errors='replace').rstrip('\x00'),
                'offset': ch_offset,
                'gain': ch_gain,
            })
            offset = end
        return channels

    def set_calibration(self, channels: list[dict], save: bool = False,
                        calibration_info: dict | None = None,
                        isomon_resistors: dict | None = None) -> bool | None:
        """Apply device calibration values, optionally persisting them."""
        calibration_info = calibration_info or {}
        payload = struct.pack(
            '<BxH', SAVE_KEY if save else 0, len(channels))
        for channel in channels:
            payload += struct.pack(
                '<3sxff', str(channel['unit']).encode('utf-8')[:3],
                float(channel['offset']), float(channel['gain']))
        payload += struct.pack(
            '<QI', int(calibration_info.get('time', 0)),
            int(calibration_info.get('id', 0)))
        if isomon_resistors is not None:
            resistor_names = ('r3', 'r4', 'r5', 'r6', 'r7', 'r8')
            resistor_values = [float(isomon_resistors[name]) for name in resistor_names]
            if any(not math.isfinite(value) or value <= 0 for value in resistor_values):
                raise ValueError('Hodnoty rezistorové kalibrace ISOMON musí být konečné a kladné.')
            payload += struct.pack('<6f', *resistor_values)
        res = self._send_cmd_with_ack(int(CMD.SET_CALIBRATION), payload)
        if res is None:
            return None
        state, extra = res
        expected_status = 0 if save else 0xFF
        return state == 0 and len(extra) == 1 and extra[0] == expected_status

    def set_alg_config_section(self, section_id: int, data: bytes, save: bool = False) -> dict | None:
        """Update one section of the live (RAM) algorithm parameters.

        Returns {'applied': bool, 'saved': bool}, or None on communication failure.
        """
        payload = bytes([section_id & 0xFF]) + bytes(data)
        if save:
            payload += bytes([0xAC])
        res = self._send_cmd_with_ack(int(CMD.SET_ALG_CONFIG), payload)
        if res is None:
            return None
        _state, extra = res
        applied = bool(extra[0]) if len(extra) >= 1 else False
        saved = bool(extra[1]) if len(extra) >= 2 else False
        return {'applied': applied, 'saved': saved}

    def get_isomon_alg_iso_enable(self) -> bool | None:
        """Read isomon_iso.enable (ALG_SEC_ISOMON_ISO) -> bool, or None on failure."""
        iso_sec = fdds_alg_config.section_by_name('isomon', 'isomon_iso')
        if iso_sec is None:
            return None
        raw = self.get_alg_config_section(iso_sec.id)
        if not raw or len(raw.get('body', b'')) < iso_sec.size:
            return None
        cfg = iso_sec.unpack(raw['body'])
        return bool(int(cfg.get('enable', 0)))

    def set_isomon_alg_iso_enable(self, enable: bool) -> bool | None:
        """Set isomon_iso.enable (ALG_SEC_ISOMON_ISO), preserving other fields (RAM only)."""
        iso_sec = fdds_alg_config.section_by_name('isomon', 'isomon_iso')
        if iso_sec is None:
            return None
        raw = self.get_alg_config_section(iso_sec.id)
        if not raw or len(raw.get('body', b'')) < iso_sec.size:
            return None
        cfg = iso_sec.unpack(raw['body'])
        cfg['enable'] = 1 if enable else 0
        res = self.set_alg_config_section(iso_sec.id, iso_sec.pack(cfg), save=False)
        return bool(res and res.get('applied')) if res is not None else None

    def _gpio_diag_request(self, payload: bytes) -> dict | None:
        """Send a CMD_GPIO_DIAG request and parse the 10-byte ACK payload."""
        res = self._send_cmd_with_ack(int(CMD.GPIO_DIAG), payload)
        if res is None:
            return None
        _state, extra = res
        if len(extra) < 10 or extra[0] != 1:
            return None
        return {
            'port': extra[1], 'pin': extra[2], 'mode': extra[3], 'pull': extra[4],
            'otype': extra[5], 'af': extra[6], 'speed': extra[7],
            'level': extra[8], 'odr': extra[9],
        }

    def gpio_read(self, port: int, pin: int) -> dict | None:
        """Read all live settings of a DGPIO/AGPIO/TEST pin via CMD_GPIO_DIAG."""
        return self._gpio_diag_request(struct.pack('<BBB', 0, port, pin))

    def gpio_configure(self, port: int, pin: int, mode: int, pull: int = 0,
                       otype: int = 0, af: int = 0, level: int = 0) -> dict | None:
        """Configure a DGPIO/AGPIO/TEST pin via CMD_GPIO_DIAG."""
        return self._gpio_diag_request(struct.pack('<BBBBBBBB', 1, port, pin,
            mode & 0xFF, pull & 0xFF, otype & 0xFF, af & 0xFF, 1 if level else 0))

    def gpio_diag_agpio(self, agpio_idx: int, value: int | None = None) -> int | None:
        """Read (value=None) or drive (push-pull, pull-down) an ISOMON AGPIO0..4 pin.

        Returns the pin's live input level (0/1) after the operation, or None on
        failure / out-of-range index.
        """
        if not (0 <= agpio_idx < len(ISOMON_AGPIO_PINS)):
            return None
        pin = ISOMON_AGPIO_PINS[agpio_idx]
        if value is None:
            info = self.gpio_read(ISOMON_AGPIO_PORT, pin)
        else:
            info = self.gpio_configure(ISOMON_AGPIO_PORT, pin, mode=1, pull=2, otype=0,
                                       af=0, level=1 if value else 0)
        return info['level'] if info else None

    def set_id(self, new_id:int):
        payload = struct.pack('<B', new_id)
        return self._send_cmd(13, payload)
    
    def register_receiver(self, addr:str, port:int):
        return self._send_cmd(2, socket.inet_aton(addr)+struct.pack('<H',port))
    
    def register_logger(self, addr:str, port:int):
        return self._send_cmd(2, socket.inet_aton(addr)+struct.pack('<HB',port, 1))

    def remove_receiver(self, addr:str, port:int):
        return self._send_cmd(3, socket.inet_aton(addr)+struct.pack('<H',port))
    
    def remove_logger(self, addr:str, port:int):
        return self._send_cmd(3, socket.inet_aton(addr)+struct.pack('<HB',port, 1))
    
    def start_sampling(self, n:int=0):
        return self._send_cmd(5, struct.pack('<I',n))
    
    def start_sampling_trigger(self, n:int=0):
        return self._send_cmd(6, struct.pack('<I',n))
    
    def stop_sampling(self):
        return self._send_cmd(7)
    
    def force_trigger(self):
        return self._send_cmd(9)
    
    def reset_counter(self):
        return self._send_cmd(10)

    def reset_fault_state(self, mask:int|None = None):
        payload = b'' if mask is None else struct.pack('<H', mask & 0xFFFF)
        return self._send_cmd(int(CMD.RESET_FAULT_STATE), payload)

    def get_digital_channels(self):
        """CMD_GET_DIGITAL_CHANNELS -> list of per-bit descriptors, or None.

        Each entry: {'label', 'flags', 'has_current', 'has_latched'}. The wire
        payload (after the 8-byte ACK header) is a digital_channels_packet_t:
        count(1) + reserved(3) + count x digital_channel_info_t(label[4], flags, reserved).
        """
        res = self._send_cmd_with_ack(int(CMD.GET_DIGITAL_CHANNELS))
        if res is None:
            self._logger.warning(f"Dev {self.ip} failed to get digital channels (no/invalid ACK).")
            return None
        _state, extra = res
        hdr = STRUCT.DIGITAL_CHANNELS_HEADER
        ch_struct = STRUCT.DIGITAL_CHANNEL
        if len(extra) < hdr.size:
            self._logger.warning(f"Dev {self.ip} digital channels reply too short ({len(extra)}).")
            return None
        count = extra[0]
        channels = []
        for i in range(count):
            off = hdr.size + i * ch_struct.size
            if off + ch_struct.size > len(extra):
                break
            label_raw, flags, _reserved = ch_struct.unpack_from(extra, off)
            label = label_raw.decode('ascii', errors='ignore').replace('\x00', '').strip()
            channels.append({
                'label': label or str(i),
                'flags': flags,
                'has_current': bool(flags & DIGITAL_CHANNEL_FLAG_CURRENT),
                'has_latched': bool(flags & DIGITAL_CHANNEL_FLAG_LATCHED),
            })
        self.digital_channels = channels
        return channels

    def _channel_calibration(self, channel_idx: int):
        info = getattr(self, 'info', None) or {}
        ch_infos = info.get('channels', [])
        if channel_idx < len(ch_infos):
            ch = ch_infos[channel_idx]
            gain = float(ch.get('gain', 1.0))
            offset = float(ch.get('offset', 0.0))
            # Unit is decoded to a str once in parse_id_packet.
            unit = str(ch.get('unit', '')).strip()
            return gain, offset, (unit or '-')
        return 1.0, 0.0, '-'

    def _build_analog_display_meta(self):
        self.analog_units = []
        self.analog_decimals = []
        self.analog_widths = []
        for ch_idx in range(self.channels):
            gain, offset, unit = self._channel_calibration(ch_idx)
            abs_gain = abs(gain)
            if not np.isfinite(abs_gain) or abs_gain <= 0:
                decimals = 3
            else:
                decimals = int(max(0, min(6, np.ceil(-np.log10(abs_gain)))))

            lo = -32768.0 * gain + offset
            hi = 32767.0 * gain + offset
            max_abs = max(abs(lo), abs(hi), abs(offset))
            if not np.isfinite(max_abs) or max_abs < 1.0:
                int_digits = 1
            else:
                int_digits = int(np.floor(np.log10(max_abs))) + 1
            sign_chars = 1 if (lo < 0 or hi < 0 or offset < 0) else 0
            width = sign_chars + int_digits + (1 + decimals if decimals > 0 else 0)

            self.analog_units.append(unit)
            self.analog_decimals.append(decimals)
            self.analog_widths.append(max(4, min(14, width)))

        if len(self.last_analog_values) != self.channels:
            self.last_analog_values = [0.0] * self.channels

    def _log_channel_calibration(self):
        parts = []
        for ch_idx in range(self.channels):
            gain, offset, unit = self._channel_calibration(ch_idx)
            decimals = self.analog_decimals[ch_idx] if ch_idx < len(self.analog_decimals) else 3
            width = self.analog_widths[ch_idx] if ch_idx < len(self.analog_widths) else 8
            parts.append(
                f'ch{ch_idx}: offset={offset:.6g}, gain={gain:.6g}, unit={unit}, fmt=width{width}/dec{decimals}'
            )
        if parts:
            self._logger.info(f'ID calibration {self.ip}: ' + '; '.join(parts))

    def _update_analog_values_from_raw_last(self, raw_last_values):
        vals = []
        for ch_idx in range(self.channels):
            gain, offset, _unit = self._channel_calibration(ch_idx)
            if ch_idx < len(raw_last_values):
                rv = raw_last_values[ch_idx]
                if rv is None:
                    if self.last_analog_valid and ch_idx < len(self.last_analog_values):
                        vals.append(float(self.last_analog_values[ch_idx]))
                        continue
                    raw_v = 0.0
                else:
                    raw_v = float(rv)
            elif self.last_analog_valid and ch_idx < len(self.last_analog_values):
                # Keep the previous value when the packet does not carry this channel.
                vals.append(float(self.last_analog_values[ch_idx]))
                continue
            else:
                raw_v = 0.0
            vals.append(raw_v * gain + offset)
        self.last_analog_values = vals
        self.last_analog_valid = True

    def _update_analog_values_from_data_packet(self, data: bytes):
        nsamp = self.channels * SAMPLES_PER_PACKET
        raw = np.frombuffer(data, dtype='<i2', count=nsamp, offset=12)
        if raw.size != nsamp:
            return
        raw = raw.reshape(self.channels, SAMPLES_PER_PACKET)
        self._update_analog_values_from_raw_last(raw[:, -1])

    def _update_fault_words_from_data_packet(self, data: bytes):
        off = 12 + 2 * self.channels * SAMPLES_PER_PACKET + self.channels
        off += self.channels % 2
        if off + 2 <= len(data):
            self.last_fault_state = struct.unpack('<H', data[off:off+2])[0]
            off += 2
        else:
            self.last_fault_state = 0
        if _uses_v5_packet_format(getattr(self, 'info', None)) and off + 2 <= len(data):
            self.last_fault_latched = struct.unpack('<H', data[off:off+2])[0]
        else:
            self.last_fault_latched = 0
        self.last_fault_valid = True

    def _update_live_values_from_data_packet(self, data: bytes):
        self._update_fault_words_from_data_packet(data)
        self._update_analog_values_from_data_packet(data)
        self.live_revision += 1

    def _update_live_values_from_result_packet(self, data: bytes):
        # CCU RESULT packets carry the combined fault-output bitmask in `value`
        # (offset 12); mirror it into the live fault state so the CCU's fault
        # indicators colour like the nodes' (the CCU never sends DATA packets, so
        # its live values would otherwise never update). No separate latched word
        # exists for the CCU's own outputs, so latched stays 0.
        val_off = 12
        if val_off + 2 > len(data):
            return
        self.last_fault_state = struct.unpack('<H', data[val_off:val_off+2])[0]
        self.last_fault_latched = 0
        self.last_fault_valid = True
        self.live_revision += 1

    def _update_live_values_from_wide_packet(self, data: bytes,
                                             records: List[dict] | None = None,
                                             agg_count: int | None = None,
                                             agpio_bits: int | None = None):
        """Update live values (analog + fault) from WIDE packet.

        Accepts either fully parsed `records`+`agg_count` (normal WIDE path) or
        raw `data` only (PTP waiting path where we avoid full buffer append).
        """
        if records is None or agg_count is None:
            if len(data) < STRUCT.WIDE_HEADER.size:
                return
            try:
                _, _, _, _, agg_count_h, records_per_channel, channel_mask, agpio_bits = \
                    STRUCT.WIDE_HEADER.unpack(data[:STRUCT.WIDE_HEADER.size])
            except struct.error:
                return

            if agg_count_h <= 0 or records_per_channel <= 0:
                return

            rec_bytes = wide_record_bytes(agg_count_h)
            rec_char = 'i' if rec_bytes == 4 else 'q'
            off = STRUCT.WIDE_HEADER.size
            last_rec = {}
            try:
                if channel_mask & WIDE_CH_POS:
                    pos_vals = struct.unpack_from(f'<{records_per_channel}{rec_char}', data, off)
                    last_rec['pos'] = pos_vals[-1]
                    off += records_per_channel * rec_bytes
                if channel_mask & WIDE_CH_NEG:
                    neg_vals = struct.unpack_from(f'<{records_per_channel}{rec_char}', data, off)
                    last_rec['neg'] = neg_vals[-1]
            except struct.error:
                return

            if not last_rec:
                return

            records = [last_rec]
            agg_count = agg_count_h

        if not records:
            return
        # Use the last record for live values with fixed channel slots:
        # POS -> ch0, NEG -> ch1 (if present).
        last_rec = records[-1]
        raw_last = [None] * self.channels
        if 'pos' in last_rec:
            raw_last[0] = last_rec['pos'] // agg_count if agg_count > 0 else 0
        if 'neg' in last_rec:
            neg_slot = 1 if self.channels > 1 else 0
            raw_last[neg_slot] = last_rec['neg'] // agg_count if agg_count > 0 else 0
        
        self._update_analog_values_from_raw_last(raw_last)
        # WIDE packets don't have explicit fault state; leave last_fault_state/latched unchanged
        if agpio_bits is not None:
            self.last_agpio_bits = int(agpio_bits) & 0x1F
            self.last_agpio_valid = True
        self.live_revision += 1
        
    def _update_live_values_from_iso_result_packet(self, data: bytes):
        iso = self._parse_iso_result_packet(data)
        if iso is None:
            return
        u_vals = {k: iso[k] for k in ISO_U_FIELDS}
        r_vals = {k: iso[k] for k in ISO_R_FIELDS}
        self.iso_live_values.update(u_vals)
        self.iso_live_values.update(r_vals)
        self.iso_live_valid = True
        self.last_fault_state = int(iso['fault_state'])
        self.last_fault_latched = int(iso['fault_latched'])
        self.last_fault_valid = True
        self.live_revision += 1

    def reset_device(self):
        return self._send_cmd(14, struct.pack('<B', 0xFE))
    
    def ptp_trigger(self, trigger_order:int|None = None, trigger_ptp_ns:int|None = None):
        if not ptp_mode.enabled or not ptp_mode.trigger_mode:
            return
        self.ptp_triggered = True
        self.trigger_sample_num = ptp_mode.trigger_sample_num
        streams = self.active_capture_streams()
        if STREAM_ISO_RESULT in streams:
            if trigger_ptp_ns is None:
                raise ValueError('ISO capture requires the trigger PTP timestamp.')
            self.iso_trigger_ptp_ns = int(trigger_ptp_ns)
            self.iso_capture_window_ns = (
                int(trigger_ptp_ns) - int(ptp_mode.pretrigger_ms) * 1_000_000,
                int(trigger_ptp_ns) + int(ptp_mode.posttrigger_ms) * 1_000_000)
        for stream_key in streams:
            if stream_key == STREAM_ISO_RESULT:
                self._flush_iso_input_ring()
                continue
            stream_trigger_order = trigger_order
            self.trigger_order_by_stream[stream_key] = stream_trigger_order
            if stream_trigger_order is not None:
                pre = int(self.pretrigger_packets_by_stream.get(stream_key, 0))
                flush_info = self.flush_input_packet_ring(stream_key, stream_trigger_order, pre)
                self.last_flush_info_by_stream[stream_key] = flush_info
                if flush_info is not None:
                    self._logger.info(
                        f"PTP flush dev {self.id}/{stream_key}: ring={flush_info['ring_len']}, "
                        f"pre_req={flush_info['pre_requested']}, pre_sel_u={flush_info['pre_selected_unique']}, "
                        f"pre_sel_pkt={flush_info['pre_selected_packets']}, "
                        f"trig_sel={flush_info['trigger_selected']}, post_sel={flush_info['post_selected']}, "
                        f"pre_first={flush_info['pre_first_order']}, pre_last={flush_info['pre_last_order']}, "
                        f"trigger_order={stream_trigger_order}"
                    )
                    if flush_info['pre_selected_unique'] < flush_info['pre_requested']:
                        self._logger.warning(
                            f"PTP pretrigger shortage dev {self.id}/{stream_key}: "
                            f"requested={flush_info['pre_requested']}, available={flush_info['pre_selected_unique']}"
                        )

    def trigger_sample_index(self, stream_key: str | None = None):
        """Linear sample index (in buffer.signal[0] units) of the trigger sample
        (t = 0), or None when no trigger reference is available. Derived from the
        packet order of the trigger packet, so it is independent of how many
        pre-/post-trigger packets were actually captured."""
        if stream_key is None:
            stream_key = self.active_capture_streams()[0] if self.active_capture_streams() else STREAM_DATA
        explicit_tsi = self.trigger_time_index_by_stream.get(stream_key)
        if explicit_tsi is not None:
            return int(explicit_tsi)
        if stream_key == STREAM_ISO_RESULT:
            # ISO uses absolute PTP timestamps, not the sample-index time base.
            return None
        trigger_order = self.trigger_order_by_stream.get(stream_key)
        first_order = self.first_order_by_stream.get(stream_key)
        if trigger_order is None or first_order is None:
            return None
        return _signed_u16_delta(trigger_order, first_order) * SAMPLES_PER_PACKET + self.trigger_sample_num

    def ptp_wait_trigger(self):
        # Do NOT clear the input ring here: arming only enables the hardware
        # trigger (cmd 20). The ring is a continuously rolling history of the last
        # PTP_TRIGGER_RING_PACKETS packets and must stay intact so the pre-trigger
        # window is filled from packets that arrived *before* arming, not only from
        # the (variable) interval between arming and the trigger event.
        return self._send_cmd(20)

    def ptp_reset(self, keep_ring: bool = False):
        self.capture_active = False
        self.capture_counters = {k: 0 for k in STREAM_KEYS}
        self.capture_limits = {k: 0 for k in STREAM_KEYS}
        self.capture_expected_by_stream = {k: 0 for k in STREAM_KEYS}
        self.ptp_triggered = False
        if not keep_ring:
            for ring in self.input_packet_rings.values():
                ring.clear()
        self.first_order_by_stream = {k: None for k in STREAM_KEYS}
        self.last_order_by_stream = {k: None for k in STREAM_KEYS}
        self.packet_index_by_stream = {k: 0 for k in STREAM_KEYS}
        self._iso_first_ptp_ns = None
        self.iso_trigger_ptp_ns = None
        self.iso_capture_window_ns = None
        self.iso_capture_done = False
        self.trigger_order_by_stream = {k: None for k in STREAM_KEYS}
        self.trigger_time_index_by_stream = {k: None for k in STREAM_KEYS}
        self.trigger_sample_num = 0
        self.pretrigger_packets_by_stream = {k: 0 for k in STREAM_KEYS}
    
    def begin_capture(self, per_stream_limits: dict[str, int], per_stream_pretrigger: dict[str, int], per_stream_expected: dict[str, int]):
        self.capture_active = True
        self.capture_limits = {k: int(per_stream_limits.get(k, 0)) for k in STREAM_KEYS}
        self.capture_expected_by_stream = {k: int(per_stream_expected.get(k, 0)) for k in STREAM_KEYS}
        self.pretrigger_packets_by_stream = {k: int(per_stream_pretrigger.get(k, 0)) for k in STREAM_KEYS}
        self.capture_counters = {k: 0 for k in STREAM_KEYS}
        self.first_order_by_stream = {k: None for k in STREAM_KEYS}
        self.last_order_by_stream = {k: None for k in STREAM_KEYS}
        self.packet_index_by_stream = {k: 0 for k in STREAM_KEYS}
        self.trigger_time_index_by_stream = {k: None for k in STREAM_KEYS}
        self._iso_first_ptp_ns = None
        self.iso_trigger_ptp_ns = None
        self.iso_capture_window_ns = None
        self.iso_capture_done = False

    def _iso_ring_packets(self):
        packets = []
        for pkt in list(self.input_packet_rings[STREAM_ISO_RESULT]):
            data = _verify_crc(pkt)
            iso = self._parse_iso_result_packet(data) if data not in (None, False) else None
            if iso is None:
                self._logger.warning(f'Dev {self.ip}: invalid ISO_RESULT packet in pretrigger ring.')
                continue
            packets.append((iso['ptp_ns_total'], pkt))
        packets.sort(key=lambda item: item[0])
        return packets

    def _flush_iso_input_ring(self):
        if self.iso_capture_window_ns is None:
            raise RuntimeError('ISO capture window has not been initialized.')
        packets = self._iso_ring_packets()
        self.input_packet_rings[STREAM_ISO_RESULT].clear()
        lower, upper = self.iso_capture_window_ns
        timestamps = np.asarray([timestamp for timestamp, _ in packets], dtype=np.int64)
        if not len(timestamps) or timestamps[0] >= lower:
            self._logger.warning(
                f'PTP pretrigger shortage dev {self.id}/iso_result: no packet before {lower} ns.')
        for _timestamp, pkt in packets[_timestamp_window_slice(timestamps, lower, upper)]:
            if self.iso_capture_done:
                break
            self.on_raw_packet(pkt)

    def iso_capture_rows(self, timestamps):
        """Return relative seconds and raw row indices, including boundary packets."""
        order = np.argsort(timestamps, kind='stable')
        sorted_times = timestamps[order]
        if self.iso_capture_window_ns is not None:
            lower, upper = self.iso_capture_window_ns
            order = order[_timestamp_window_slice(sorted_times, lower, upper)]
        origin = self.iso_trigger_ptp_ns
        if origin is None:
            origin = self._iso_first_ptp_ns
        if origin is None:
            if len(timestamps):
                raise RuntimeError('ISO data has no PTP time reference.')
            return np.empty(0), order
        # Subtract integer nanoseconds before converting: PTP epochs exceed float precision.
        return (timestamps[order] - int(origin)).astype(np.float64) * 1e-9, order
    
    def flush_input_packet_ring(self, stream_key: str, trigger_order:int, pretrigger_packets:int):
        """Replay buffered packets around the trigger from the input ring.

        Processes, in chronological order:
          * exactly ``pretrigger_packets`` packets immediately before the trigger,
          * the trigger packet itself (order == trigger_order), if it is already
            buffered (it may instead arrive live, just after the TRIGGER packet),
          * any packets that arrived just after the trigger but before this flush
            ran (so the pre/post boundary has no missing-packet gap).
        """
        ring = self.input_packet_rings[stream_key]
        ring_len = len(ring)
        pre = []   # (distance_back, pkt) for order <  trigger_order
        trig = []  # pkt for order == trigger_order
        post = []  # (distance_fwd, pkt) for order >  trigger_order
        for pkt in ring:
            order = self.header_struct.unpack(pkt[:4])[1]
            back = (trigger_order - order) & 0xFFFF
            if back == 0:
                trig.append(pkt)
            elif back < 0x8000:
                pre.append((back, pkt))
            else:
                post.append(((order - trigger_order) & 0xFFFF, pkt))
        ring.clear()
        pre.sort(key=lambda e: e[0])
        # Select pre-trigger window by UNIQUE order distances (ms-steps), then
        # include all packets that belong to those steps (e.g. split POS/NEG WIDE
        # packets with the same order).
        selected_backs = []
        selected_back_set = set()
        for back, _pkt in pre:
            if back in selected_back_set:
                continue
            selected_back_set.add(back)
            selected_backs.append(back)
            if len(selected_backs) >= int(pretrigger_packets):
                break
        pre = [(back, pkt) for back, pkt in pre if back in selected_back_set]
        # Chronological order (oldest first): larger 'back' means older packet.
        pre.sort(key=lambda e: e[0], reverse=True)
        post.sort(key=lambda e: e[0])      # chronological order
        ordered = [pkt for _, pkt in pre] + trig + [pkt for _, pkt in post]
        pre_orders = [self.header_struct.unpack(pkt[:4])[1] for _, pkt in pre]
        flush_info = {
            'ring_len': ring_len,
            'pre_requested': int(pretrigger_packets),
            'pre_selected_unique': int(len(selected_back_set)),
            'pre_selected_packets': int(len(pre)),
            'trigger_selected': int(len(trig)),
            'post_selected': int(len(post)),
            'pre_first_order': pre_orders[0] if pre_orders else None,
            'pre_last_order': pre_orders[-1] if pre_orders else None,
        }
        for buffered_pkt in ordered:
            if self._capture_limit_reached(stream_key):
                return flush_info
            self.on_raw_packet(buffered_pkt)
        return flush_info

    def set_clock_ctrl(self, clock_ctrl:int, save: bool = False):
        """According CLOCK_SETTINGS index."""
        param = clock_ctrl & 0xFF
        payload = struct.pack('<B', param) + struct.pack('<B', 0xAC if save else 0)
        return self._send_cmd(11, payload)
    
    def get_clock_config(self):
        pkt = self._send_cmd(15)
        if not pkt:
            self._logger.warning(f"Dev {self.ip} failed to get clock config.")
            return None
        if (l:=len(pkt)) < 10:
            self._logger.warning(f"Dev {self.ip} failed to get clock config - too short packet ({l}).")
            return None
        packet_type, error, cmd, active_config, stored_config = struct.unpack('<HHIBB', pkt[:10])
        if packet_type != self.PKT_TYPE_ACK:
            self._logger.warning(f"Dev {self.ip} failed to get clock config - unexpected packet type ({packet_type}).")
            return None
        if cmd != 15:
            self._logger.warning(f"Dev {self.ip} failed to get clock config - unexpected command ({cmd}).")
            return None
        if error != 0:
            self._logger.warning(f"Can not read stored clock config of {self.ip}, error code ({error}).")
        return (active_config, stored_config)

    def set_trigger_config(self, config_byte:int, holdoff_ns:int = 0, save: bool = False):
        """CMD_SET_TRIGGER_CONFIG: config byte + holdoff (ns). Optional 0xAC to persist."""
        payload = struct.pack('<BQ', config_byte & 0xFF, holdoff_ns & 0xFFFFFFFFFFFFFFFF)
        if save:
            payload += struct.pack('<B', 0xAC)
        return self._send_cmd(36, payload)

    def get_trigger_config(self):
        """CMD_GET_TRIGGER_CONFIG -> (config_byte, holdoff_ns) or None."""
        pkt = self._send_cmd(37)
        if not pkt:
            self._logger.warning(f"Dev {self.ip} failed to get trigger config.")
            return None
        if (l:=len(pkt)) < 17:
            self._logger.warning(f"Dev {self.ip} failed to get trigger config - too short packet ({l}).")
            return None
        packet_type, state, cmd, config_byte, holdoff_ns = struct.unpack('<HHIBQ', pkt[:17])
        if packet_type != self.PKT_TYPE_ACK:
            self._logger.warning(f"Dev {self.ip} failed to get trigger config - unexpected packet type ({packet_type}).")
            return None
        if cmd != 37:
            self._logger.warning(f"Dev {self.ip} failed to get trigger config - unexpected command ({cmd}).")
            return None
        return (config_byte, holdoff_ns)

    def _send_cmd_with_ack(self, code:int, payload:bytes=b'',
                           response_matcher: Callable[[bytes], bool] | None = None):
        """Send a command and return (state, extra_bytes) from the ACK, or None."""
        self.last_ack_error = None
        resp = self._send_cmd(code, payload, response_matcher=response_matcher)
        if resp is None:
            reason = f'Žádná odpověď do timeoutu {RECV_TIMEOUT_S:g} s.'
        elif len(resp) < 8:
            reason = f'Krátká ACK: přijato {len(resp)} B, minimum je 8 B.'
        else:
            packet_type, state, ack_cmd = struct.unpack('<HHI', resp[:8])
            if packet_type == self.PKT_TYPE_ACK and ack_cmd == code:
                return (state, resp[8:])
            reason = (
                f'Nesouhlasí ACK: packet_type={packet_type} (očekáváno {self.PKT_TYPE_ACK}), '
                f'cmd={ack_cmd} (očekáváno {code}), state=0x{state:04X}.')
        raw = resp[:64].hex(' ') if resp else '<žádná data>'
        self.last_ack_error = (
            f'{self.ip}:{self.cmd_port}, cmd={code}, request={payload.hex(" ")}: '
            f'{reason} RX[{len(resp) if resp is not None else 0} B]={raw}')
        self._logger.warning(self.last_ack_error)
        return None

    def system_startup_start(self, samples:int=0) -> bool:
        """CMD_STARTUP_CONTROL start (sub=1). samples=0 => infinite."""
        return self._send_cmd_with_ack(CMD_STARTUP_CONTROL, struct.pack('<BI', 1, samples)) is not None

    def system_startup_abort(self) -> bool:
        """CMD_STARTUP_CONTROL abort (sub=0)."""
        return self._send_cmd_with_ack(CMD_STARTUP_CONTROL, struct.pack('<B', 0)) is not None

    def system_stop(self) -> bool:
        """CMD_STOP_SYSTEM."""
        return self._send_cmd_with_ack(CMD_STOP_SYSTEM) is not None

    def get_system_state(self) -> dict | None:
        """CMD_GET_SYSTEM_STATE — CCU startup/gathering state."""
        res = self._send_cmd_with_ack(CMD_GET_SYSTEM_STATE)
        if res is None:
            return None
        _state, extra = res
        if len(extra) < 12:
            return None
        return {
            'gathering_state': struct.unpack_from('<H', extra, 0)[0],
            'startup_state':   extra[2],
            'startup_error':   extra[3],
            'freq_hz':         struct.unpack_from('<I', extra, 4)[0],
            'packets':         struct.unpack_from('<I', extra, 8)[0],
            'err_node':        extra[12] if len(extra) >= 13 else 0,
            'err_value':       struct.unpack_from('<I', extra, 14)[0] if len(extra) >= 18 else 0,
        }

    def get_receivers(self, receiver_type:int=RECEIVER_TYPE_DATA) -> dict | None:
        """CMD_GET_RECEIVERS — list registered receivers of the given type.

        Returns {'active': [(ip, port), ...], 'eeprom': (ip, port)|None} or None.
        Request payload mirrors the register layout: type byte at offset 6.
        """
        payload = b'\x00' * 6 + struct.pack('B', receiver_type)
        res = self._send_cmd_with_ack(CMD_GET_RECEIVERS, payload)
        if res is None:
            return None
        _state, extra = res
        if len(extra) < 8:
            return None
        ram_count = extra[0]
        eeprom_valid = extra[1]
        eeprom = None
        if eeprom_valid:
            eeprom = (socket.inet_ntoa(extra[2:6]), struct.unpack_from('<H', extra, 6)[0])
        active = []
        base = 8
        for i in range(min(ram_count, MAX_RECEIVERS)):
            off = base + i * 6
            if off + 6 > len(extra):
                break
            active.append((socket.inet_ntoa(extra[off:off+4]),
                           struct.unpack_from('<H', extra, off+4)[0]))
        return {'active': active, 'eeprom': eeprom}

    def get_acquisition_state(self) -> dict | None:
        """CMD_GET_ACQUISITION_STATE — per-device clock/PTP/packet state."""
        res = self._send_cmd_with_ack(CMD_GET_ACQUISITION_STATE)
        if res is None:
            return None
        _state, extra = res
        if len(extra) < 12:
            return None
        state_flags, ptp_locked, _reserved = struct.unpack_from('<HBB', extra, 0)
        freq_hz, packets = struct.unpack_from('<II', extra, 4)
        return {
            'state_flags':     state_flags,
            'ptp_sync_locked': bool(ptp_locked),
            'freq_hz':         freq_hz,
            'packets':         packets,
        }

    def _ptp_gate_packet(self, stream_key: str, pkt: bytes, order: int, live_update_cb=None) -> bool:
        """Return True when packet should be consumed for live/ring only (no buffer append)."""
        if not ptp_mode.enabled:
            return False

        active_streams = self.active_capture_streams()
        if stream_key not in active_streams and self.capture_active:
            if live_update_cb is not None:
                data = _verify_crc(pkt)
                if data not in (None, False):
                    live_update_cb(data)
            return True

        if not self.capture_active:
            if ptp_mode.immediate_trigger and ptp_mode.waiting_for_trigger:
                data = _verify_crc(pkt)
                if data in (None, False) or len(data) < 12:
                    self._logger.warning(f'Dev {self.ip}: invalid packet cannot start PTP capture.')
                    return True
                seconds, nanoseconds = struct.unpack_from('<II', data, 4)
                trigger_ptp_ns = seconds * 1_000_000_000 + nanoseconds
                if stream_key == STREAM_DATA:
                    trigger_ptp_ns -= (SAMPLES_PER_PACKET - 1) * NS_PER_SAMPLE
                elif stream_key == STREAM_WIDE:
                    if len(data) < STRUCT.WIDE_HEADER.size:
                        self._logger.warning(f'Dev {self.ip}: invalid WIDE header cannot start PTP capture.')
                        return True
                    header = STRUCT.WIDE_HEADER.unpack_from(data)
                    agg_count, records_per_channel = header[4:6]
                    if agg_count <= 0 or records_per_channel <= 0:
                        self._logger.warning(f'Dev {self.ip}: empty WIDE window cannot start PTP capture.')
                        return True
                    trigger_ptp_ns -= (records_per_channel - 1) * agg_count * NS_PER_SAMPLE
                ptp_mode.trigger_sample_num = 0
                ptp_mode.immediate_trigger = False
                ptp_mode.fire_trigger(order, trigger_ptp_ns=trigger_ptp_ns)
                return False
            self.input_packet_rings[stream_key].append(bytes(pkt))
            if live_update_cb is not None:
                data = _verify_crc(pkt)
                if data not in (None, False):
                    live_update_cb(data)
            return True

        if self._capture_limit_reached(stream_key):
            if live_update_cb is not None:
                data = _verify_crc(pkt)
                if data not in (None, False):
                    live_update_cb(data)
            return True
        return False

    def on_raw_packet(self, pkt:bytes):
        typ, order = self.header_struct.unpack(pkt[:4])
        # Any inbound packet refreshes the firewall pinhole for the data/log port.
        self.last_recv_time = time.monotonic()
        match typ:
            case self.PKT_TYPE_ACK:
                self.last_ack_time = time.monotonic()
                if not self.silent_ping:
                    self._logger.info(f"Dev {self.ip} received ACK on DATA socket.")
                return
            case self.PKT_TYPE_DATA:
                self.last_data_time = time.monotonic()
                if self._ptp_gate_packet(STREAM_DATA, pkt, order, self._update_live_values_from_data_packet):
                    return

                data = _verify_crc(pkt)
                if data is None:
                    self._logger.warning(f"Dev {self.ip} returned too short DATA packet.")
                    self._logger.info(f"Dev {self.ip} received corrupted DATA packet.")
                    return
                elif data is False:
                    self._logger.warning(f"Dev {self.ip} returned DATA packet with incorrect CRC.")
                    return
                #print(f"[DBG] Dev {self.id} dataPacket {order} length {len(pkt)}")
                # off 4 = uint32 ptp_seconds
                # off 8 = uint32 ptp_nanoseconds
                ptp_seconds, ptp_nanoseconds = struct.unpack('<II', data[4:12])
                off = 12 # off 12 = data
                order_state = self._track_order(STREAM_DATA, order)
                if order_state <= 0:
                    return
                self._capture_accept_packet(STREAM_DATA)
                rel_order = self.packet_index_by_stream[STREAM_DATA]
                base = rel_order*SAMPLES_PER_PACKET
                t = (base + _DATA_SAMPLE_INDEX).tolist()
                # The packet PTP timestamp marks the last sample in the window; earlier
                # samples are NS_PER_SAMPLE older each.
                ptp_last_ns = ptp_seconds*1_000_000_000 + ptp_nanoseconds
                ptp = (ptp_last_ns - _DATA_PTP_BACK_STEPS).tolist()
                # Vectorised int16 sample extraction for all channels at once.
                nsamp = self.channels*SAMPLES_PER_PACKET
                samples = np.frombuffer(data, dtype='<i2', count=nsamp, offset=off).reshape(self.channels, SAMPLES_PER_PACKET).tolist()
                off += 2*nsamp
                errs = list(data[off:off+self.channels])
                self._update_live_values_from_data_packet(data)
                self.loop.call_soon_threadsafe(self.buffer.extend, t, samples, errs, ptp)
                return (STREAM_DATA, order)
            case self.PKT_TYPE_TRIGGER:
                _, packet_num, sample_num, ptp_seconds, ptp_nanoseconds = TRIGGER_PACKET_STRUCT.unpack(pkt[:TRIGGER_PACKET_STRUCT.size])
                if self.manager is not None and self.manager.trigger_signal is not None:
                    self.manager.trigger_signal.emit(self.ip)
                ptp_mode.trigger_sample_num = sample_num
                ptp_mode.fire_trigger(
                    order, trigger_ptp_ns=ptp_seconds * 1_000_000_000 + ptp_nanoseconds)
                self._logger.info(f'PTP trigger received on {self.id} in packet {order} and sample {sample_num}, sent at {ptp_seconds}.{ptp_nanoseconds:09d} s.')
                return
            case self.PKT_TYPE_LOG:
                log_msg = pkt[4:].decode('utf-8').strip()
                self._logger.info(f"Dev {self.ip} log[{order}]: {log_msg}")
                return
            case self.PKT_TYPE_RESULT:
                self.last_data_time = time.monotonic()
                if self._ptp_gate_packet(STREAM_RESULT, pkt, order, self._update_live_values_from_result_packet):
                    return

                data = _verify_crc(pkt)
                if data is None:
                    self._logger.warning(f"Dev {self.ip} returned too short RESULT packet.")
                    return
                elif data is False:
                    self._logger.warning(f"Dev {self.ip} returned RESULT packet with incorrect CRC.")
                    return
                order_state = self._track_order(STREAM_RESULT, order)
                if order_state <= 0:
                    return
                self._capture_accept_packet(STREAM_RESULT)
                rel_order = self.packet_index_by_stream[STREAM_RESULT]
                t = [rel_order]
                # result_packet_t header: packet_type, packet_num, ptp_seconds,
                # ptp_nanoseconds, value (the PTP time mirrors the node DATA packet's
                # first sample of this window).
                ptp_seconds, ptp_nanoseconds = struct.unpack('<II', data[4:12])
                ptp = [ptp_seconds*1_000_000_000 + ptp_nanoseconds]
                val_off = 12
                result_code = struct.unpack('<H', data[val_off:val_off+2])[0]
                samples = []

                for bit_idx in range(self.result_channels):
                    bit_vals = (result_code >> bit_idx) & 1
                    samples.append([bit_vals])

                # result_packet_t layout after value, derived from the shared
                # constants GATHERING_DEVICES and ACQUISITION_CHANNELS. FW v5+
                # inserts fault_latched[GATHERING_DEVICES] after fault_state.
                fs_off = val_off + 2
                fl_off = fs_off + GATHERING_DEVICES * 2
                if _uses_v5_packet_format(getattr(self, 'info', None)):
                    pe_off = fl_off + GATHERING_DEVICES * 2
                    fault_latched = struct.unpack(f'<{GATHERING_DEVICES}H', data[fl_off:pe_off])
                else:
                    pe_off = fl_off
                    fault_latched = (0,) * GATHERING_DEVICES
                cem_off = pe_off + GATHERING_DEVICES * ACQUISITION_CHANNELS
                fault_state = struct.unpack(f'<{GATHERING_DEVICES}H', data[fs_off:fl_off])
                parity_errors = tuple(data[pe_off:cem_off])
                crc_error_mask = data[cem_off] if cem_off < len(data) else 0
                # Map packet parity counters to displayed result channels.
                errs = list(parity_errors[:self.result_channels])
                if len(errs) < self.result_channels:
                    errs.extend([0] * (self.result_channels - len(errs)))

                self._update_live_values_from_result_packet(data)
                self.loop.call_soon_threadsafe(self.buffer.extend_result, t, samples, errs,
                                               ptp, fault_state, fault_latched, parity_errors, crc_error_mask)
                #self._logger.info(f"Dev {self.ip} packetNumber[{order}]: result {result_code}")
                return (STREAM_RESULT, order)
            case self.PKT_TYPE_WIDE:
                self.last_data_time = time.monotonic()
                if self._ptp_gate_packet(STREAM_WIDE, pkt, order, self._update_live_values_from_wide_packet):
                    return

                data = _verify_crc(pkt)
                if data is None:
                    self._logger.warning(f"Dev {self.ip} returned too short WIDE packet.")
                    return
                elif data is False:
                    self._logger.warning(f"Dev {self.ip} returned WIDE packet with incorrect CRC.")
                    return

                # Parse WIDE_HEADER
                try:
                    pkt_type, pkt_num, ptp_seconds, ptp_nanoseconds, agg_count, records_per_channel, channel_mask, agpio_bits = \
                        STRUCT.WIDE_HEADER.unpack(data[:STRUCT.WIDE_HEADER.size])
                except struct.error:
                    self._logger.warning(f"Dev {self.ip} returned WIDE packet with invalid header.")
                    return

                self.wide_channel_mask = int(channel_mask)
                self._refresh_isomon_ring_sizes()

                if agg_count == 0:
                    self._logger.warning(f"Dev {self.ip} returned WIDE packet with agg_count=0.")
                    return

                # Determine record width
                record_bytes = wide_record_bytes(agg_count)
                record_format = '<i' if record_bytes == 4 else '<q'  # int32 or int64

                # Parse records per channel
                off = STRUCT.WIDE_HEADER.size
                num_channels = 0
                if channel_mask & WIDE_CH_POS:
                    num_channels += 1
                if channel_mask & WIDE_CH_NEG:
                    num_channels += 1

                if num_channels == 0:
                    self._logger.warning(f"Dev {self.ip} returned WIDE packet with no channels.")
                    return

                records = []  # List of dicts: {pos_sum, neg_sum}
                try:
                    # Parse POS channel records if present
                    pos_records = []
                    if channel_mask & WIDE_CH_POS:
                        rec_format = f'<{records_per_channel}{record_format[1]}'  # e.g., '<19i' or '<19q'
                        pos_records = list(struct.unpack_from(rec_format, data, off))
                        off += records_per_channel * record_bytes

                    # Parse NEG channel records if present
                    neg_records = []
                    if channel_mask & WIDE_CH_NEG:
                        rec_format = f'<{records_per_channel}{record_format[1]}'
                        neg_records = list(struct.unpack_from(rec_format, data, off))
                        off += records_per_channel * record_bytes

                    # Combine records: each record is (pos_sum, neg_sum)
                    for i in range(records_per_channel):
                        rec = {}
                        if channel_mask & WIDE_CH_POS:
                            rec['pos'] = pos_records[i]
                        if channel_mask & WIDE_CH_NEG:
                            rec['neg'] = neg_records[i]
                        records.append(rec)

                    # Parse parity errors and fault state (skip them for now)
                    off += num_channels * 4  # parity errors
                    off += 4  # fault_state + fault_latched combined

                except struct.error:
                    self._logger.warning(f"Dev {self.ip} returned WIDE packet with invalid payload.")
                    return

                order_state = self._track_order(STREAM_WIDE, order)
                if order_state < 0:
                    return
                if order_state > 0:
                    self._capture_accept_packet(STREAM_WIDE)

                # Build time indices and samples (averaged: sum/agg_count)
                rel_order = self.packet_index_by_stream[STREAM_WIDE]
                ptp_last_ns = ptp_seconds * 1_000_000_000 + ptp_nanoseconds
                ptp_list = []
                time_list = []
                samples_list = [[] for _ in range(self.channels)]
                wide_sums_list = []
                wide_present_list = []
                agg_counts_list = []
                agpio_bits_list = []

                for i, rec in enumerate(records):
                    # WIDE records are aggregated over agg_count base samples, so
                    # their sample-domain spacing is agg_count (not 1).
                    sample_idx = rel_order * SAMPLES_PER_PACKET + i * agg_count
                    time_list.append(sample_idx)
                    # PTP timestamp: each record represents an interval; place it at record end
                    ptp_list.append(ptp_last_ns - (records_per_channel - i - 1) * agg_count * NS_PER_SAMPLE)
                    
                    # Build averaged samples (sum / agg_count). Channels not present
                    # in this packet keep 0 in storage and are filtered at plot time
                    # using explicit wide_present metadata.
                    samples_row = [0] * self.channels
                    wide_sum_row = [0] * self.channels
                    present_row = [False] * self.channels
                    if channel_mask & WIDE_CH_POS:
                        pos_avg = int(rec['pos'] // agg_count) if agg_count > 0 else 0
                        if self.channels > 0:
                            samples_row[0] = pos_avg
                            wide_sum_row[0] = int(rec['pos'])
                            present_row[0] = True
                    if channel_mask & WIDE_CH_NEG:
                        neg_avg = int(rec['neg'] // agg_count) if agg_count > 0 else 0
                        neg_slot = 1 if self.channels > 1 else 0
                        samples_row[neg_slot] = neg_avg
                        wide_sum_row[neg_slot] = int(rec['neg'])
                        present_row[neg_slot] = True
                    
                    for ch in range(self.channels):
                        samples_list[ch].append(samples_row[ch])
                    
                    wide_sums_list.append(tuple(wide_sum_row[:self.channels]))
                    wide_present_list.append(tuple(present_row[:self.channels]))
                    agg_counts_list.append(agg_count)
                    agpio_bits_list.append(agpio_bits)

                self._update_live_values_from_wide_packet(data, records, agg_count, agpio_bits)
                self.loop.call_soon_threadsafe(self.buffer.extend_wide, time_list, samples_list, ptp_list,
                                               wide_sums_list, wide_present_list, agg_counts_list, agpio_bits_list)
                return (STREAM_WIDE, order)
            case self.PKT_TYPE_ISO_RESULT:
                self.last_data_time = time.monotonic()
                if self._ptp_gate_packet(STREAM_ISO_RESULT, pkt, order, self._update_live_values_from_iso_result_packet):
                    return
                data = _verify_crc(pkt)
                if data is None:
                    self._logger.warning(f"Dev {self.ip} returned too short ISO_RESULT packet.")
                    return
                elif data is False:
                    self._logger.warning(f"Dev {self.ip} returned ISO_RESULT packet with incorrect CRC.")
                    return

                iso = self._parse_iso_result_packet(data)
                if iso is None:
                    self._logger.warning(f"Dev {self.ip} returned malformed ISO_RESULT packet.")
                    return

                order_state = self._track_order(STREAM_ISO_RESULT, order)
                if order_state <= 0:
                    return
                ptp_total = iso['ptp_ns_total']
                if self.iso_capture_window_ns is not None:
                    self.iso_capture_done = ptp_total > self.iso_capture_window_ns[1]
                self._capture_accept_packet(STREAM_ISO_RESULT)
                if self._iso_first_ptp_ns is None:
                    self._iso_first_ptp_ns = ptp_total
                t_idx = int(round((ptp_total - self._iso_first_ptp_ns) / NS_PER_SAMPLE))
                u_vals = {k: iso[k] for k in ISO_U_FIELDS}
                r_vals = {k: iso[k] for k in ISO_R_FIELDS}
                self._update_live_values_from_iso_result_packet(data)

                self.loop.call_soon_threadsafe(
                    self.buffer.extend_iso_result,
                    t_idx,
                    ptp_total,
                    u_vals,
                    r_vals,
                    int(iso['fault_state']),
                    int(iso['fault_latched']),
                )
                return (STREAM_ISO_RESULT, order)
            case self.PKT_TYPE_ID:
                self._logger.info(f"Dev {self.ip} ID packet received on data socket.")
                self._parse_id(pkt)
                return
            case _:
                if (self.role == 'isomon' or self.is_isomon) and typ not in self._unknown_pkt_types_logged:
                    self._unknown_pkt_types_logged.add(int(typ))
                    self._logger.warning(
                        f"Dev {self.ip} unhandled packet type on data socket: type={int(typ)}, order={int(order)}, len={len(pkt)}"
                    )
                return

# Manager of multiple devices
class DeviceManager:
    MAX_DEVICES = 6
    def __init__(self, data_port:int = DEFAULT_DATA_PORT, socket_backend: str = DEFAULT_SOCKET_BACKEND,
                 data_rcvbuf: int = DATA_SOCKET_RCVBUF_BYTES):
        self._logger = logging.getLogger(__class__.__name__ if logger.application_logger is None else f'{logger.application_logger}.{__class__.__name__}')
        self.data_port = data_port
        self.socket_backend = socket_backend
        self.data_rcvbuf = data_rcvbuf
        self.devices: Dict[str,Device] = {}
        self.loop = None
        self.data_socket = None
        self.dispatch_task = None
        self.loop_thread = None
        self.trigger_signal = None  # GUI pyqtSignal(str ip), emitted when a trigger packet arrives
        self.cmd_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.cmd_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.cmd_sock.settimeout(RECV_TIMEOUT_S)
        self.cmd_sock.connect(('192.168.137.255', DEFAULT_CMD_PORT))

    def broadcast(self, method:str, *args, **kwargs):
        for dev in self.devices.values():
            getattr(dev, method)(*args, **kwargs)

    def attach_loop(self, loop):
        self.loop = loop
        self.data_socket = AsyncSocket(loop, self.data_port, 'data', backend=self.socket_backend,
                                       rcvbuf=self.data_rcvbuf)

    def set_loop_thread(self, loop_thread):
        self.loop_thread = loop_thread
    
    def _send_cmd_broadcast(self, code:int, payload:bytes=b'', expect:bool=True, socket_ = None):
        pkt = struct.pack('<I', code) + payload
        if socket_ is None:
            self.cmd_sock.send(pkt)
        else:
            socket_.sendto(pkt, (self.ip, self.cmd_port))
        if not expect:
            return None
        try:
            return (socket_ or self.cmd_sock).recv(2048)
        except socket.timeout:
            return None

    def clear(self):
        for dev in self.devices.values():
            try:
                dev.cmd_sock.close()
            except Exception:
                pass
        self.devices.clear()
    
    def clear_data_queue(self):
        if self.loop and self.data_socket:
            self.loop.call_soon_threadsafe(self.data_socket.clear_queue)

    def flush_input_buffers(self):
        def clear_rings():
            packet_count = 0
            for dev in self.devices.values():
                for ring in dev.input_packet_rings.values():
                    packet_count += len(ring)
                    ring.clear()
            self._logger.info(
                f'Flush buffers: cleared {packet_count} input packets '
                f'across {len(self.devices)} devices; measurement data preserved.')

        # Serialize with packet dispatch without resetting the capture state.
        if self.loop is not None:
            self.loop.call_soon_threadsafe(clear_rings)
        else:
            clear_rings()

    def set_trigger_signal(self, signal):
        """Register the GUI signal (pyqtSignal(str)) emitted with the source IP on trigger."""
        self.trigger_signal = signal

    def add_device(self, ip:str, cmd_port:int = DEFAULT_CMD_PORT):
        if len(self.devices) >= self.MAX_DEVICES or ip in self.devices:
            return
        self.devices[ip] = Device(ip, cmd_port, self.data_port, self.loop, manager=self)

    def ping_all(self):
        return {ip: dev.ping() for ip,dev in self.devices.items()}
    
    def penetrate_firewall(self, silent = True):
        self.broadcast("ping", self.data_socket, silent)

    def get_all_ids(self):
        return {ip: dev.get_id() for ip,dev in self.devices.items()}
    
    def register_all(self, addr:str, port:int, exclude_ips=None):
        exclude = set(exclude_ips or ())
        for ip, dev in self.devices.items():
            if ip in exclude:
                continue
            dev.register_receiver(addr, port)

    def remove_all(self, addr:str, port:int):
        for dev in self.devices.values(): dev.remove_receiver(addr, port)

    def register_logger_all(self, addr:str, port:int):
        for dev in self.devices.values(): dev.register_logger(addr, port)

    def remove_logger_all(self, addr:str, port:int):
        for dev in self.devices.values(): dev.remove_logger(addr, port)

    def get_clock_config_all(self):
        return {ip: dev.get_clock_config() for ip, dev in self.devices.items()}

    def get_trigger_config_all(self):
        return {ip: dev.get_trigger_config() for ip, dev in self.devices.items()}

    def get_digital_channels_all(self):
        return {ip: dev.get_digital_channels() for ip, dev in self.devices.items()}

    def reset_counter(self):
        return self._send_cmd_broadcast(10)      

    def reset_fault_state(self, ip:str|None = None, mask:int|None = None):
        dev = self.devices.get(ip) if ip is not None else self.ccu_device()
        return dev.reset_fault_state(mask=mask) if dev is not None else None

    def force_trigger(self):
        #for dev in self.devices.values(): dev.force_trigger()
        self.devices[next(iter(self.devices))].force_trigger()

    def ptp_trigger(self, trigger_order:int|None = None, trigger_ptp_ns:int|None = None):
        # The trigger packet (order == trigger_order) is the first post-trigger
        # packet; it is replayed from the input ring or arrives live and counts
        # against samples_awaited. The capture is bounded by a packet COUNT, so any
        # stray packet that consumes a slot without landing in the window (a UDP-
        # reordered pre-trigger packet arriving after the trigger, a duplicate, or a
        # bad-CRC packet) would truncate the tail. Capture a margin of extra packets
        # so the full window (incl. the last packet trigger_order+samples_awaited) is
        # always stored; the plot/CSV trim back to exactly samples_awaited.
        extra = max(0, int(TRIGGER_CAPTURE_MARGIN_PACKETS))
        for dev in self.devices.values():
            active_streams = dev.active_capture_streams()
            limits: Dict[str, int] = {k: 0 for k in STREAM_KEYS}
            pre_packets: Dict[str, int] = {k: 0 for k in STREAM_KEYS}
            expected_packets: Dict[str, int] = {k: 0 for k in STREAM_KEYS}
            for stream_key in active_streams:
                if stream_key == STREAM_ISO_RESULT:
                    continue
                rate_hz = dev.stream_rate(stream_key)
                pre_n = _packets_from_ms_ceil(ptp_mode.pretrigger_ms, rate_hz)
                post_n = _packets_from_ms_ceil(ptp_mode.posttrigger_ms, rate_hz)
                pre_packets[stream_key] = pre_n
                exp_n = pre_n + post_n
                expected_packets[stream_key] = exp_n
                limits[stream_key] = pre_n + post_n + extra
            dev.begin_capture(limits, pre_packets, expected_packets)
            dev.ptp_trigger(trigger_order, trigger_ptp_ns=trigger_ptp_ns)
    
    def ptp_wait_trigger(self):
        #for dev in self.devices.values(): dev.ptp_wait_trigger()
        self.devices[next(iter(self.devices))].ptp_wait_trigger()
    
    def ptp_reset(self, keep_ring: bool = False):
        for dev in self.devices.values(): dev.ptp_reset(keep_ring=keep_ring)
    
    def begin_capture_all(self, n: int):
        for dev in self.devices.values():
            limits = {k: 0 for k in STREAM_KEYS}
            pre_packets = {k: 0 for k in STREAM_KEYS}
            expected_packets = {k: 0 for k in STREAM_KEYS}
            for stream_key in dev.active_capture_streams():
                limits[stream_key] = int(n)
                expected_packets[stream_key] = int(n)
            dev.begin_capture(limits, pre_packets, expected_packets)

    def ccu_device(self):
        """Return the CCU device (CCU_DEVICE_INDEX) or None if not applied yet."""
        devs = list(self.devices.values())
        if 0 <= CCU_DEVICE_INDEX < len(devs):
            return devs[CCU_DEVICE_INDEX]
        return None

    def dispatch_loop(self, signal):
        async def run():
            try:
                while True:
                    pkt, (ip, _) = await self.data_socket.queue.get()
                    dev = self.devices.get(ip)
                    if not dev:
                        continue
                    
                    try:
                        order = dev.on_raw_packet(pkt)
                    except Exception as e:
                        self._logger.exception(f'Packet dispatch failed from {ip}: {e}')
                        continue

                    if order is not None:
                        if isinstance(order, tuple) and len(order) == 2:
                            stream_key, stream_order = order
                        else:
                            stream_key, stream_order = STREAM_DATA, int(order)
                        signal.emit(ip, int(stream_order), str(stream_key))
            except asyncio.CancelledError:
                return
        self.dispatch_task = self.loop.create_task(run())

    async def _shutdown_async(self, drain_timeout: float = DATA_SOCKET_DRAIN_TIMEOUT_S):
        if self.data_socket is not None:
            await self.data_socket.stop_receiver()

        deadline = time.monotonic() + max(0.0, drain_timeout)
        while self.data_socket is not None and not self.data_socket.queue.empty() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)

        if self.dispatch_task and not self.dispatch_task.done():
            self.dispatch_task.cancel()
            await asyncio.gather(self.dispatch_task, return_exceptions=True)
        self.dispatch_task = None

        if self.data_socket is not None:
            await self.data_socket.aclose()
            self.data_socket = None

        for dev in self.devices.values():
            try:
                dev.cmd_sock.close()
            except Exception:
                pass

    def shutdown(self, drain_timeout: float = DATA_SOCKET_DRAIN_TIMEOUT_S):
        if self.loop is not None and self.loop.is_running():
            try:
                fut = asyncio.run_coroutine_threadsafe(self._shutdown_async(drain_timeout), self.loop)
                fut.result(timeout=5)
            except Exception as e:
                self._logger.warning(f'Event loop shutdown warning: {e}')

            try:
                self.loop.call_soon_threadsafe(self.loop.stop)
            except Exception:
                pass

            if self.loop_thread and self.loop_thread.is_alive() and self.loop_thread is not threading.current_thread():
                self.loop_thread.join(timeout=5)

        else:
            for dev in self.devices.values():
                try:
                    dev.cmd_sock.close()
                except Exception:
                    pass

            if self.data_socket is not None and self.data_socket.sock is not None:
                try:
                    self.data_socket.sock.close()
                except Exception:
                    pass
                self.data_socket = None

        self.loop = None
        self.devices.clear()

# Main GUI application
class RemoteControlBridge(QObject):
    """Marshal HTTP requests onto the Qt GUI thread and return their results."""

    request = pyqtSignal(object)

    def __init__(self, handler, parent=None):
        super().__init__(parent)
        self._handler = handler
        self.request.connect(self._execute, Qt.QueuedConnection)

    def dispatch(self, operation, arguments):
        future = Future()
        self.request.emit((operation, arguments, future))
        try:
            return future.result(timeout=60)
        except FutureTimeoutError as exc:
            future.cancel()
            raise TimeoutError('Timed out waiting for the SCADA GUI thread') from exc

    def _execute(self, request):
        operation, arguments, future = request
        if not future.set_running_or_notify_cancel():
            return
        try:
            future.set_result(self._handler(operation, arguments))
        except Exception as exc:
            future.set_exception(exc)


class DeviceSettingsDialog(QDialog):
    """Modeless editor for one device's calibration and algorithm parameters."""

    closed = pyqtSignal(str)
    _job_succeeded = pyqtSignal(object)
    _job_failed = pyqtSignal(object)

    def __init__(self, device: Device, device_label: str, parent=None):
        super().__init__(parent)
        self.device = device
        self.device_label = device_label
        self._logger = logging.getLogger(
            f'{__name__}.DeviceSettingsDialog')
        self._source = 'effective'
        self._dirty = False
        self._loading = False
        self._busy = False
        self._loaded = False
        self._notice = ''
        self._calibration: dict | None = None
        self._device_type: str | None = None
        self._sections: dict[str, dict] = {}
        self._section_specs = []
        self._field_widgets: dict[str, dict[str, list[QWidget]]] = {}
        self._channel_widgets: list[tuple[QLineEdit, QDoubleSpinBox, QDoubleSpinBox]] = []
        self._isomon_resistor_widgets: dict[str, QDoubleSpinBox] = {}

        self.setWindowTitle(f'{device_label} — {device.ip} — Settings')
        self.setWindowModality(Qt.NonModal)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.resize(760, 720)
        self._job_succeeded.connect(self._finish_job_success)
        self._job_failed.connect(self._finish_job_failure)
        self._operation_buttons: list[QPushButton] = []

        root = QVBoxLayout(self)
        self.status_label = QLabel('Načítání efektivních hodnot…')
        self.status_label.setObjectName('settings_value_status')
        root.addWidget(self.status_label)
        self.calibration_info_label = QLabel('Kalibrace zatím nebyla načtena.')
        self.calibration_info_label.setObjectName('settings_calibration_info')
        root.addWidget(self.calibration_info_label)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self._scroll_area = scroll
        content = QWidget()
        self.content_layout = QVBoxLayout(content)
        self.calibration_group = QWidget()
        self.calibration_layout = QVBoxLayout(self.calibration_group)
        self.content_layout.addWidget(self.calibration_group)
        self.algorithms_group = QWidget()
        self.algorithms_layout = QVBoxLayout(self.algorithms_group)
        self.content_layout.addWidget(self.algorithms_group)
        self.content_layout.addStretch(1)
        scroll.setWidget(content)
        root.addWidget(scroll, 1)

        controls = QHBoxLayout()
        for label, slot, name in (
            ('Read effective', lambda: self._read_values('effective'), 'read_effective'),
            ('Read stored', lambda: self._read_values('stored'), 'read_stored'),
            ('Write', self._write_values, 'write_settings'),
            ('Save', self._save_values, 'save_settings'),
            ('Write and save', self._write_and_save, 'write_and_save_settings'),
        ):
            button = QPushButton(label)
            button.setObjectName(name)
            button.clicked.connect(slot)
            controls.addWidget(button)
            self._operation_buttons.append(button)
        root.addLayout(controls)
        file_controls = QHBoxLayout()
        self.import_button = QPushButton('Import…')
        self.import_button.setObjectName('import_settings')
        self.import_button.clicked.connect(self._import_values)
        file_controls.addWidget(self.import_button)
        self._operation_buttons.append(self.import_button)
        self.export_button = QPushButton('Export…')
        self.export_button.setObjectName('export_settings')
        self.export_button.clicked.connect(self._export_values)
        file_controls.addWidget(self.export_button)
        self._operation_buttons.append(self.export_button)
        file_controls.addStretch(1)
        root.addLayout(file_controls)

        self._update_action_availability()
        QTimer.singleShot(0, lambda: self._read_values('effective', initial=True))

    def _supports_calibration(self) -> bool:
        return self.device.role in ('node', 'isomon') or self.device.is_isomon

    def _update_action_availability(self):
        for index, button in enumerate(self._operation_buttons):
            button.setEnabled(
                not self._busy and (index < 2 or self._loaded))
        self._scroll_area.setEnabled(not self._busy)

    def _set_status(self):
        if not self._loaded:
            self.status_label.setText('Hodnoty zařízení zatím nebyly načteny.')
            return
        source_name = 'efektivní (RAM)' if self._source == 'effective' else 'uložené (flash)'
        dirty_text = ' — změny zatím nebyly zapsány' if self._dirty else ''
        notice_text = f' — {self._notice}' if self._notice else ''
        self.status_label.setText(
            f'Zobrazené hodnoty: {source_name}{dirty_text}{notice_text}')

    def _mark_dirty(self, *_args):
        if not self._loading:
            self._dirty = True
            self._set_status()

    def _confirm_replace(self, action: str) -> bool:
        if not self._dirty:
            return True
        reply = QMessageBox.question(
            self, 'Nezapsané změny',
            f'{action} nahradí hodnoty změněné v tomto okně, které ještě nebyly zapsány do zařízení. Pokračovat?',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        return reply == QMessageBox.Yes

    def _start_job(self, action: str, operation, on_success):
        if self._busy:
            return
        self._busy = True
        self._notice = ''
        self.status_label.setText(f'{action}…')
        self._update_action_availability()

        def run():
            try:
                self._job_succeeded.emit((on_success, operation()))
            except Exception as exc:
                self._job_failed.emit(exc)

        threading.Thread(
            target=run, name=f'settings-{self.device.ip}', daemon=True).start()

    def _finish_job(self):
        self._busy = False
        self._update_action_availability()

    def _finish_job_success(self, result):
        self._finish_job()
        callback, value = result
        try:
            callback(value)
        except Exception as exc:
            self._logger.exception('Failed to update settings window after device operation')
            QMessageBox.critical(self, 'Chyba nastavení zařízení', str(exc))

    def _finish_job_failure(self, exc):
        self._finish_job()
        self._logger.error(
            'Device settings operation failed for %s: %s',
            self.device.ip, exc,
            exc_info=(type(exc), exc, exc.__traceback__))
        self._set_status()
        QMessageBox.critical(self, 'Operace konfigurace selhala', str(exc))

    def _read_snapshot(self, source: str) -> tuple[dict | None, str, list, dict]:
        calibration = None
        if self._supports_calibration():
            calibration = self.device.get_calibration(source=0 if source == 'effective' else 1)
            if calibration is None:
                raise RuntimeError('Kalibraci kanálů se nepodařilo načíst.')

        header = self.device.get_alg_config_section(0xFF)
        if header is None:
            raise RuntimeError('Nepodařilo se načíst hlavičku konfigurace algoritmů.')
        device_type = fdds_alg_config.device_for_tag(int(header.get('tag', 0)))
        if device_type is None:
            raise RuntimeError(f'Neznámý typ konfigurace algoritmů (tag 0x{int(header.get("tag", 0)):04X}).')
        sections = fdds_alg_config.sections_for_device(device_type)
        values = {}
        for section in sections:
            if source == 'effective':
                response = self.device.get_alg_config_section(section.id)
            else:
                response = self.device.get_alg_config_saved_section(section.id)
                if response is not None and not response.get('valid', False):
                    raise RuntimeError(f'Uložená sekce {section.name} není k dispozici.')
            if response is None:
                raise RuntimeError(f'Sekci {section.name} se nepodařilo načíst.')
            body = response.get('body', b'')
            if len(body) < section.size:
                raise RuntimeError(
                    f'Sekce {section.name} má neplatnou délku ({len(body)} B; očekáváno {section.size} B).')
            values[section.name] = section.unpack(body)
        if calibration is not None and (self.device.role == 'isomon' or self.device.is_isomon):
            if not calibration.get('isomon_resistors'):
                algorithm_resistors = values.get('isomon_iso', {})
                resistor_names = ('r3', 'r4', 'r5', 'r6', 'r7', 'r8')
                if all(name in algorithm_resistors for name in resistor_names):
                    calibration['isomon_resistors'] = {
                        name: float(algorithm_resistors[name])
                        for name in resistor_names
                    }
                else:
                    raise RuntimeError(
                        'Kalibrační rezistory ISOMON R3–R8 nejsou v odpovědi zařízení ani v konfiguraci algoritmu.')
        return calibration, device_type, sections, values

    def _read_values(self, source: str, initial: bool = False):
        if not initial and not self._confirm_replace(
                'Načtení konfigurace'):
            return
        self._start_job(
            'Načítání hodnot',
            lambda: self._read_snapshot(source),
            lambda result: self._read_complete(source, result))

    def _read_complete(self, source: str, result):
        calibration, device_type, sections, values = result
        self._calibration = calibration
        self._device_type = device_type
        self._section_specs = sections
        self._sections = values
        self._source = source
        self._dirty = False
        self._loaded = True
        self._notice = ''
        self._build_editor()
        self._update_action_availability()
        self._set_status()

    def _clear_layout(self, layout):
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            child_layout = item.layout()
            if widget is not None:
                widget.deleteLater()
            elif child_layout is not None:
                self._clear_layout(child_layout)

    def _number_widget(self, value, fmt: str) -> QWidget:
        if fmt == 'f':
            widget = QLineEdit(format(float(value), '.9g'))
            widget.setMaximumWidth(150)
            widget.textChanged.connect(self._mark_dirty)
            return widget
        if fmt == 'I':
            widget = QDoubleSpinBox()
            widget.setRange(0, 4294967295)
            widget.setDecimals(0)
            widget.setSingleStep(1)
        else:
            widget = QSpinBox()
            widget.setRange(0, 255 if fmt == 'B' else 65535)
        widget.setValue(int(value))
        widget.valueChanged.connect(self._mark_dirty)
        return widget

    def _build_editor(self):
        self._loading = True
        self._clear_layout(self.calibration_layout)
        self._clear_layout(self.algorithms_layout)
        self._channel_widgets.clear()
        self._isomon_resistor_widgets.clear()
        self._field_widgets.clear()

        calibration_title = QLabel('Kalibrace kanálů')
        calibration_title.setStyleSheet('font-weight: bold')
        self.calibration_layout.addWidget(calibration_title)
        if not self._supports_calibration():
            self.calibration_layout.addWidget(QLabel(
                'Firmware neposkytuje tomuto typu zařízení rozhraní pro čtení/zápis kalibrace kanálů.'))
            self.calibration_info_label.setText('Informace o kalibraci nejsou pro tento typ zařízení dostupné.')
        else:
            cal_info = (self._calibration or {}).get('calibration_info')
            if cal_info:
                timestamp = int(cal_info.get('time', 0))
                date_text = 'neuvedeno'
                if timestamp:
                    try:
                        date_text = datetime.fromtimestamp(timestamp).strftime('%Y-%m-%d %H:%M:%S')
                    except (OverflowError, OSError, ValueError):
                        date_text = str(timestamp)
                self.calibration_info_label.setText(
                    f"Kalibrace ID: {cal_info.get('id', '—')} | Datum: {date_text}")
            else:
                self.calibration_info_label.setText('Informace o verzi/datu kalibrace nejsou k dispozici.')
            grid = QGridLayout()
            for column, title in enumerate(('Kanál', 'Offset', 'Gain', 'Jednotka')):
                grid.addWidget(QLabel(title), 0, column)
            for index, channel in enumerate((self._calibration or {}).get('channels', [])):
                unit = QLineEdit(str(channel.get('unit', '')))
                unit.setMaxLength(3)
                offset = QDoubleSpinBox()
                offset.setRange(-1e30, 1e30)
                offset.setDecimals(9)
                offset.setValue(float(channel.get('offset', 0.0)))
                gain = QDoubleSpinBox()
                gain.setRange(-1e30, 1e30)
                gain.setDecimals(9)
                gain.setValue(float(channel.get('gain', 1.0)))
                for widget in (unit, offset, gain):
                    if isinstance(widget, QLineEdit):
                        widget.textChanged.connect(self._mark_dirty)
                    else:
                        widget.valueChanged.connect(self._mark_dirty)
                grid.addWidget(QLabel(str(index)), index + 1, 0)
                grid.addWidget(offset, index + 1, 1)
                grid.addWidget(gain, index + 1, 2)
                grid.addWidget(unit, index + 1, 3)
                self._channel_widgets.append((unit, offset, gain))
            self.calibration_layout.addLayout(grid)
            if self.device.role == 'isomon' or self.device.is_isomon:
                resistor_values = (self._calibration or {}).get('isomon_resistors') or {}
                resistor_group = QWidget()
                resistor_layout = QFormLayout(resistor_group)
                resistor_layout.addRow(QLabel('<b>Kalibrace rezistorů ISOMON [Ω]</b>'))
                for name in ('r3', 'r4', 'r5', 'r6', 'r7', 'r8'):
                    editor = QDoubleSpinBox()
                    editor.setObjectName(f'isomon_calibration_{name}')
                    editor.setRange(0.000001, 1e30)
                    editor.setDecimals(6)
                    if name in resistor_values:
                        editor.setValue(float(resistor_values[name]))
                    editor.valueChanged.connect(self._mark_dirty)
                    resistor_layout.addRow(name.upper(), editor)
                    self._isomon_resistor_widgets[name] = editor
                self.calibration_layout.addWidget(resistor_group)

        for section in self._section_specs:
            group = QWidget()
            group_layout = QFormLayout(group)
            group_layout.addRow(QLabel(f'<b>{section.name}</b>'))
            self._field_widgets[section.name] = {}
            for field_spec in section.fields:
                name, count, *rest = field_spec
                fmt = rest[0] if rest else 'f'
                raw = self._sections[section.name][name]
                values = raw if count != 1 else [raw]
                if section.name == 'isomon_iso' and name == 'invalid_resistance_mode':
                    editor = QComboBox()
                    editor.setObjectName('isomon_invalid_resistance_mode')
                    for label, mode in (
                            ('Zero (0)', ISOMON_INVALID_RESISTANCE_ZERO),
                            ('NaN', ISOMON_INVALID_RESISTANCE_NAN),
                            ('Raw (NaN / +Inf / -Inf)', ISOMON_INVALID_RESISTANCE_RAW)):
                        editor.addItem(label, mode)
                    index = editor.findData(raw)
                    if index < 0:
                        raise ValueError(f'Neznámý režim neplatných odporů ISOMON: {raw}.')
                    editor.setCurrentIndex(index)
                    editor.setToolTip(
                        'Hodnota posílaná firmwarem při neplatném výpočtu odporu. '
                        'Raw zachovává i NaN a kladné/záporné nekonečno.')
                    editor.currentIndexChanged.connect(self._mark_dirty)
                    editors = [editor]
                else:
                    editors = [self._number_widget(value, fmt) for value in values]
                self._field_widgets[section.name][name] = editors
                row = QHBoxLayout()
                for editor in editors:
                    row.addWidget(editor)
                row.addStretch(1)
                group_layout.addRow(name, row)
            self.algorithms_layout.addWidget(group)
        self._loading = False

    def _collect_values(self) -> tuple[dict | None, dict]:
        calibration = None
        if self._supports_calibration():
            channels = []
            for unit, offset, gain in self._channel_widgets:
                channels.append({
                    'unit': unit.text(),
                    'offset': offset.value(),
                    'gain': gain.value(),
                })
            calibration = {
                'channels': channels,
                'calibration_info': (self._calibration or {}).get('calibration_info'),
            }
            if self._isomon_resistor_widgets:
                calibration['isomon_resistors'] = {
                    name: editor.value()
                    for name, editor in self._isomon_resistor_widgets.items()
                }
                if any(
                        not math.isfinite(value) or value <= 0
                        for value in calibration['isomon_resistors'].values()):
                    raise ValueError('Hodnoty rezistorové kalibrace ISOMON musí být konečné a kladné.')
        sections = {}
        for section in self._section_specs:
            fields = {}
            for name, count, *rest in section.fields:
                fmt = rest[0] if rest else 'f'
                editors = self._field_widgets[section.name][name]
                values = []
                for editor in editors:
                    if isinstance(editor, QComboBox):
                        value = editor.currentData()
                    elif fmt == 'f':
                        try:
                            value = float(editor.text())
                        except ValueError as exc:
                            raise ValueError(
                                f'Neplatná číselná hodnota v {section.name}.{name}.') from exc
                    else:
                        value = int(editor.value())
                    values.append(value)
                fields[name] = values[0] if count == 1 else values
            sections[section.name] = fields
        return calibration, sections

    def _send_values(self, calibration, sections, save: bool) -> bool:
        if calibration is not None:
            result = self.device.set_calibration(
                calibration['channels'],
                save=save,
                calibration_info=calibration.get('calibration_info'),
                isomon_resistors=calibration.get('isomon_resistors'))
            if result is not True:
                raise RuntimeError('Zařízení nepotvrdilo zápis kalibrace.')
        for section in self._section_specs:
            result = self.device.set_alg_config_section(
                section.id, section.pack(sections[section.name]), save=False)
            if result is None or not result.get('applied', False):
                raise RuntimeError(
                    f'Zápis sekce {section.name} selhal; některé předchozí hodnoty již mohou být změněny.')
        if save:
            result = self.device.save_alg_config()
            if result is not True:
                raise RuntimeError(
                    'Konfigurace algoritmů byla zapsána do RAM, ale uložení do flash selhalo.')
        return True

    def _write_values(self):
        try:
            calibration, sections = self._collect_values()
        except Exception as exc:
            QMessageBox.critical(self, 'Neplatné hodnoty konfigurace', str(exc))
            return
        self._start_job(
            'Zápis do zařízení',
            lambda: self._send_values(calibration, sections, save=False),
            self._write_complete)

    def _write_and_save(self):
        try:
            calibration, sections = self._collect_values()
        except Exception as exc:
            QMessageBox.critical(self, 'Neplatné hodnoty konfigurace', str(exc))
            return
        self._start_job(
            'Zápis a ukládání do zařízení',
            lambda: self._send_values(calibration, sections, save=True),
            self._write_and_save_complete)

    def _write_complete(self, _result):
        self._dirty = False
        self._source = 'effective'
        self._notice = 'zapsáno do RAM'
        self._set_status()

    def _write_and_save_complete(self, _result):
        self._dirty = False
        self._source = 'effective'
        self._notice = 'zapsáno do RAM a uloženo do flash'
        self._set_status()

    def _save_values(self):
        if not self._confirm_replace('Uložení aktivních hodnot'):
            return
        self._start_job(
            'Ukládání hodnot zařízení',
            self._save_active_values,
            self._save_complete)

    def _save_active_values(self):
        if self._supports_calibration():
            calibration = self.device.get_calibration(source=0)
            if calibration is None:
                raise RuntimeError('Aktivní kalibraci se nepodařilo načíst pro uložení.')
            if self.device.set_calibration(
                    calibration['channels'], save=True,
                    calibration_info=calibration.get('calibration_info'),
                    isomon_resistors=calibration.get('isomon_resistors')) is not True:
                raise RuntimeError('Uložení kalibrace selhalo.')
        result = self.device.save_alg_config()
        if result is not True:
            raise RuntimeError('Uložení konfigurace algoritmů selhalo.')
        return self._read_snapshot('stored')

    def _save_complete(self, result):
        self._read_complete('stored', result)
        self._notice = 'aktivní hodnoty uloženy do flash'
        self._set_status()

    def _export_values(self):
        try:
            calibration, sections = self._collect_values()
            path, _ = QFileDialog.getSaveFileName(
                self, 'Export konfigurace zařízení',
                f'{self.device.ip.replace(".", "_")}_settings.json',
                'JSON Files (*.json)')
            if not path:
                return
            payload = {
                'format': 'fdds_scada_device_settings_v1',
                'device': {
                    'label': self.device_label,
                    'ip': self.device.ip,
                    'type': self._device_type,
                },
                'calibration': calibration,
                'alg_config': {
                    'device': self._device_type,
                    'sections': sections,
                },
            }
            with open(path, 'w', encoding='utf-8') as output:
                json.dump(payload, output, indent=2, ensure_ascii=False, allow_nan=True)
                output.write('\n')
        except Exception as exc:
            self._logger.exception('Failed to export settings for %s', self.device.ip)
            QMessageBox.critical(self, 'Export konfigurace selhal', str(exc))

    def _import_values(self):
        if not self._confirm_replace('Import konfigurace'):
            return
        path, _ = QFileDialog.getOpenFileName(
            self, 'Import konfigurace zařízení', '', 'JSON Files (*.json)')
        if not path:
            return
        try:
            with open(path, 'r', encoding='utf-8') as source_file:
                payload = json.load(source_file)
            if not isinstance(payload, dict):
                raise ValueError('Soubor neobsahuje platný JSON objekt konfigurace.')
            payload_format = payload.get('format')
            if payload_format == 'fdds_scada_device_settings_v1':
                device_payload = payload
            elif payload_format == 'fdds_scada_calibration_alg_config_v1':
                devices = payload.get('devices')
                if not isinstance(devices, list) or not devices:
                    raise ValueError('Soubor Save calibration neobsahuje seznam zařízení.')
                matching_devices = [
                    item for item in devices
                    if isinstance(item, dict) and item.get('ip') == self.device.ip
                ]
                if matching_devices:
                    device_payload = matching_devices[0]
                elif len(devices) == 1 and isinstance(devices[0], dict):
                    device_payload = devices[0]
                else:
                    raise ValueError(
                        f'Soubor obsahuje více zařízení a žádné neodpovídá IP {self.device.ip}.')
            else:
                raise ValueError('Soubor nemá podporovaný formát konfigurace zařízení.')
            alg_config = device_payload.get('alg_config', {})
            if not isinstance(alg_config, dict):
                raise ValueError('Soubor neobsahuje platnou konfiguraci algoritmů.')
            if alg_config.get('device') != self._device_type:
                raise ValueError('Konfigurace algoritmů v souboru neodpovídá typu tohoto zařízení.')
            sections = alg_config.get('sections')
            if not isinstance(sections, dict):
                raise ValueError('Soubor neobsahuje platné sekce algoritmů.')
            imported = {}
            for section in self._section_specs:
                values = sections.get(section.name)
                if not isinstance(values, dict):
                    raise ValueError(f'V souboru chybí sekce {section.name}.')
                values = dict(values)
                if section.name == 'isomon_iso':
                    if 'invalid_resistance_mode' not in values:
                        reserved = values.get('reserved')
                        if not isinstance(reserved, list) or len(reserved) != 3:
                            raise ValueError('Starší konfigurace ISOMON nemá platná rezervovaná pole.')
                        values['invalid_resistance_mode'] = ISOMON_INVALID_RESISTANCE_ZERO
                        values['reserved'] = reserved[1:]
                        self._logger.info(
                            'Importing legacy ISOMON config with invalid resistance mode Zero.')
                    if values['invalid_resistance_mode'] not in (
                            ISOMON_INVALID_RESISTANCE_ZERO, ISOMON_INVALID_RESISTANCE_NAN,
                            ISOMON_INVALID_RESISTANCE_RAW):
                        raise ValueError('Neplatný režim neplatných odporů ISOMON v souboru.')
                section.pack(values)
                imported[section.name] = values
            calibration = device_payload.get('calibration')
            if self._supports_calibration():
                if isinstance(calibration, list):
                    calibration = {'channels': calibration, 'calibration_info': None}
                if not isinstance(calibration, dict) or not isinstance(calibration.get('channels'), list):
                    raise ValueError('Soubor neobsahuje platnou kalibraci kanálů.')
                if len(calibration['channels']) != len(self._channel_widgets):
                    raise ValueError('Počet kanálů v souboru neodpovídá zařízení.')
                for index, channel in enumerate(calibration['channels']):
                    if not isinstance(channel, dict) or not all(
                            key in channel for key in ('unit', 'offset', 'gain')):
                        raise ValueError(f'Kalibrace kanálu {index} v souboru není platná.')
                if self.device.role == 'isomon' or self.device.is_isomon:
                    resistor_names = ('r3', 'r4', 'r5', 'r6', 'r7', 'r8')
                    resistor_values = calibration.get('isomon_resistors')
                    if not isinstance(resistor_values, dict):
                        resistor_values = {
                            name: imported['isomon_iso'][name]
                            for name in resistor_names
                            if name in imported.get('isomon_iso', {})
                        }
                    if len(resistor_values) != len(resistor_names):
                        current_resistors = (self._calibration or {}).get('isomon_resistors', {})
                        if all(name in current_resistors for name in resistor_names):
                            resistor_values = current_resistors
                        else:
                            raise ValueError('Soubor neobsahuje kalibraci rezistorů ISOMON R3–R8.')
                    try:
                        resistor_values = {
                            name: float(resistor_values[name])
                            for name in resistor_names
                        }
                    except (TypeError, ValueError, KeyError) as exc:
                        raise ValueError('Kalibrace rezistorů ISOMON v souboru není platná.') from exc
                    if any(not math.isfinite(value) or value <= 0
                           for value in resistor_values.values()):
                        raise ValueError('Kalibrační rezistory ISOMON musí být konečné a kladné.')
                    calibration['isomon_resistors'] = resistor_values

            self._loading = True
            self._sections = imported
            if calibration is not None:
                self._calibration = calibration
            self._build_editor()
            self._loading = False
            self._loaded = True
            self._dirty = True
            self._notice = 'importované hodnoty nebyly zapsány do zařízení'
            self._update_action_availability()
            self._set_status()
        except Exception as exc:
            self._loading = False
            self._logger.exception('Failed to import settings for %s', self.device.ip)
            QMessageBox.critical(self, 'Import konfigurace selhal', str(exc))

    def closeEvent(self, event):
        if self._busy:
            QMessageBox.warning(
                self, 'Probíhá operace',
                'Před zavřením okna počkejte na dokončení komunikace se zařízením.')
            event.ignore()
            return
        if self._dirty and QMessageBox.question(
                self, 'Nezapsané změny',
                'V okně jsou změny, které nebyly zapsány do zařízení. Přesto okno zavřít?',
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            event.ignore()
            return
        self.closed.emit(self.device.ip)
        super().closeEvent(event)


class Plotter(QWidget):
    # emits (ip, packet_order, stream_key)
    data_ready = pyqtSignal(str, int, str)
    log_signal = pyqtSignal(str)
    # emits (ip) when a trigger packet arrives from the given device
    trigger_received = pyqtSignal(str)

    Colors = [
        pg.mkColor(255,   0,   0), # red
        pg.mkColor(  0, 255,   0), # green
        pg.mkColor(  0,   0, 255), # blue
        pg.mkColor(255, 255,   0), # yellow
        pg.mkColor(  0, 255, 255), # azure
        pg.mkColor(255,   0, 255), # pink
        pg.mkColor(  0, 192, 192), # tyrkys
        pg.mkColor(128,   0, 255), # violet
        pg.mkColor(128, 255,   0), # limet
        pg.mkColor(  0, 255, 128), # light green
        pg.mkColor(  0, 128, 255), # light green
        pg.mkColor(255, 128,   0), # orenge
        pg.mkColor(255, 215,   0), # gold
        pg.mkColor(169,  82,  45), # brown
        pg.mkColor(255, 255, 255), # white
        pg.mkColor(192, 192, 192), # grey
        pg.mkColor(255, 255, 224), # ivory
        pg.mkColor(255, 200, 124), # light orange
        pg.mkColor(255, 128, 192), # light orange
        pg.mkColor(255, 102, 102), # salmon
        pg.mkColor(204, 153, 255), # light violet
        pg.mkColor(204, 102, 255), # lila
        pg.mkColor(102, 102, 255), # blue-violet
        pg.mkColor(  0, 128, 128), # blue-green
        pg.mkColor(128, 128,   0), # olive
        pg.mkColor(  0, 128,  64), # dark green
        pg.mkColor(  0, 128, 192), # dark tyrkys
        pg.mkColor(255, 102,   0), # dark orange
        pg.mkColor(128,   0,  32), # bordo
        pg.mkColor( 70, 130, 180), # steel blue
        pg.mkColor(210, 180, 140), # light bworn
        pg.mkColor(107, 142,  35)  # green olive
    ]

    def __init__(self, manager:DeviceManager):
        self._logger = logging.getLogger(__class__.__name__ if logger.application_logger is None else f'{logger.application_logger}.{__class__.__name__}')
        self._logger.debug("Plotter GUI start")
        super().__init__()
        self.manager = manager
        self.default_cmd_port = DEFAULT_CMD_PORT
        self.last_order: Dict[Tuple[str, str], int] = {}
        self.expected_samples = 0
        self.expected_by_stream: Dict[Tuple[str, str], int] = {}
        self.sampling_indicator_button = None
        self._sampling_start_pending = False
        self._sampling_wait_for_pretrigger = False
        self._sampling_phase_armed = False
        self._sampling_posttrigger_ms = 0
        ptp_mode.device_manager = manager

        self.setWindowTitle(APPLICATION_TITLE)
        self.resize(1400, 800)

        root = QVBoxLayout(self)
        root.setSizeConstraint(QLayout.SetNoConstraint)
        cfg = QGridLayout()
        cfg.setColumnMinimumWidth(7, 700)
        cfg.setColumnStretch(7, 1)
        root.addLayout(cfg)
        address_field_width = 200

        self.device_labels: List[QLabel] = []
        self.device_edits: List[QLineEdit] = []
        self.device_checks: List[QCheckBox] = []
        self.leader_buttons = QButtonGroup(self)
        self.leader_buttons.setExclusive(True)
        self.device_clock_settings: List[QComboBox] = []
        self.device_trigger_settings: List[QComboBox] = []
        self.device_trigger_holdoff: List[QSpinBox] = []
        self.device_settings_buttons: List[QPushButton] = []
        self._settings_dialogs: Dict[str, DeviceSettingsDialog] = {}
        self.device_fault_indicator_layouts: List[QHBoxLayout] = []
        self.device_fault_indicators: List[List[QPushButton]] = []
        self.device_analog_value_layouts: List[QHBoxLayout] = []
        self.device_analog_value_labels: List[List[QLabel]] = []
        self._isomon_live_row: int | None = None

        for i in range(DeviceManager.MAX_DEVICES):
            lb = QLabel(DEVICE_LABELS[i] if i < len(DEVICE_LABELS) else f'Device {i}')
            lb.setObjectName(f'device_{i}_label')
            cfg.addWidget(lb, i, 0)
            self.device_labels.append(lb)

            chk = QCheckBox('Enable')
            chk.setObjectName(f'device_{i}_enabled')
            chk.setChecked(True)
            cfg.addWidget(chk, i, 1)
            self.device_checks.append(chk)
            le = QLineEdit()
            le.setObjectName(f'device_{i}_address')
            le.setPlaceholderText('ip:port')
            le.setFixedWidth(address_field_width)
            if i == 0:
                le.textChanged.connect(self._update_defaults)
            cfg.addWidget(le, i, 2)
            self.device_edits.append(le)
            rb = QRadioButton('Leader')
            rb.setObjectName(f'device_{i}_leader')
            cfg.addWidget(rb, i, 3)
            self.leader_buttons.addButton(rb, i)

            cb_clock_settings = QComboBox()
            cb_clock_settings.setObjectName(f'device_{i}_clock')
            cb_clock_settings.addItems(CLOCK_SETTINGS)
            cb_clock_settings.setCurrentIndex(0)
            cb_clock_settings.currentTextChanged.connect(lambda text, row=i: self._update_clock_settings(row, CLOCK_SETTINGS.index(text)))
            cfg.addWidget(cb_clock_settings, i, 4)
            self.device_clock_settings.append(cb_clock_settings)

            trig_box = QHBoxLayout()
            cb_trigger = QComboBox()
            cb_trigger.setObjectName(f'device_{i}_trigger')
            cb_trigger.addItems(TRIGGER_SETTINGS)
            cb_trigger.setCurrentIndex(0)
            cb_trigger.currentIndexChanged.connect(lambda _idx, row=i: self._update_trigger_settings(row))
            trig_box.addWidget(cb_trigger)
            self.device_trigger_settings.append(cb_trigger)
            sb_holdoff = QSpinBox()
            sb_holdoff.setObjectName(f'device_{i}_trigger_holdoff_us')
            sb_holdoff.setRange(0, 1_000_000_000)
            sb_holdoff.setSuffix(' us')
            sb_holdoff.setValue(0)
            sb_holdoff.editingFinished.connect(lambda row=i: self._update_trigger_settings(row))
            trig_box.addWidget(sb_holdoff)
            self.device_trigger_holdoff.append(sb_holdoff)
            cfg.addLayout(trig_box, i, 5)

            settings_btn = QPushButton('Settings')
            settings_btn.setObjectName(f'device_{i}_settings')
            settings_btn.clicked.connect(
                lambda _checked=False, row=i: self._open_device_settings(row))
            self.device_settings_buttons.append(settings_btn)

            fault_box = QHBoxLayout()
            fault_box.setContentsMargins(0, 0, 0, 0)
            fault_box.setSpacing(4)
            fault_widget = QWidget()
            fault_widget.setLayout(fault_box)
            fault_widget.setToolTip('Digital fault outputs')
            self.device_fault_indicator_layouts.append(fault_box)
            self.device_fault_indicators.append([])

            analog_box = QHBoxLayout()
            analog_box.setContentsMargins(0, 0, 0, 0)
            analog_box.setSpacing(10)
            analog_widget = QWidget()
            analog_widget.setLayout(analog_box)
            analog_widget.setToolTip('Live analog values')
            settings_widget = QWidget()
            settings_layout = QHBoxLayout(settings_widget)
            settings_layout.setContentsMargins(0, 0, 0, 0)
            settings_layout.setSpacing(4)
            settings_layout.addWidget(settings_btn)
            settings_layout.addWidget(fault_widget)
            cfg.addWidget(settings_widget, i, 6, alignment=Qt.AlignLeft | Qt.AlignVCenter)
            if i == ISOMON_DEVICE_INDEX:
                analog_widget.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
                cfg.addWidget(analog_widget, i, 7, 1, 3)
            else:
                cfg.addWidget(analog_widget, i, 7, alignment=Qt.AlignLeft | Qt.AlignVCenter)
            self.device_analog_value_layouts.append(analog_box)
            self.device_analog_value_labels.append([])

        self.leader_buttons.buttonClicked[int].connect(self._leader_changed)

        cfg.addWidget(QLabel('Remote Control'), 0, 8)
        self.remote_control_enabled = QCheckBox('Enabled')
        self.remote_control_enabled.setObjectName('remote_control_enabled')
        self.remote_control_enabled.setChecked(REMOTE_CONTROL_ENABLED)
        cfg.addWidget(self.remote_control_enabled, 0, 9)
        cfg.addWidget(QLabel('Web addr:port'), 1, 8)
        self.remote_control_addr = QLineEdit(REMOTE_CONTROL_ADDR_PORT)
        self.remote_control_addr.setObjectName('remote_control_addr_port')
        self.remote_control_addr.setPlaceholderText('127.0.0.1:8765')
        self.remote_control_addr.setEnabled(not REMOTE_CONTROL_ENABLED)
        self.remote_control_addr.setFixedWidth(address_field_width)
        cfg.addWidget(self.remote_control_addr, 1, 9)
        cfg.addWidget(QLabel('Token'), 2, 8)
        self.remote_control_token = QLineEdit(REMOTE_CONTROL_TOKEN)
        self.remote_control_token.setObjectName('remote_control_token')
        self.remote_control_token.setMaxLength(1024)
        self.remote_control_token.setToolTip('Bearer token for HTTP API authentication; changes apply when editing is finished.')
        self.remote_control_token.setFixedWidth(address_field_width)
        cfg.addWidget(self.remote_control_token, 2, 9, 1, 3)

        cfg.addWidget(QLabel('Receiver addr:port'), 3, 8)
        self.receiver_edit = QLineEdit(f'0.0.0.0:{DEFAULT_DATA_PORT}')
        self.receiver_edit.setObjectName('receiver_addr_port')
        self.receiver_edit.setFixedWidth(address_field_width)
        cfg.addWidget(self.receiver_edit, 3, 9)

        cfg.addWidget(QLabel('Measurement number'), 4, 8)
        self.measurement_number_edit = QLineEdit(f'0')
        self.measurement_number_edit.setObjectName('measurement_number')
        self.measurement_number_edit.setFixedWidth(address_field_width)
        cfg.addWidget(self.measurement_number_edit, 4, 9)

        self.apply_btn = QPushButton('Apply Device List')
        self.apply_btn.setObjectName('apply_device_list')
        cfg.addWidget(self.apply_btn, DeviceManager.MAX_DEVICES, 2)
        self.apply_btn.clicked.connect(self._apply_devices)

        #self.get_clock_config_btn = QPushButton('Get clock config')
        #cfg.addWidget(self.get_clock_config_btn, DeviceManager.MAX_DEVICES, 4)
        #self.get_clock_config_btn.clicked.connect(self._get_clock_config)

        self.save_clock_config_btn = QPushButton('Save clock config')
        self.save_clock_config_btn.setObjectName('save_clock_config')
        cfg.addWidget(self.save_clock_config_btn, DeviceManager.MAX_DEVICES, 4)
        self.save_clock_config_btn.clicked.connect(self._save_clock_config)

        self.save_trigger_config_btn = QPushButton('Save trigger config')
        self.save_trigger_config_btn.setObjectName('save_trigger_config')
        cfg.addWidget(self.save_trigger_config_btn, DeviceManager.MAX_DEVICES, 5)
        self.save_trigger_config_btn.clicked.connect(self._save_trigger_config)

        self.isomon_debug_chk = QCheckBox('Debug')
        self.isomon_debug_chk.setObjectName('isomon_debug_visible')
        self.isomon_debug_chk.setToolTip('Show ISOMON HW debug controls (algorithm enable + AGPIO0..4)')
        cfg.addWidget(self.isomon_debug_chk, DeviceManager.MAX_DEVICES, 6)
        self.isomon_debug_chk.toggled.connect(self._toggle_isomon_debug_panel)

        # ISOMON HW debug panel: 3 columns x 2 rows -- col1=algorithm enable/AGPIO0,
        # col2=AGPIO1/AGPIO2, col3=AGPIO3/AGPIO4. It is positioned beside the
        # live view instead of joining the grid, so it cannot resize grid columns.
        debug_panel = QWidget(self)
        debug_grid = QGridLayout(debug_panel)
        debug_grid.setContentsMargins(0, 0, 0, 0)
        debug_grid.setSpacing(4)
        self.isomon_alg_enable_btn = QPushButton('ALG')
        self.isomon_alg_enable_btn.setObjectName('isomon_alg_enable')
        self.isomon_alg_enable_btn.setCursor(Qt.PointingHandCursor)
        self.isomon_alg_enable_btn.clicked.connect(self._toggle_isomon_alg_enable)
        debug_grid.addWidget(self.isomon_alg_enable_btn, 0, 0)
        self.isomon_agpio_btns: List[QPushButton] = []
        for idx, (r, c) in enumerate([(1, 0), (0, 1), (1, 1), (0, 2), (1, 2)]):
            btn = QPushButton(f'AGPIO{idx}')
            btn.setObjectName(f'isomon_agpio_{idx}')
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, i=idx: self._toggle_isomon_agpio(i))
            debug_grid.addWidget(btn, r, c)
            self.isomon_agpio_btns.append(btn)
        for btn in [self.isomon_alg_enable_btn] + self.isomon_agpio_btns:
            btn.setStyleSheet(self._debug_btn_style(None))
        self.isomon_debug_panel = debug_panel
        self._isomon_alg_enable_state: bool | None = None
        debug_panel.setVisible(False)

        self._isomon_debug_alg_timer = QTimer(self)
        self._isomon_debug_alg_timer.setInterval(DEBUG_ALG_POLL_INTERVAL_MS)
        self._isomon_debug_alg_timer.timeout.connect(self._poll_isomon_alg_enable)

        self.isomon_iso_row1_lbl = QLabel(self)
        self.isomon_iso_row1_lbl.setObjectName('isomon_result_row_1')
        self.isomon_iso_row1_lbl.setStyleSheet(ANALOG_VALUE_NO_DATA_STYLE)
        self.isomon_iso_row1_lbl.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.isomon_iso_row1_lbl.setTextFormat(Qt.RichText)
        self.isomon_iso_row1_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.isomon_iso_row1_lbl.setProperty('iso_fields', ISO_LIVE_ROW_1_FIELDS)
        self.isomon_iso_row1_lbl.hide()

        self.isomon_iso_row2_lbl = QLabel('')
        self.isomon_iso_row2_lbl.setObjectName('isomon_result_row_2')
        self.isomon_iso_row2_lbl.setStyleSheet(ANALOG_VALUE_NO_DATA_STYLE)
        self.isomon_iso_row2_lbl.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.isomon_iso_row2_lbl.setTextFormat(Qt.RichText)
        self.isomon_iso_row2_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.isomon_iso_row2_lbl.setToolTip('ISOMON PACKET_ISO_RESULT live values (row 2)')
        self.isomon_iso_row2_lbl.setText(self._format_iso_row(ISO_LIVE_ROW_2_FIELDS, {}, False))
        self.isomon_iso_row2_lbl.setProperty(
            'iso_plain_text', self._format_iso_plain_row(ISO_LIVE_ROW_2_FIELDS, {}, False))
        self.isomon_iso_row2_lbl.setVisible(False)
        cfg.addWidget(self.isomon_iso_row2_lbl, DeviceManager.MAX_DEVICES, 7, 1, 3)

        btns = QHBoxLayout()
        root.addLayout(btns)

        for label, fn in (#('Ping All'               , self._ping_all            ),
                          #('Get IDs'                , self._get_ids             ),
                          #('Register All'           , self._register_all        ),
                          #('Remove All'             , self._remove_all          ),
                          #('Register logger All'    , self._register_logger_all ),
                          #('Remove logger All'      , self._remove_logger_all   )
                          ('Apply config'            , self._apply_config        ),
                          ):
            b = QPushButton(label)
            b.setObjectName('apply_config')
            b.clicked.connect(fn)
            btns.addWidget(b)

        # System startup/stop control + state monitoring
        self.system_start_btn = QPushButton('Start System')
        self.system_start_btn.setObjectName('start_system')
        self.system_start_btn.clicked.connect(self._system_start)
        btns.addWidget(self.system_start_btn)
        self.system_stop_btn = QPushButton('Stop System')
        self.system_stop_btn.setObjectName('stop_system')
        self.system_stop_btn.clicked.connect(self._system_stop)
        btns.addWidget(self.system_stop_btn)
        self.system_status_lbl = QLabel('System: —')
        self.system_status_lbl.setObjectName('system_status')
        self.system_status_lbl.setStyleSheet('font-family: monospace')
        # Fixed width so the buttons after it don't shift as the status text changes
        # length. Sized to a representative long status string.
        self.system_status_lbl.setFixedWidth(
            self.system_status_lbl.fontMetrics().horizontalAdvance('System: state unknown (no response)') + 8)
        btns.addWidget(self.system_status_lbl)

        pretrigger_lbl = QLabel('Pre-trigger [ms]:')
        pretrigger_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        btns.addWidget(pretrigger_lbl)
        self.pretrigger_spin = QSpinBox()
        self.pretrigger_spin.setObjectName('pretrigger_ms')
        self.pretrigger_spin.setRange(0, PTP_TRIGGER_RING_PACKETS)
        self.pretrigger_spin.setValue(0)
        btns.addWidget(self.pretrigger_spin)

        posttrigger_lbl = QLabel('Post-trigger [ms]:')
        posttrigger_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        btns.addWidget(posttrigger_lbl)
        self.sample_spin = QSpinBox()
        self.sample_spin.setObjectName('posttrigger_ms')
        self.sample_spin.setRange(0, MAX_CAPTURE_PACKETS)
        self.sample_spin.setValue(10)
        btns.addWidget(self.sample_spin)
        # Keep pre-trigger + post-trigger windows within per-stream ring/buffer capacity.
        self.pretrigger_spin.valueChanged.connect(self._update_capture_limits)
        self._update_capture_limits()

        self.start_sampling_btn = QPushButton('Start New Sampling')
        self.start_sampling_btn.setObjectName('start_sampling')
        self.start_sampling_btn.clicked.connect(self._start_new_sampling)
        btns.addWidget(self.start_sampling_btn)

        self.start_sampling_trigger_btn = QPushButton('Start New Sampling on trigger')
        self.start_sampling_trigger_btn.setObjectName('start_sampling_on_trigger')
        self.start_sampling_trigger_btn.clicked.connect(self._start_new_sampling_on_trigger)
        btns.addWidget(self.start_sampling_trigger_btn)

        for label, object_name, fn in (('Force trigger', 'force_trigger', self._force_trigger),
              ('Save Measurement', 'save_measurement', self.save_measurement),
              ('Save calibration', 'save_calibration', lambda: self._save_calibration_bundle()),
                          #('Stop Sampling'                  , self._stop_sampling                   ),
                          ('Reset Counter', 'reset_counter', self._reset_counter),
                          ('Reset Latched Faults', 'reset_latched_faults', self._reset_fault_state),
                          #('Clean Graf'                     , self.clear_plot                       ),
                          #('Penetrate Firewall'             , self._penetrate_firewall              ),
                          #('Save Data'                      , self.save_data                        ),
                          ('Reset devices', 'reset_devices', self._reset_devices),
                          ('Flush buffers', 'flush_buffers', self.manager.flush_input_buffers),
                          ):
            b=QPushButton(label)
            b.setObjectName(object_name)
            b.clicked.connect(fn)
            btns.addWidget(b)
            if object_name == 'save_calibration':
                self.save_calibration_btn = b
            elif object_name == 'flush_buffers':
                b.setToolTip(
                    'Clear input packet history for all devices and streams. '
                    'Measurement data and plots are preserved; pre-trigger history '
                    'refills as new packets arrive.')

        # Plot downsampling / rendering controls. setDownsampling(ds, auto, mode)
        # reduces how many points pyqtgraph actually draws each frame, the dominant
        # cost for multi-million-sample traces. 'mode' picks the algorithm; the
        # factor spinbox is the fixed decimation factor, or 0 to let pyqtgraph pick
        # it automatically from the visible pixel width (auto=True).
        downsample_lbl = QLabel('Downsample:')
        downsample_lbl.setObjectName('downsample_label')
        downsample_lbl.setAlignment(Qt.AlignRight | Qt.AlignTop)
        self.downsample_mode_combo = QComboBox()
        self.downsample_mode_combo.setObjectName('downsample_mode')
        self.downsample_mode_combo.addItems(['Off', 'Subsample', 'Mean', 'Peak'])
        self.downsample_mode_combo.setCurrentText('Peak')
        self.downsample_mode_combo.setToolTip(
            'Off: draw every point. Subsample: every Nth point (fast, can miss spikes). '
            'Mean: average each group. Peak: min/max envelope (preserves spikes).')
        self.downsample_factor_spin = QSpinBox()
        self.downsample_factor_spin.setObjectName('downsample_factor')
        self.downsample_factor_spin.setRange(0, 100000)
        self.downsample_factor_spin.setValue(0)
        self.downsample_factor_spin.setToolTip('Decimation factor; 0 = auto (chosen from the visible pixel width).')
        self.clip_to_view_chk = QCheckBox('Clip to view')
        self.clip_to_view_chk.setObjectName('clip_to_view')
        self.clip_to_view_chk.setChecked(True)
        self.clip_to_view_chk.setToolTip('Only draw the part of each curve inside the visible x-range (huge win when zoomed in).')

        # System monitoring state
        self._system_poll_count = 0
        self._system_stalled = False
        self._system_stall_status_base = 'System: data stalled'
        self._system_diag_pending = set()
        self._system_diag_firewall = False
        self._system_diag_unresponsive = False
        self._system_diag_keep_status = False
        self._system_status_timer = QTimer(self)
        self._system_status_timer.setInterval(SYSTEM_STATUS_POLL_INTERVAL_MS)
        self._system_status_timer.timeout.connect(self._system_poll_status)
        self._system_watchdog_timer = QTimer(self)
        self._system_watchdog_timer.setInterval(SYSTEM_WATCHDOG_INTERVAL_MS)
        self._system_watchdog_timer.timeout.connect(self._system_watchdog)

        # Plot area with legend
        self.plot_widget = pg.GraphicsLayoutWidget()
        # When OpenGL curve painting is enabled (pg.setConfigOptions(useOpenGL=True)),
        # the curves use paintGL, which only draws if the view's viewport is an OpenGL
        # widget. Without this the GL calls go nowhere and the curves are invisible.
        if USE_OPENGL:
            self.plot_widget.useOpenGL(True)
        root.addWidget(self.plot_widget)
        self.ax = self.plot_widget.addPlot(title='Signals – device×channel')
        self.ax.showGrid(x=True,y=True,alpha=0.3)
        self.ax.setLabel('bottom','Time',units='s')
        self.ax.setLabel('left','Amplitude')
        self.ax.addLegend()
        self.curves: Dict[Tuple[str,int], pg.PlotDataItem] = {}
        # Last per-device buffer.revision drawn; used to skip redundant redraws when
        # no new data has arrived since the previous frame. None forces the first draw.
        self._plot_revisions = None
        # Last per-device live_revision reflected in the indicators/labels. These
        # advance on every incoming packet (even when the plot buffer is idle), so the
        # indicators refresh whenever data flows, independently of the plot redraw.
        self._live_revisions = None
        # Deferred grey-out after a stop/stall transition: wait two GUI refreshes and
        # grey the indicators only if NO new packet arrived in between, so a genuinely
        # idle system greys out while a stopped one still fed sporadic (e.g.
        # test/spoofed) packets keeps colouring. _grey_pending = remaining refresh
        # countdown; _grey_baseline_rev = total received-packet counter snapshot used
        # to detect new data; _system_status_ok = last status was RUNNING/OK, so we
        # arm only on an OK -> non-OK transition (one arm per start+stop cycle).
        self._grey_pending = 0
        self._grey_baseline_rev = None
        self._system_status_ok = False
        # Per-device incremental sort state for plot_sort_order(): each frame only the
        # newly appended tail (+ overlap) is re-sorted instead of the whole buffer.
        self._sort_state: Dict[str, dict] = {}

        # Detection plot
        self.plot_widget.nextRow()  # move to next row in the graphics layout
        self.ax_result = self.plot_widget.addPlot(title='Detection result')
        self.ax_result.showGrid(x=True, y=True, alpha=0.5)
        self.ax_result.setLabel('bottom', 'Time', units='s')
        self.ax_result.setLabel('left', 'Errors')
        self.ax_result.addLegend()
        # Link x-axis so both plots share the same time base and zoom/pan together
        self.ax_result.setXLink(self.ax)
        # Curves for detection-result bits keyed by (source, bit index), e.g.
        # ('ccu', 0) or ('node2', 1).
        self.ax_result_curves: Dict[Tuple[str, int], pg.PlotDataItem] = {}
        self.ax_result.setYRange(0, 1)

        # ISOMON resistance result plot (shown only when ISOMON is enabled).
        self.plot_widget.nextRow()
        self.ax_iso_r = self.plot_widget.addPlot(title='ISOMON resistance result')
        self.ax_iso_r.showGrid(x=True, y=True, alpha=0.3)
        self.ax_iso_r.setLabel('bottom', 'Time', units='s')
        self.ax_iso_r.setLabel('left', 'Resistance', units='Ω')
        self.ax_iso_r.addLegend()
        self.ax_iso_r.setXLink(self.ax)
        self.ax_iso_r_curves: Dict[str, pg.PlotDataItem] = {}
        self.ax_iso_r.setVisible(ISOMON_ENABLED)

        # Now that both plots exist, wire the downsampling controls and apply once.
        self.downsample_mode_combo.currentIndexChanged.connect(self._apply_downsampling)
        self.downsample_factor_spin.valueChanged.connect(self._apply_downsampling)
        self.clip_to_view_chk.toggled.connect(self._apply_downsampling)
        self._apply_downsampling()

        self.error_lbl = QLabel()
        self.error_lbl.setObjectName('statistics')
        self.error_lbl.setStyleSheet('font-family: monospace')
        self.error_lbl.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.error_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        statistics_row = QHBoxLayout()
        statistics_row.addWidget(self.error_lbl, 1, Qt.AlignTop)
        statistics_row.addWidget(downsample_lbl, 0, Qt.AlignTop)
        statistics_row.addWidget(self.downsample_mode_combo, 0, Qt.AlignTop)
        statistics_row.addWidget(self.downsample_factor_spin, 0, Qt.AlignTop)
        statistics_row.addWidget(self.clip_to_view_chk, 0, Qt.AlignTop)
        root.addLayout(statistics_row)

        # Collapsible log pane: a toggle button lets the user hide the log so it
        # doesn't take up graph area during normal operation.
        self.log_toggle_btn = QPushButton()
        self.log_toggle_btn.setObjectName('log_visible')
        self.log_toggle_btn.setCheckable(True)
        self.log_toggle_btn.setFlat(True)
        self.log_toggle_btn.setStyleSheet('text-align:left; padding:2px')
        self.log_toggle_btn.toggled.connect(self._toggle_log)
        root.addWidget(self.log_toggle_btn)

        self.log_output = QTextEdit()
        self.log_output.setObjectName('log_output')
        self.log_output.setReadOnly(True)
        self.log_output.setLineWrapMode(QTextEdit.NoWrap)
        self.log_output.setStyleSheet('font-family: monospace; background:#f0f0f0')

        self.log_scroll = QScrollArea()
        self.log_scroll.setWidgetResizable(True)
        self.log_scroll.setWidget(self.log_output)
        root.addWidget(self.log_scroll)

        self.log_signal.connect(self.log_output.append)

        # Start collapsed so the graph gets the full area during normal operation.
        self.log_toggle_btn.setChecked(False)
        self._toggle_log(False)

        # Keep the firewall pinhole for the data/log port open. Device logs share the
        # data socket and can be rarer than the firewall's idle timeout, so re-ping any
        # device that has been silent for FIREWALL_KEEPALIVE_TIMEOUT_S. Checked once a
        # second so the ping goes out promptly once the idle threshold is crossed.
        self.firewall_keepalive_timer = QTimer(self)
        self.firewall_keepalive_timer.setInterval(1000)
        self.firewall_keepalive_timer.timeout.connect(self._firewall_keepalive)
        self.firewall_keepalive_timer.start()

        self.timer = QTimer(self)
        self.timer.setInterval(GUI_REFRESH_INTERVAL_MS)
        self.timer.timeout.connect(self._update_plot)
        self.timer.start()

        self._sampling_phase_timer = QTimer(self)
        self._sampling_phase_timer.setSingleShot(True)
        self._sampling_phase_timer.timeout.connect(self._on_sampling_phase_timeout)

        self._sampling_pretrigger_wait_timer = QTimer(self)
        self._sampling_pretrigger_wait_timer.setSingleShot(True)
        self._sampling_pretrigger_wait_timer.timeout.connect(self._retry_start_sampling_after_pretrigger_wait)

        self.data_ready.connect(self._check_order)
        self.trigger_received.connect(self._flash_device_trigger)
        self.manager.set_trigger_signal(self.trigger_received)

        self._remote_bridge = RemoteControlBridge(self._remote_dispatch_gui, self)
        self._remote_shutdown_pending = False
        self._remote_token = REMOTE_CONTROL_TOKEN
        self._remote_server = RemoteControlServer(
            self._remote_bridge.dispatch,
            token=self._remote_token,
            logger=self._logger,
        )
        self.remote_control_enabled.toggled.connect(self._remote_toggle)
        self.remote_control_token.editingFinished.connect(self._remote_update_token)
        self.remote_control_addr.setEnabled(not self.remote_control_enabled.isChecked())
        if REMOTE_CONTROL_ENABLED:
            if not self._remote_start(self.remote_control_addr.text()):
                self.remote_control_enabled.blockSignals(True)
                self.remote_control_enabled.setChecked(False)
                self.remote_control_enabled.blockSignals(False)
                self.remote_control_addr.setEnabled(True)
            else:
                self.remote_control_addr.setEnabled(False)

    def closeEvent(self, event):
        for dialog in list(self._settings_dialogs.values()):
            dialog.close()
        if any(dialog.isVisible() for dialog in self._settings_dialogs.values()):
            event.ignore()
            return
        self.remote_control_enabled.blockSignals(True)
        self.remote_control_enabled.setChecked(False)
        self.remote_control_enabled.blockSignals(False)
        self._remote_stop()
        self.manager.shutdown()
        super().closeEvent(event)

    def _remote_start(self, address):
        try:
            active_address = self._remote_server.start(address)
        except Exception as exc:
            self.remote_control_enabled.setToolTip(f'Listener failed to start: {exc}')
            self._logger.error(f'Remote Control listener failed to start: {exc}')
            return False
        self.remote_control_enabled.setToolTip(f'HTTP API listening at {active_address}')
        self._logger.info(f'Remote Control listener started at {active_address}')
        return True

    def _remote_stop(self):
        if getattr(self, '_remote_server', None) is not None:
            self._remote_server.stop()
        if hasattr(self, 'remote_control_enabled'):
            self.remote_control_enabled.setToolTip('Remote Control listener is disabled')

    def _remote_toggle(self, enabled):
        if enabled:
            if not self._remote_start(self.remote_control_addr.text().strip()):
                self.remote_control_enabled.blockSignals(True)
                self.remote_control_enabled.setChecked(False)
                self.remote_control_enabled.blockSignals(False)
                self.remote_control_addr.setEnabled(True)
            else:
                self.remote_control_addr.setEnabled(False)
        else:
            self._remote_stop()
            self.remote_control_addr.setEnabled(True)

    def _remote_update_token(self):
        new_token = self.remote_control_token.text()
        try:
            self._remote_server.set_token(new_token)
        except ValueError as exc:
            self.remote_control_token.setText(self._remote_token)
            self.remote_control_token.setToolTip(str(exc))
            self._logger.error(f'Remote Control token update rejected: {exc}')
            return False
        self._remote_token = new_token
        self.remote_control_token.setToolTip('Bearer token for HTTP API authentication; current value is active.')
        self._logger.info('Remote Control bearer token updated.')
        return True

    def _remote_widget_registry(self):
        registry = {'window': self}

        def visit(parent, parent_id):
            counts = {}
            for child in parent.children():
                if not isinstance(child, QWidget):
                    continue
                class_name = type(child).__name__
                name = child.objectName()
                base = ''.join(ch if ch.isalnum() or ch in '_-' else '_' for ch in (name or class_name))
                index = counts.get(base, 0)
                counts[base] = index + 1
                widget_id = name if name and name not in registry else f'{parent_id}__{base}__{index}'
                while widget_id in registry:
                    index += 1
                    widget_id = f'{parent_id}__{base}__{index}'
                registry[widget_id] = child
                visit(child, widget_id)

        visit(self, 'window')
        return registry

    @staticmethod
    def _remote_widget_capabilities(widget):
        if isinstance(widget, QAbstractButton):
            actions = ['click']
            if widget.isCheckable():
                actions.append('set_checked')
            return actions
        if isinstance(widget, QLineEdit):
            return [] if widget.isReadOnly() else ['set_text']
        if isinstance(widget, QComboBox):
            return ['select_index', 'select_text']
        if isinstance(widget, (QSpinBox, QDoubleSpinBox, QSlider)):
            return ['set_value']
        return []

    def _remote_widget_snapshot(self, widget_id, widget):
        state = {
            'id': widget_id,
            'type': type(widget).__name__,
            'object_name': widget.objectName(),
            'visible': widget.isVisible(),
            'enabled': widget.isEnabled(),
            'tooltip': widget.toolTip(),
            'capabilities': self._remote_widget_capabilities(widget),
        }
        if isinstance(widget, QAbstractButton):
            state.update(text=widget.text(), checkable=widget.isCheckable(), checked=widget.isChecked())
        elif isinstance(widget, QLineEdit):
            if widget is self.remote_control_token:
                state.update(text='********' if self._remote_token else '',
                             configured=bool(self._remote_token), read_only=widget.isReadOnly())
            else:
                state.update(text=widget.text(), read_only=widget.isReadOnly(), placeholder=widget.placeholderText())
        elif isinstance(widget, QComboBox):
            state.update(current_index=widget.currentIndex(), current_text=widget.currentText(),
                         items=[widget.itemText(i) for i in range(min(widget.count(), 256))])
        elif isinstance(widget, (QSpinBox, QDoubleSpinBox, QSlider)):
            state.update(value=widget.value(), minimum=widget.minimum(), maximum=widget.maximum())
        elif isinstance(widget, QLabel):
            state['text'] = widget.text()[:16384]
        elif isinstance(widget, (QTextEdit, QPlainTextEdit)):
            state.update(read_only=widget.isReadOnly(), text=widget.toPlainText()[-16384:])
        return state

    def _remote_dispatch_gui(self, operation, arguments):
        if not self.remote_control_enabled.isChecked():
            raise APIError(503, 'remote_disabled', 'Remote Control is disabled')
        captured_at = datetime.now().astimezone().isoformat()
        if operation == 'ui_state':
            registry = self._remote_widget_registry()
            return {
                'captured_at': captured_at,
                'widgets': [self._remote_widget_snapshot(widget_id, widget)
                            for widget_id, widget in registry.items()],
            }
        if operation == 'screenshot':
            pixmap = self.grab()
            buffer = QBuffer()
            if not buffer.open(QIODevice.WriteOnly) or not pixmap.save(buffer, 'PNG'):
                buffer.close()
                raise RuntimeError('Could not capture the SCADA window as PNG')
            png_bytes = bytes(buffer.data())
            buffer.close()
            if not png_bytes:
                raise RuntimeError('SCADA window screenshot was empty')
            return {
                'captured_at': captured_at,
                'mime_type': 'image/png',
                'encoding': 'base64',
                'width': pixmap.width(),
                'height': pixmap.height(),
                'logical_width': round(pixmap.width() / pixmap.devicePixelRatio()),
                'logical_height': round(pixmap.height() / pixmap.devicePixelRatio()),
                'device_pixel_ratio': pixmap.devicePixelRatio(),
                'data': base64.b64encode(png_bytes).decode('ascii'),
            }
        if operation == 'status':
            return {
                'remote_control_enabled': self.remote_control_enabled.isChecked(),
                'remote_control_address': self._remote_server.address,
                'system_status': self.system_status_lbl.text(),
                'device_count': len(self.manager.devices),
                'ptp_enabled': bool(ptp_mode.enabled),
                'capture_active': any(dev.capture_active for dev in self.manager.devices.values()),
            }
        if operation == 'measurement_start':
            mode = arguments.get('mode', 'immediate')
            if mode not in ('immediate', 'trigger'):
                raise APIError(400, 'invalid_mode', "mode must be 'immediate' or 'trigger'")
            pre_ms = arguments.get('pretrigger_ms', self.pretrigger_spin.value())
            post_ms = arguments.get('posttrigger_ms', self.sample_spin.value())
            for value, widget, name in (
                (pre_ms, self.pretrigger_spin, 'pretrigger_ms'),
                (post_ms, self.sample_spin, 'posttrigger_ms'),
            ):
                if isinstance(value, bool) or not isinstance(value, int):
                    raise APIError(400, 'invalid_value', f'{name} must be an integer')
                if not widget.minimum() <= value <= widget.maximum():
                    raise APIError(400, 'out_of_range', f'{name} is outside the GUI control range')
            if post_ms > self._posttrigger_limit_ms(pre_ms):
                raise APIError(400, 'out_of_range', 'pretrigger_ms plus posttrigger_ms exceeds the capture limit')
            self.pretrigger_spin.setValue(pre_ms)
            self.sample_spin.setValue(post_ms)
            if mode == 'trigger':
                self._start_new_sampling_on_trigger()
            else:
                self._start_new_sampling()
            return {'accepted': True, 'mode': mode, 'pretrigger_ms': pre_ms, 'posttrigger_ms': post_ms}
        if operation == 'measurement_stop':
            self._stop_sampling()
            return {'accepted': True}
        if operation == 'measurement_save':
            return {'files': self._save_measurement(show_dialog=False)}
        if operation == 'application_shutdown':
            if not self._remote_shutdown_pending:
                self._remote_shutdown_pending = True
                QTimer.singleShot(500, self._remote_shutdown_application)
            return {'accepted': True, 'delay_ms': 500}
        if operation == 'statistics':
            document = QTextDocument()
            document.setHtml(self.error_lbl.text())
            return {'captured_at': captured_at, 'text': document.toPlainText(),
                    'html': self.error_lbl.text()[:65536]}
        if operation == 'live':
            return {
                'captured_at': captured_at,
                'devices': [{
                    'ip': ip,
                    'last_data_age_s': max(0.0, time.monotonic() - dev.last_data_time) if dev.last_data_time else None,
                    'last_fault_state': int(dev.last_fault_state),
                    'last_fault_latched': int(dev.last_fault_latched),
                    'fault_valid': bool(dev.last_fault_valid),
                    'analog_values': [float(value) for value in dev.last_analog_values],
                    'analog_valid': bool(dev.last_analog_valid),
                } for ip, dev in self.manager.devices.items()],
            }
        if operation == 'plots':
            return self._remote_plot_snapshot(arguments['points'])
        if operation == 'plots_view':
            return self._remote_set_plot_view(arguments)
        if operation == 'log':
            tail = int(arguments['tail'])
            lines = [line[-4096:] for line in self.log_output.toPlainText().splitlines()[-tail:]]
            while lines and sum(map(len, lines)) > 65536:
                lines.pop(0)
            return {'captured_at': captured_at, 'lines': lines}
        if operation == 'widget_action':
            return self._remote_apply_widget_action(arguments)
        raise APIError(404, 'unknown_operation', f'Unknown operation: {operation}')

    def _remote_shutdown_application(self):
        self.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _remote_plot_snapshot(self, point_limit):
        plot_items = {
            'signals': (self.ax, self.curves),
            'detection': (self.ax_result, self.ax_result_curves),
            'isomon_resistance': (self.ax_iso_r, self.ax_iso_r_curves),
        }
        result = {}
        for plot_name, (plot, curves) in plot_items.items():
            series = []
            for key, curve in curves.items():
                x_values, y_values = curve.getData()
                if x_values is None or y_values is None:
                    continue
                length = min(len(x_values), len(y_values))
                if length == 0:
                    continue
                sample_count = min(length, point_limit)
                indices = (np.linspace(0, length - 1, sample_count, dtype=np.int64)
                           if sample_count < length else None)
                x_sample = np.asarray(x_values) if indices is None else np.asarray(x_values)[indices]
                y_sample = np.asarray(y_values) if indices is None else np.asarray(y_values)[indices]
                series.append({
                    'key': repr(key),
                    'total_points': int(length),
                    'x': [float(value) if np.isfinite(value) else None for value in x_sample],
                    'y': [float(value) if np.isfinite(value) else None for value in y_sample],
                })
            ranges = plot.viewRange()
            result[plot_name] = {
                'visible': bool(plot.isVisible()),
                'x_range': [float(value) for value in ranges[0]],
                'y_range': [float(value) for value in ranges[1]],
                'series': series,
            }
        return {'captured_at': datetime.now().astimezone().isoformat(), 'plots': result}

    def _remote_set_plot_view(self, arguments):
        plot_name = arguments.get('plot', 'signals')
        plot_items = {
            'signals': self.ax,
            'detection': self.ax_result,
            'isomon_resistance': self.ax_iso_r,
        }
        plot = plot_items.get(plot_name)
        if plot is None:
            raise APIError(400, 'invalid_plot', 'plot must be signals, detection, or isomon_resistance')
        changed = False
        for key, setter, label in (('x_range', plot.setXRange, 'x_range'),
                                   ('y_range', plot.setYRange, 'y_range')):
            if key not in arguments:
                continue
            values = arguments[key]
            if (not isinstance(values, list) or len(values) != 2
                    or any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in values)
                    or not all(math.isfinite(value) for value in values)
                    or values[0] >= values[1]):
                raise APIError(400, 'invalid_range', f'{label} must be two increasing finite numbers')
            setter(float(values[0]), float(values[1]), padding=0)
            changed = True
        if not changed:
            raise APIError(400, 'missing_range', 'Provide x_range and/or y_range')
        ranges = plot.viewRange()
        return {'plot': plot_name, 'x_range': list(ranges[0]), 'y_range': list(ranges[1])}

    def _remote_apply_widget_action(self, arguments):
        widget_id = str(arguments.get('widget_id', ''))
        widget = self._remote_widget_registry().get(widget_id)
        if widget is None:
            raise APIError(404, 'widget_not_found', f'Unknown widget ID: {widget_id}')
        action = arguments.get('action')
        capabilities = self._remote_widget_capabilities(widget)

        if action == 'save_to_path' and widget is self.save_calibration_btn:
            path = os.path.realpath(str(arguments.get('path', '')))
            allowed_root = os.path.realpath(os.path.join(os.getcwd(), 'RICE_mereni'))
            if not path or os.path.commonpath((allowed_root, path)) != allowed_root:
                raise APIError(400, 'invalid_path', 'Save path must be inside RICE_mereni')
            self._save_calibration_bundle(path=path)
        elif action == 'click' and action in capabilities:
            if widget is self.save_calibration_btn:
                raise APIError(409, 'path_required', 'Use action save_to_path with a path inside RICE_mereni')
            if widget is self.save_clock_config_btn:
                self._save_clock_config(confirmed=True)
            elif widget is self.save_trigger_config_btn:
                self._save_trigger_config(confirmed=True)
            elif widget.objectName() == 'save_measurement':
                self._save_measurement(show_dialog=False)
            else:
                widget.click()
        elif action == 'set_checked' and action in capabilities:
            value = arguments.get('checked')
            if not isinstance(value, bool):
                raise APIError(400, 'invalid_value', 'checked must be a boolean')
            widget.setChecked(value)
        elif action == 'set_text' and action in capabilities:
            value = arguments.get('text')
            if not isinstance(value, str) or len(value) > 4096:
                raise APIError(400, 'invalid_value', 'text must be a string of at most 4096 characters')
            widget.setText(value)
            if widget is self.remote_control_token and not self._remote_update_token():
                raise APIError(409, 'token_update_rejected', 'The token change violates the active bind security requirements')
        elif action == 'set_value' and action in capabilities:
            value = arguments.get('value')
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise APIError(400, 'invalid_value', 'value must be numeric')
            if not math.isfinite(value):
                raise APIError(400, 'invalid_value', 'value must be finite')
            if value < widget.minimum() or value > widget.maximum():
                raise APIError(400, 'out_of_range', 'value is outside the widget range')
            widget.setValue(value)
        elif action == 'select_index' and action in capabilities:
            index = arguments.get('index')
            if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < widget.count():
                raise APIError(400, 'out_of_range', 'index is outside the combo box options')
            widget.setCurrentIndex(index)
        elif action == 'select_text' and action in capabilities:
            text = arguments.get('text')
            index = widget.findText(text) if isinstance(text, str) else -1
            if index < 0:
                raise APIError(400, 'invalid_value', 'text is not an available combo box option')
            widget.setCurrentIndex(index)
        else:
            raise APIError(400, 'unsupported_action', f'Action {action!r} is not supported for this widget')

        return self._remote_widget_snapshot(widget_id, widget)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        QTimer.singleShot(0, self._realign_isomon_row2_label)

    def _toggle_log(self, checked: bool):
        """Show or hide the log pane. When hidden the graph reclaims the space."""
        self.log_scroll.setVisible(checked)
        self.log_toggle_btn.setText(('▼' if checked else '▶') + ' Log')

    def _check_order(self, ip:str, order:int, stream_key:str):
        key = (ip, stream_key)
        last = self.last_order.get(key)
        if last is not None:
            last_u16 = last & 0xFFFF
            if order == last_u16:
                # Duplicate packet of the same logical stream step.
                return
            expected = (full_expected := (last + 1)) & 0xFFFF
            if order != expected:
                forward_delta = (order - expected) & 0xFFFF
                if 0 < forward_delta < 0x8000:
                    miss_lo = expected
                    miss_hi = (order - 1) & 0xFFFF
                    self._logger.warning(
                        f'[PKT ORDER]\t{ip}/{stream_key}: packet loss {forward_delta} pkt, '
                        f'missing {miss_lo:5}..{miss_hi:5}, got {order:5}')
                    next = ((last & ~0xFFFF) | order)
                    if expected > 0xC000 and order < 0x4000:
                        next += 0x10000
                else:
                    self._logger.warning(
                        f'[PKT ORDER]\t{ip}/{stream_key}: out-of-order/late pkt, '
                        f'got {order:5}, expected {expected:5} ({full_expected:15})')
                    next = last
            else:
                next = ((last & ~0xFFFF) | order)
                if expected > 0xC000 and order < 0x4000:
                    next += 0x10000
        else:
            next = order
        self.last_order[key] = next

    def _configured_ip_for_row(self, row:int) -> str | None:
        txt = self.device_edits[row].text().strip()
        if not txt:
            return None
        return txt.split(':')[0]

    def _device_for_row(self, row:int) -> Device | None:
        ip = self._configured_ip_for_row(row)
        return self.manager.devices.get(ip) if ip else None

    def _fault_indicator_style(self, fault:int|None, latch:int|None, has_label:bool=False) -> str:
        if fault is None or latch is None:
            color = FAULT_INDICATOR_UNKNOWN
            text_color = 'black'
        else:
            color = FAULT_INDICATOR_COLORS[(fault, latch)]
            text_color = 'white' if (fault, latch) in ((0, 0), (1, 1)) else 'black'
        radius = FAULT_INDICATOR_SIZE // 2
        if has_label:
            size = (f'min-width: {FAULT_INDICATOR_SIZE}px; padding: 0px 6px; '
                    f'min-height: {FAULT_INDICATOR_SIZE}px; max-height: {FAULT_INDICATOR_SIZE}px;')
        else:
            size = (f'min-width: {FAULT_INDICATOR_SIZE}px; max-width: {FAULT_INDICATOR_SIZE}px; '
                    f'min-height: {FAULT_INDICATOR_SIZE}px; max-height: {FAULT_INDICATOR_SIZE}px; padding: 0px;')
        return (
            'QPushButton {'
            f'background-color: {color}; color: {text_color}; border: 1px solid #555; '
            f'border-radius: {radius}px; {size}'
            '}'
        )

    def _rebuild_fault_indicator_row(self, row:int, labels:List[str]):
        layout = self.device_fault_indicator_layouts[row]
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        buttons: List[QPushButton] = []
        for bit_idx, label in enumerate(labels):
            btn = QPushButton(label)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setStyleSheet(self._fault_indicator_style(None, None, has_label=len(label) > 1))
            btn.clicked.connect(lambda _checked=False, row=row, bit=bit_idx: self._reset_fault_bit(row, bit))
            layout.addWidget(btn)
            buttons.append(btn)
        layout.addStretch(1)
        self.device_fault_indicators[row] = buttons

    def _digital_bit_label(self, dev, bit_idx:int) -> str | None:
        """Digital-channel mnemonic for a fault-output bit, or None when only the
        plain numeric index is available."""
        descriptors = getattr(dev, 'digital_channels', None) if dev is not None else None
        if descriptors and bit_idx < len(descriptors):
            label = descriptors[bit_idx].get('label')
            if label and label != str(bit_idx):
                return label
        return None

    def _fault_indicator_labels(self, dev) -> List[str]:
        """Per-bit button labels: digital-channel mnemonics when available,
        otherwise the plain bit index."""
        descriptors = getattr(dev, 'digital_channels', None) if dev is not None else None
        if descriptors:
            labels = [d.get('label') or str(i) for i, d in enumerate(descriptors)]
        else:
            info = getattr(dev, 'info', None) or {}
            bit_count = int(info.get('fault_state_count', getattr(dev, 'result_channels', 0)))
            labels = [str(i) for i in range(bit_count)]
        return labels[:16]

    def _refresh_fault_indicators(self):
        for row in range(DeviceManager.MAX_DEVICES):
            dev = self._device_for_row(row)
            labels = self._fault_indicator_labels(dev)
            current = [b.text() for b in self.device_fault_indicators[row]]
            if current != labels:
                self._rebuild_fault_indicator_row(row, labels)
            if not labels:
                continue

            descriptors = getattr(dev, 'digital_channels', None) if dev is not None else None
            valid = bool(dev and dev.last_fault_valid)
            fault_word = int(getattr(dev, 'last_fault_state', 0)) if valid else 0
            latch_word = int(getattr(dev, 'last_fault_latched', 0)) if valid else 0
            for bit_idx, btn in enumerate(self.device_fault_indicators[row]):
                has_label = len(btn.text()) > 1
                if descriptors and bit_idx < len(descriptors):
                    caps = ('current' if descriptors[bit_idx]['has_current'] else '') \
                        + ('+latched' if descriptors[bit_idx]['has_latched'] else '')
                    caps = caps.strip('+') or 'none'
                    name = f"'{descriptors[bit_idx]['label']}' (bit {bit_idx}, {caps})"
                else:
                    name = f'Bit {bit_idx}'
                if valid:
                    fault = (fault_word >> bit_idx) & 1
                    latch = (latch_word >> bit_idx) & 1
                    btn.setStyleSheet(self._fault_indicator_style(fault, latch, has_label=has_label))
                    btn.setToolTip(f'{name}: fault={fault}, latch={latch}. Click to reset this latch bit.')
                else:
                    btn.setStyleSheet(self._fault_indicator_style(None, None, has_label=has_label))
                    btn.setToolTip(f'{name}: no live fault data yet. Click to reset this latch bit.')

    def _rebuild_analog_value_row(self, row:int, channel_count:int):
        layout = self.device_analog_value_layouts[row]
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                if widget is self.isomon_iso_row1_lbl:
                    widget.hide()
                    widget.setParent(self)
                else:
                    widget.deleteLater()
        labels: List[QLabel] = []

        dev = self._device_for_row(row)
        is_isomon = bool(dev and self._is_isomon_ip(getattr(dev, 'ip', '')))

        for _ch in range(channel_count):
            lbl = QLabel()
            lbl.setStyleSheet(ANALOG_VALUE_FONT_STYLE)
            lbl.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            lbl.setVisible(not is_isomon)
            layout.addWidget(lbl)
            labels.append(lbl)

        if is_isomon:
            iso_lbl = self.isomon_iso_row1_lbl
            iso_fields = ISO_LIVE_ROW_1_FIELDS
            iso_lbl.setText(self._format_iso_row(iso_fields, {}, False))
            iso_lbl.setProperty('iso_plain_text', self._format_iso_plain_row(iso_fields, {}, False))
            layout.addWidget(iso_lbl, 1)
            iso_lbl.show()
            labels.append(iso_lbl)

        if not is_isomon:
            layout.addStretch(1)
        self.device_analog_value_labels[row] = labels

    def _format_analog_value(self, dev: Device, channel_idx: int, *,
                             integer_width: int | None = None,
                             fractional_width: int | None = None) -> str:
        unit = dev.analog_units[channel_idx] if channel_idx < len(dev.analog_units) else '-'
        width = dev.analog_widths[channel_idx] if channel_idx < len(dev.analog_widths) else 8
        decimals = dev.analog_decimals[channel_idx] if channel_idx < len(dev.analog_decimals) else 3
        if dev.last_analog_valid and channel_idx < len(dev.last_analog_values):
            val = float(dev.last_analog_values[channel_idx])
            if np.isfinite(val):
                val_s = f'{val:>{width}.{decimals}f}'
            else:
                val_s = f"{'nan':>{width}}"
        else:
            val_s = f"{'--':>{width}}"
        if integer_width is not None and fractional_width is not None:
            integer, separator, fraction = val_s.strip().partition('.')
            val_s = integer.rjust(integer_width)
            if fractional_width:
                val_s += (separator or ' ') + fraction.ljust(fractional_width)
        return f'{val_s} {unit}'

    def _format_iso_value(self, field: str, value: float, valid: bool) -> str:
        is_resistance = field.startswith('r')
        if valid and not np.isfinite(value):
            special_value = 'NaN' if np.isnan(value) else ('+Inf' if value > 0 else '-Inf')
            value_s = special_value.rjust(ISO_VALUE_WIDTH)
            prefix = ' '
        elif valid:
            scaled_value = float(value)
            prefix = ' '
            if is_resistance and abs(scaled_value) > 10_000_000:
                scaled_value /= 1_000_000
                prefix = 'M'
            elif is_resistance and abs(scaled_value) > 10_000:
                scaled_value /= 1_000
                prefix = 'k'
            value_s = f'{scaled_value:>{ISO_VALUE_WIDTH}.{ISO_VALUE_DECIMALS}f}'
        else:
            value_s = f"{'--':>{ISO_VALUE_WIDTH}}"
            prefix = ' '
        return f'{value_s} {prefix}Ω' if is_resistance else f'{value_s} V'

    def _format_iso_row(self, fields: Tuple[str, ...], iso_values: dict, iso_valid: bool,
                        dev: Device | None = None) -> str:
        rich_parts = []
        for name in fields:
            value = self._format_iso_field_value(name, iso_values, iso_valid, dev)
            rich_label, _plain_label = ISO_LIVE_LABELS[name]
            rich_parts.append(f'{rich_label}:&nbsp;{value.replace(" ", "&nbsp;")}')
        return '&nbsp;&nbsp;|&nbsp;&nbsp;'.join(rich_parts)

    def _format_iso_plain_row(self, fields: Tuple[str, ...], iso_values: dict,
                              iso_valid: bool, dev: Device | None = None) -> str:
        parts = []
        for name in fields:
            _rich_label, plain_label = ISO_LIVE_LABELS[name]
            value = self._format_iso_field_value(name, iso_values, iso_valid, dev)
            parts.append(f'{plain_label}: {value}')
        return '  |  '.join(parts)

    def _format_iso_field_value(self, field: str, iso_values: dict, iso_valid: bool,
                                dev: Device | None) -> str:
        if field in ('u_pos', 'u_neg') and dev is not None:
            channel_idx = 0 if field == 'u_pos' else 1
            values = [self._format_analog_value(dev, idx).rsplit(' ', 1)[0].strip()
                      for idx in range(2)]
            integer_width = max(len(value.partition('.')[0]) for value in values)
            fractional_width = 0
            for idx in range(2):
                width = dev.analog_widths[idx] if idx < len(dev.analog_widths) else 8
                decimals = dev.analog_decimals[idx] if idx < len(dev.analog_decimals) else 3
                integer_width = max(integer_width, width - decimals - int(decimals > 0))
                fractional_width = max(fractional_width, decimals)
            return self._format_analog_value(
                dev, channel_idx, integer_width=integer_width, fractional_width=fractional_width)
        return self._format_iso_value(field, iso_values.get(field, np.nan), iso_valid)

    def _iso_row_fixed_width(self, label: QLabel, fields: Tuple[str, ...], font_size: int = 16) -> int:
        samples = ({field: -9_999.999 for field in fields},
                   {field: -9_999_999.0 if field.startswith('r') else -9_999.999
                    for field in fields})
        font = label.font()
        font.setPixelSize(font_size)
        font.setWeight(QFont.DemiBold)
        widths = []
        html_rows = [self._format_iso_row(fields, sample, True) for sample in samples]
        html_rows.append(label.text())
        for html in html_rows:
            document = QTextDocument()
            document.documentLayout().setPaintDevice(label)
            document.setDocumentMargin(0)
            document.setDefaultFont(font)
            document.setHtml(html)
            widths.append(document.idealWidth())
        return math.ceil(max(widths)) + 4

    def _realign_isomon_row2_label(self):
        if not hasattr(self, 'isomon_iso_row2_lbl'):
            return
        row = self._isomon_live_row
        if row is None or row < 0 or row >= DeviceManager.MAX_DEVICES:
            self.isomon_iso_row2_lbl.setIndent(0)
            return
        dev = self._device_for_row(row)
        if dev is None:
            self.isomon_iso_row2_lbl.setIndent(0)
            return
        channel_count = int(getattr(dev, 'channels', 0))
        labels = self.device_analog_value_labels[row]
        if len(labels) <= channel_count:
            self.isomon_iso_row2_lbl.setIndent(0)
            return
        first_iso_lbl = labels[channel_count]
        if not first_iso_lbl.isVisible():
            self.isomon_iso_row2_lbl.setIndent(0)
            return
        x1 = first_iso_lbl.mapTo(self, QPoint(0, 0)).x()
        self.isomon_iso_row2_lbl.setIndent(0)
        row1_fields = tuple(first_iso_lbl.property('iso_fields'))
        row2_fields = ISO_LIVE_ROW_2_FIELDS
        available_width = max(
            0, self.width() - self.layout().contentsMargins().right() - x1 - 16)
        if self.isomon_debug_panel.isVisible():
            self.isomon_debug_panel.adjustSize()
            available_width = max(0, available_width - self.isomon_debug_panel.width() - 8)
        font_size = next((size for size in range(16, 3, -1)
                          if max(self._iso_row_fixed_width(first_iso_lbl, row1_fields, size),
                                 self._iso_row_fixed_width(self.isomon_iso_row2_lbl, row2_fields, size)) <= available_width), 4)
        for label in (first_iso_lbl, self.isomon_iso_row2_lbl):
            style = ANALOG_VALUE_FONT_STYLE if label.property('iso_valid') else ANALOG_VALUE_NO_DATA_STYLE
            style = style.replace('16px', f'{font_size}px')
            if label.styleSheet() != style:
                label.setStyleSheet(style)
            label.setProperty('iso_font_size', font_size)
        self._position_isomon_debug_panel()

    def _position_isomon_debug_panel(self):
        if not self.isomon_debug_panel.isVisible():
            return
        self.isomon_debug_panel.adjustSize()
        row = self._isomon_live_row
        if row is not None and 0 <= row < DeviceManager.MAX_DEVICES and self.isomon_iso_row2_lbl.isVisible():
            channel_count = int(getattr(self._device_for_row(row), 'channels', 0))
            labels = self.device_analog_value_labels[row]
            if len(labels) > channel_count:
                first_iso_lbl = labels[channel_count]
                pos = first_iso_lbl.mapTo(self, QPoint(0, 0))
                font_size = first_iso_lbl.property('iso_font_size') or 16
                right = pos.x() + max(
                    self._iso_row_fixed_width(first_iso_lbl, ISO_LIVE_ROW_1_FIELDS, font_size),
                    self._iso_row_fixed_width(self.isomon_iso_row2_lbl, ISO_LIVE_ROW_2_FIELDS, font_size))
                panel_x = right + 8
                if panel_x + self.isomon_debug_panel.width() > self.width() - 10:
                    row2_bottom = self.isomon_iso_row2_lbl.mapTo(
                        self, QPoint(0, self.isomon_iso_row2_lbl.height())).y()
                    panel_x = pos.x()
                    self.isomon_debug_panel.move(panel_x, row2_bottom + 4)
                else:
                    self.isomon_debug_panel.move(panel_x, pos.y())
                self.isomon_debug_panel.raise_()
                return
        pos = self.isomon_debug_chk.mapTo(self, QPoint(self.isomon_debug_chk.width() + 8, 0))
        self.isomon_debug_panel.move(pos)
        self.isomon_debug_panel.raise_()

    def _refresh_analog_values(self):
        iso_row2_visible = False
        for row in range(DeviceManager.MAX_DEVICES):
            dev = self._device_for_row(row)
            channel_count = int(getattr(dev, 'channels', 0)) if dev is not None else 0
            is_isomon = bool(dev and self._is_isomon_ip(getattr(dev, 'ip', '')))
            expected_labels = channel_count + (1 if is_isomon else 0)
            if len(self.device_analog_value_labels[row]) != expected_labels:
                self._rebuild_analog_value_row(row, channel_count)
            if channel_count == 0:
                continue
            valid = bool(dev and dev.last_analog_valid)
            for ch_idx, lbl in enumerate(self.device_analog_value_labels[row][:channel_count]):
                lbl.setVisible(not is_isomon)
                lbl.setText(self._format_analog_value(dev, ch_idx))
                if valid:
                    lbl.setStyleSheet(ANALOG_VALUE_FONT_STYLE)
                    lbl.setToolTip(f'Channel {ch_idx} live value (calibrated)')
                else:
                    lbl.setStyleSheet(ANALOG_VALUE_NO_DATA_STYLE)
                    lbl.setToolTip(f'Channel {ch_idx}: no live data')

            if is_isomon:
                iso_stream_enabled = bool(int(getattr(dev, 'stream_enable_mask', 0)) & ISOMON_STREAM_ENABLE_ISO_RESULT)
                iso_valid = bool(getattr(dev, 'iso_live_valid', False))
                iso_values = getattr(dev, 'iso_live_values', {}) or {}
                iso_tooltip = 'ISOMON PACKET_ISO_RESULT live values'
                if not iso_stream_enabled:
                    iso_tooltip = 'ISOMON PACKET_ISO_RESULT stream is disabled in FW (isomon_iso.enable in section 0x21 is 0)'
                elif not iso_valid:
                    iso_tooltip = 'ISOMON PACKET_ISO_RESULT stream enabled, waiting for first packet'
                for lbl in self.device_analog_value_labels[row][channel_count:]:
                    fields = lbl.property('iso_fields')
                    if not fields:
                        continue
                    lbl.setText(self._format_iso_row(tuple(fields), iso_values, iso_valid, dev))
                    lbl.setProperty('iso_plain_text', self._format_iso_plain_row(
                        tuple(fields), iso_values, iso_valid, dev))
                    lbl.setProperty('iso_valid', iso_valid)
                    lbl.setToolTip(iso_tooltip)

                row2_fields = ISO_LIVE_ROW_2_FIELDS
                self.isomon_iso_row2_lbl.setText(
                    self._format_iso_row(row2_fields, iso_values, iso_valid, dev))
                self.isomon_iso_row2_lbl.setProperty(
                    'iso_plain_text', self._format_iso_plain_row(
                        row2_fields, iso_values, iso_valid, dev))
                self.isomon_iso_row2_lbl.setProperty('iso_valid', iso_valid)
                self.isomon_iso_row2_lbl.setToolTip(iso_tooltip)
                self.isomon_iso_row2_lbl.setVisible(True)
                self._isomon_live_row = row
                iso_row2_visible = True

        if hasattr(self, 'isomon_iso_row2_lbl') and not iso_row2_visible:
            self.isomon_iso_row2_lbl.clear()
            self._isomon_live_row = None
            self.isomon_iso_row2_lbl.setVisible(False)
        elif iso_row2_visible:
            # First alignment now, second one after Qt finalises geometry for this pass.
            self._realign_isomon_row2_label()
            QTimer.singleShot(0, self._realign_isomon_row2_label)

    def _arm_grey_check(self):
        """Arm the deferred grey-out: over the next two GUI refreshes, grey the
        indicators only if no new packet arrives in between (see _update_plot). Lets a
        genuinely idle system grey out while a stopped one still receiving sporadic
        (e.g. test/spoofed) packets keeps colouring. A lone packet arriving long after
        the stop colours the indicators and they stay coloured until the next
        start + stop re-arms the check."""
        self._grey_pending = 2
        self._grey_baseline_rev = None

    def _reset_fault_bit(self, row:int, bit_idx:int):
        dev = self._device_for_row(row)
        if dev is None:
            self._logger.warning(f'No device mapped to row {row} for fault reset.')
            return
        mask = 1 << bit_idx
        if self.manager.reset_fault_state(ip=dev.ip, mask=mask):
            self._logger.info(f'Reset latched fault bit {bit_idx} on {dev.ip} (mask=0x{mask:04X})')
        else:
            self._logger.error(f'Reset latched fault bit {bit_idx} on {dev.ip} was not acknowledged (mask=0x{mask:04X})')

    def _update_defaults(self,text:str):
        try:
            if not ':' in text:
                return            
            ip, port = text.split(':')
            octs = ip.split('.')
            try:
                if not port:
                    port = self.default_cmd_port
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.connect((ip, port))
                my_ip = s.getsockname()[0]
                self._logger.debug(f'Detected local IP: {my_ip}')
                s.close()
            except socket.error as e:
                self._logger.debug(f'Can not detect local IP for {ip}:{port}, because of socket error "{e}", using default receiver address.')
                my_ip = None
            if len(octs) !=4 :
                return
            prefix = '.'.join(octs[:3])
            base = int(octs[3])
            port = self.default_cmd_port
            for i in range(1,DeviceManager.MAX_DEVICES):
                if self.device_checks[i].isChecked():
                    self.device_edits[i].setText(f'{prefix}.{base+i}:{port}')
            self.device_edits[0].setText(f'{prefix}.{base}:{port}')
            if my_ip is None:
                self.receiver_edit.setText(f'{prefix}.1:{DEFAULT_DATA_PORT}')
            else:
                self.receiver_edit.setText(f'{my_ip}:{DEFAULT_DATA_PORT}')
        except:
            pass

    def _apply_devices(self):
        for dialog in list(self._settings_dialogs.values()):
            dialog.close()
        if any(dialog.isVisible() for dialog in self._settings_dialogs.values()):
            return
        self.manager.clear()
        self.ax.clear()
        self.curves.clear()
        count = 0
        for row, (chk, le) in enumerate(zip(self.device_checks, self.device_edits)):
            if not chk.isChecked():
                continue
            txt = le.text().strip()
            if not txt:
                continue
            try:
                if ':' in txt:
                    ip, p = txt.split(':')
                    port = int(p)
                else:
                    ip = txt
                    port = self.default_cmd_port
                self.manager.add_device(ip,port)
                dev = self.manager.devices.get(ip)
                if dev is not None:
                    if row == CCU_DEVICE_INDEX:
                        dev.role = 'ccu'
                    elif row == ISOMON_DEVICE_INDEX:
                        dev.role = 'isomon'
                        dev.is_isomon = True
                    else:
                        dev.role = 'node'
                count += 1
            except:
                self._logger.warning(f'Bad entry: {txt}')
        self._refresh_fault_indicators()
        self._refresh_analog_values()
        self._discover_isomon_stream_rates()
        self._update_capture_limits()
        self._logger.info(f'Applied {count} devices')

    def _open_device_settings(self, row: int):
        address = self.device_edits[row].text().strip()
        ip = address.split(':', 1)[0] if address else ''
        device = self.manager.devices.get(ip)
        if device is None:
            QMessageBox.warning(
                self, 'Nastavení zařízení',
                'Nejprve nastavte adresu zařízení a klikněte na Apply Device List.')
            return
        existing = self._settings_dialogs.get(ip)
        if existing is not None:
            existing.show()
            existing.raise_()
            existing.activateWindow()
            return
        label = DEVICE_LABELS[row] if row < len(DEVICE_LABELS) else f'Device {row}'
        dialog = DeviceSettingsDialog(device, label, self)
        dialog.closed.connect(self._forget_device_settings)
        self._settings_dialogs[ip] = dialog
        dialog.show()

    def _forget_device_settings(self, ip: str):
        self._settings_dialogs.pop(ip, None)

    def _ping_all(self):
        for ip,ok in self.manager.ping_all().items():
            self._logger.info(f'Ping {ip}: ' + ('OK' if ok else 'FAIL'))
            for dch, de, dl in zip(self.device_checks, self.device_edits, self.device_labels):
                if not dch.isChecked():
                    dl.setStyleSheet("")
                    continue
                dev_ip = de.text().strip().split(':')[0]
                if dev_ip == ip:
                    dl.setStyleSheet('background-color: green' if ok else 'background-color: red')

    def _get_ids(self):
        for ip,info in self.manager.get_all_ids().items():
            self._logger.info(f'ID {ip}: ' + (
                f"FW {info['fw_id']} v{info['fw_ver_major']}.{info['fw_ver_minor']}; "
                f"channels={info['channels_count']}; faults={info.get('fault_state_count', 0)}; "
                f"latched={info.get('fault_latched_count', 0)}" if info else 'FAIL'))
        self._refresh_fault_indicators()
        self._refresh_analog_values()

    def _discover_isomon_stream_rates(self):
        stream_sec = fdds_alg_config.section_by_name('isomon', 'isomon_stream')
        iso_sec = fdds_alg_config.section_by_name('isomon', 'isomon_iso')
        if stream_sec is None or iso_sec is None:
            return
        for ip, dev in self.manager.devices.items():
            if dev.role != 'isomon':
                continue
            stream_enable_mask = ISOMON_STREAM_ENABLE_WIDE | ISOMON_STREAM_ENABLE_ISO_RESULT
            agg_count = 1
            avg_samples = int(ISOMON_ALG_SAMPLE_RATE_HZ)
            iso_enable = True
            try:
                hdr = dev.get_alg_config_section(0xFF)
                device_name = fdds_alg_config.device_for_tag(int(hdr.get('tag', 0))) if hdr else None
                if device_name != 'isomon':
                    self._logger.warning(f'ISOMON stream-rate discovery on {ip}: unexpected alg tag, keeping defaults.')
                    continue

                stream_raw = dev.get_alg_config_section(stream_sec.id)
                if stream_raw and len(stream_raw.get('body', b'')) >= stream_sec.size:
                    stream_cfg = stream_sec.unpack(stream_raw['body'])
                    stream_enable_mask = int(stream_cfg.get('stream_enable', stream_enable_mask))
                    agg_count = max(1, int(stream_cfg.get('agg_count', agg_count)))

                iso_raw = dev.get_alg_config_section(iso_sec.id)
                if iso_raw and len(iso_raw.get('body', b'')) >= iso_sec.size:
                    iso_cfg = iso_sec.unpack(iso_raw['body'])
                    avg_samples = max(1, int(iso_cfg.get('avg_samples', avg_samples)))
                    iso_enable = bool(int(iso_cfg.get('enable', 1)))

                # FW contract: WIDE channel layout comes from section 0x20, while
                # ISO_RESULT enable is controlled by isomon_iso.enable in section
                # 0x21. Keep a unified local mask for downstream stream handling.
                if iso_enable:
                    stream_enable_mask |= ISOMON_STREAM_ENABLE_ISO_RESULT
                else:
                    stream_enable_mask &= ~ISOMON_STREAM_ENABLE_ISO_RESULT

                dev._set_isomon_stream_config(stream_enable_mask, agg_count, avg_samples)
                self._logger.info(
                    f'ISOMON stream config {ip}: enable=0x{stream_enable_mask:02X}, iso_enable={int(iso_enable)}, '
                    f'agg_count={agg_count}, avg_samples={avg_samples}, wide_rate_hz={dev.stream_rate_hz[STREAM_WIDE]:.3f}, '
                    f'iso cadence=variable (PTP time window)')
                if (stream_enable_mask & ISOMON_STREAM_ENABLE_ISO_RESULT) == 0:
                    self._logger.warning(
                        f'ISOMON ISO_RESULT stream is disabled on {ip} (enable=0x{stream_enable_mask:02X}). '
                        f'Live ISO values will stay grey and ISO plots/counters remain empty until FW isomon_iso.enable (section 0x21) is set to 1.'
                    )
            except Exception as exc:
                self._logger.warning(f'ISOMON stream-rate discovery failed on {ip}: {exc}')

    def _get_digital_channels(self):
        for ip, chans in self.manager.get_digital_channels_all().items():
            if chans is None:
                self._logger.info(f'Digital channels {ip}: FAIL')
                continue
            desc = ', '.join(
                f"{i}:'{c['label']}'(" + ('C' if c['has_current'] else '') + ('L' if c['has_latched'] else '') + ')'
                for i, c in enumerate(chans))
            self._logger.info(f'Digital channels {ip}: count={len(chans)}; {desc}')
        self._refresh_fault_indicators()

    def _register_all(self):
        try:
            addr,pr=self.receiver_edit.text().split(':')
            self.manager.register_all(addr,int(pr))
            self._logger.info(f'Registered {addr}:{pr}')
        except:
            self._logger.warning('Bad receiver address')
    
    def _register_ccu(self):
        try:
            addr,pr=self.device_edits[CCU_DEVICE_INDEX].text().split(':')
            port=DEFAULT_DATA_PORT
            # The CCU is not registered on the ISOMON device (the CCU knows nothing about it).
            isomon_ip = self.device_edits[ISOMON_DEVICE_INDEX].text().strip().split(':')[0]
            self.manager.register_all(addr, port, exclude_ips=[isomon_ip])
            self._logger.info(f'Registered CCU {addr}:{port} on all nodes except ISOMON ({isomon_ip})')
        except:
            self._logger.warning('Bad receiver address')

    def _remove_all(self):
        try:
            addr,pr=self.receiver_edit.text().split(':')
            self.manager.remove_all(addr,int(pr))
            self._logger.info(f'Removed {addr}:{pr}')
        except:
            self._logger.warning('Bad receiver address')

    def _register_logger_all(self):
        try:
            addr,pr=self.receiver_edit.text().split(':')
            self.manager.register_logger_all(addr,int(pr))
            self._logger.info(f'Registered logger {addr}:{pr}')
        except:
            self._logger.warning('Bad logger receiver address')

    def _remove_logger_all(self):
        try:
            addr,pr=self.receiver_edit.text().split(':')
            self.manager.remove_logger_all(addr,int(pr))
            self._logger.info(f'Removed logger {addr}:{pr}')
        except:
            self._logger.warning('Bad logger receiver address')

    def _set_sampling_indicator(self, button: QPushButton | None, style: str | None = None):
        for b in (self.start_sampling_btn, self.start_sampling_trigger_btn):
            b.setStyleSheet("")

        self.sampling_indicator_button = button
        if button is None:
            self._sampling_phase_timer.stop()
            self._sampling_pretrigger_wait_timer.stop()
            self._sampling_phase_armed = False
            self._sampling_start_pending = False
            self._sampling_wait_for_pretrigger = False
            self._sampling_posttrigger_ms = 0
            return
        button.setStyleSheet(style or SAMPLING_INDICATOR_STYLE_RENDER)

    def _on_sampling_phase_timeout(self):
        self._sampling_phase_armed = False
        if self.sampling_indicator_button is None:
            return
        if self._sampling_start_pending:
            return
        self.sampling_indicator_button.setStyleSheet(SAMPLING_INDICATOR_STYLE_RENDER)

    def _arm_sampling_phase_timer_if_needed(self):
        if self.sampling_indicator_button is None:
            return
        if self._sampling_phase_armed:
            return
        if self._sampling_wait_for_pretrigger:
            return
        if self._sampling_start_pending:
            return
        delay_ms = max(0, int(self._sampling_posttrigger_ms))
        if ptp_mode.enabled:
            if ptp_mode.trigger_mode and ptp_mode.waiting_for_trigger:
                return
            if not any(dev.capture_active for dev in self.manager.devices.values()):
                return
        self._sampling_phase_armed = True
        self._sampling_phase_timer.start(delay_ms)

    def _ptp_pretrigger_ready(self, pretrigger_ms: int) -> bool:
        if pretrigger_ms <= 0:
            return True
        for _ip, dev in self.manager.devices.items():
            for stream_key in dev.active_capture_streams():
                if stream_key == STREAM_ISO_RESULT:
                    packets = dev._iso_ring_packets()
                    latest_ns = [timestamp for timestamp, _ in packets[-1:]]
                    for ring in dev.input_packet_rings.values():
                        for pkt in list(ring)[-1:]:
                            if len(pkt) >= 12:
                                sec, ns = struct.unpack_from('<II', pkt, 4)
                                latest_ns.append(sec * 1_000_000_000 + ns)
                    if not packets or packets[0][0] >= max(latest_ns) - pretrigger_ms * 1_000_000:
                        return False
                    continue
                needed = _packets_from_ms_ceil(pretrigger_ms, dev.stream_rate(stream_key))
                if needed <= 0:
                    continue
                ring = dev.input_packet_rings.get(stream_key)
                if ring is None:
                    return False
                # For streams such as WIDE, the ring can hold multiple packets with
                # the same order value (e.g. split channels). Pre-trigger windows are
                # sized in packet-order steps, so readiness must use unique orders.
                try:
                    available = len({dev.header_struct.unpack(pkt[:4])[1] for pkt in ring if len(pkt) >= 4})
                except Exception:
                    available = 0
                if available < needed:
                    return False
        return True

    def _retry_start_sampling_after_pretrigger_wait(self):
        if not self._sampling_wait_for_pretrigger:
            return
        if self.sampling_indicator_button is None:
            return
        self._start_sampling()

    def _stream_specs(self) -> List[Tuple[str, str, float]]:
        specs: List[Tuple[str, str, float]] = []
        for ip, dev in self.manager.devices.items():
            for stream_key in dev.active_capture_streams():
                if stream_key != STREAM_ISO_RESULT:
                    specs.append((ip, stream_key, dev.stream_rate(stream_key)))
        if not specs and not self.manager.devices:
            specs.append(('global', STREAM_DATA, float(PACKET_RATE_HZ)))
        return specs

    def _recompute_expected_stream_packets(self, pre_ms: int, post_ms: int):
        self.expected_by_stream = {}
        for ip, stream_key, rate_hz in self._stream_specs():
            pre_n = _packets_from_ms_ceil(pre_ms, rate_hz)
            post_n = _packets_from_ms_ceil(post_ms, rate_hz)
            exp_n = pre_n + post_n
            self.expected_by_stream[(ip, stream_key)] = exp_n
        for ip, dev in self.manager.devices.items():
            if STREAM_ISO_RESULT in dev.active_capture_streams():
                self.expected_by_stream[(ip, STREAM_ISO_RESULT)] = 0
        self.expected_samples = max(self.expected_by_stream.values(), default=0)

    def _clear_sampling_indicator_if_complete(self, received_counts: Dict[Tuple[str, str], int]):
        if self.sampling_indicator_button is None or not self.expected_by_stream:
            return
        if self._sampling_start_pending:
            # Button was just pressed and we are between clear_plot() and the
            # delayed start callback. Do not clear highlight in this prep phase.
            return
        if ptp_mode.enabled and ptp_mode.trigger_mode and ptp_mode.waiting_for_trigger:
            # Armed and waiting for trigger: capture_active is still False, so do
            # not clear the start button highlight yet.
            return
        if ptp_mode.enabled:
            if all(not dev.capture_active for dev in self.manager.devices.values()):
                self._set_sampling_indicator(None)
            return
        complete = True
        for key, expected in self.expected_by_stream.items():
            if expected <= 0:
                continue
            if int(received_counts.get(key, 0)) < int(expected):
                complete = False
                break
        if complete:
            self._set_sampling_indicator(None)

    def _posttrigger_limit_ms(self, pre_ms):
        specs = self._stream_specs()
        post_max_ms = []
        for _ip, _stream_key, rate_hz in specs:
            pre_packets = _packets_from_ms_ceil(pre_ms, rate_hz)
            available_packets = max(0, MAX_CAPTURE_PACKETS - pre_packets)
            post_max_ms.append(int((available_packets * 1000.0) // rate_hz))
        return max(0, min(post_max_ms) if post_max_ms else int(BUFFER_LENGTH_S * 1000) - pre_ms)

    def _update_capture_limits(self):
        """Cap trigger windows in ms so all active streams fit ring/buffer limits."""
        specs = self._stream_specs()
        pre_max_ms = min(
            (int((PTP_TRIGGER_RING_PACKETS * 1000.0) // rate_hz) for _, _, rate_hz in specs),
            default=int(BUFFER_LENGTH_S * 1000))
        pre_max_ms = max(0, pre_max_ms)
        self.pretrigger_spin.setRange(0, pre_max_ms)
        pre_ms = min(self.pretrigger_spin.value(), pre_max_ms)
        if pre_ms != self.pretrigger_spin.value():
            self.pretrigger_spin.setValue(pre_ms)

        self.sample_spin.setMaximum(self._posttrigger_limit_ms(pre_ms))

    def _apply_downsampling(self, *_):
        """Apply the GUI downsampling / clip-to-view settings to both plots.

        mode 'Off'        -> draw every point (no decimation).
        otherwise         -> setDownsampling(mode=<algo>) with either a fixed factor
                             (spinbox >= 1) or auto-decimation (spinbox == 0, auto=True).
        """
        mode = self.downsample_mode_combo.currentText().lower()
        factor = self.downsample_factor_spin.value()
        clip = self.clip_to_view_chk.isChecked()
        # The factor spinbox only makes sense for a fixed factor; grey it out for 'auto'
        # is handled by the user (0 == auto), so just translate the settings here.
        for plot in (self.ax, self.ax_result):
            if mode == 'off':
                plot.setDownsampling(ds=1, auto=False)
            elif factor <= 0:
                plot.setDownsampling(auto=True, mode=mode)
            else:
                plot.setDownsampling(ds=factor, auto=False, mode=mode)
            plot.setClipToView(clip)

    def _start_sampling(self):
        posttrigger_ms = self.sample_spin.value()
        pretrigger_ms = self.pretrigger_spin.value()
        self._sampling_posttrigger_ms = int(posttrigger_ms)
        self._recompute_expected_stream_packets(pretrigger_ms, posttrigger_ms)

        if ptp_mode.enabled:
            if not self._ptp_pretrigger_ready(pretrigger_ms):
                self._sampling_start_pending = True
                self._sampling_wait_for_pretrigger = True
                self._set_sampling_indicator(self.start_sampling_btn, SAMPLING_INDICATOR_STYLE_WAIT_PRETRIGGER)
                if not self._sampling_pretrigger_wait_timer.isActive():
                    self._sampling_pretrigger_wait_timer.start(SAMPLING_PRETRIGGER_WAIT_POLL_MS)
                return
            if self._sampling_wait_for_pretrigger:
                self._logger.info('PTP pretrigger ring filled, starting immediate sampling')
            self._sampling_wait_for_pretrigger = False
            self._sampling_start_pending = False
            self._set_sampling_indicator(self.start_sampling_btn, SAMPLING_INDICATOR_STYLE_ACTIVE)
            # Immediate software trigger: the click instant becomes t = 0. Pre-trigger
            # packets are replayed from the continuously buffered input ring and post-
            # trigger packets are captured live, so the record has the same length and
            # time layout (-pretrigger .. 0 .. +post) as 'Start Sampling on trigger'.
            self.manager.ptp_reset(keep_ring=True)
            ptp_mode.posttrigger_ms = int(posttrigger_ms)
            ptp_mode.pretrigger_ms = int(pretrigger_ms)
            # Legacy packet fields kept for compatibility with older code paths.
            ptp_mode.samples_awaited = _packets_from_ms_ceil(posttrigger_ms, PACKET_RATE_HZ)
            ptp_mode.pretrigger_packets = _packets_from_ms_ceil(pretrigger_ms, PACKET_RATE_HZ)
            ptp_mode.trigger_sample_num = 0
            ptp_mode.trigger_mode = True
            ptp_mode.immediate_trigger = True
            ptp_mode.waiting_for_trigger = True
            self._logger.info(f'Started PTP sampling (post_ms={posttrigger_ms}, pre_ms={pretrigger_ms})')
        else:
            self._sampling_wait_for_pretrigger = False
            self._sampling_start_pending = False
            leader_id=self.leader_buttons.checkedId()
            leader_ip = self.device_edits[leader_id].text().strip().split(':')[0]
            for i, (ip, dev) in enumerate(self.manager.devices.items()):
                if ip != leader_ip:
                    dev.start_sampling(posttrigger_ms)
                    self._logger.info(f'Start on follower {ip} (post_ms={posttrigger_ms})')
            if 0 <= leader_id < len(self.manager.devices):
                time.sleep(0.01)
                self.manager.devices[leader_ip].start_sampling(posttrigger_ms)
                self._logger.info(f'Start on leader {leader_ip} (post_ms={posttrigger_ms})')
            else:
                for ip, dev in self.manager.devices.items():
                    dev.start_sampling(posttrigger_ms)
                    self._logger.info(f'Start on {ip} (post_ms={posttrigger_ms})')

    def _start_sampling_on_trigger(self):
        self._sampling_start_pending = False
        posttrigger_ms = self.sample_spin.value()
        pretrigger_ms = self.pretrigger_spin.value()
        self._sampling_posttrigger_ms = int(posttrigger_ms)
        self._recompute_expected_stream_packets(pretrigger_ms, posttrigger_ms)

        if ptp_mode.enabled:
            # Keep the rolling pre-trigger ring (and the device packet counter, see
            # _start_new_sampling_on_trigger) so the pre-trigger window is filled
            # from the continuous stream that preceded arming.
            self.manager.ptp_reset(keep_ring=True)

            ptp_mode.waiting_for_trigger = True
            ptp_mode.trigger_mode = True
            ptp_mode.posttrigger_ms = int(posttrigger_ms)
            ptp_mode.pretrigger_ms = int(pretrigger_ms)
            # Legacy packet fields kept for compatibility with older code paths.
            ptp_mode.samples_awaited = _packets_from_ms_ceil(posttrigger_ms, PACKET_RATE_HZ)
            ptp_mode.pretrigger_packets = _packets_from_ms_ceil(pretrigger_ms, PACKET_RATE_HZ)

            self.manager.ptp_wait_trigger()
            self._logger.info(f'Wait trigger PTP sampling (post_ms={posttrigger_ms}, pre_ms={pretrigger_ms})')
        else:
            leader_id = self.leader_buttons.checkedId()
            leader_ip = self.device_edits[leader_id].text().strip().split(':')[0]
            for i, (ip, dev) in enumerate(self.manager.devices.items()):
                if ip != leader_ip:
                    dev.start_sampling(posttrigger_ms)
                    self._logger.info(f'Start on follower {ip} (post_ms={posttrigger_ms})')
            if 0 <= leader_id < len(self.manager.devices):
                self.manager.devices[leader_ip].start_sampling_trigger(posttrigger_ms)
                self._logger.info(f'Trigger on leader {leader_ip} (post_ms={posttrigger_ms})')
            else:
                for ip, dev in self.manager.devices.items():
                    dev.start_sampling(posttrigger_ms)
                    self._logger.info(f'Start on {ip} (post_ms={posttrigger_ms})')

    def _start_new_sampling(self):
        self._sampling_start_pending = True
        self._sampling_phase_timer.stop()
        self._sampling_phase_armed = False
        self._set_sampling_indicator(self.start_sampling_btn, SAMPLING_INDICATOR_STYLE_ACTIVE)
        # In PTP mode keep the device packet counter running so the pre-trigger ring
        # stays continuous with the live stream; only the legacy (non-PTP) path resets.
        if not ptp_mode.enabled:
            self._reset_counter()
        self.clear_plot()
        QTimer(self).singleShot(100, self._start_sampling)

    def _start_new_sampling_on_trigger(self):
        self._sampling_start_pending = True
        self._sampling_phase_timer.stop()
        self._sampling_phase_armed = False
        self._set_sampling_indicator(self.start_sampling_trigger_btn, SAMPLING_INDICATOR_STYLE_ACTIVE)
        # In PTP mode keep the device packet counter running so the pre-trigger ring
        # stays continuous with the live stream; only the legacy (non-PTP) path resets.
        if not ptp_mode.enabled:
            self._reset_counter()
        self.clear_plot()
        QTimer(self).singleShot(100, self._start_sampling_on_trigger)

    def _stop_sampling(self):
        self._sampling_start_pending = False
        self.manager.broadcast('stop_sampling')
        self._set_sampling_indicator(None)
        self._logger.info('Stopped all sampling')

    # ----- System startup/stop control + state monitoring ---------------------
    def _system_device_from_row(self, row_index: int):
        """Return the applied device matching the GUI row IP, or None."""
        if not (0 <= row_index < len(self.device_edits)):
            return None
        ip = self.device_edits[row_index].text().strip().split(':')[0]
        return self.manager.devices.get(ip) if ip else None

    def _system_ccu(self, warn: bool = True):
        """Return the CCU device (CCU_DEVICE_INDEX) or None, logging a warning."""
        dev = self._system_device_from_row(CCU_DEVICE_INDEX)
        if dev is None and warn:
            self._logger.warning('No CCU device available (apply devices first).')
        return dev

    def _system_isomon(self):
        """Return the ISOMON device (ISOMON_DEVICE_INDEX) or None if not applied."""
        return self._system_device_from_row(ISOMON_DEVICE_INDEX)

    def _device_ip_from_row(self, row_index: int) -> str:
        """Return IP configured in the given GUI device row, or empty string."""
        if not (0 <= row_index < len(self.device_edits)):
            return ''
        return self.device_edits[row_index].text().strip().split(':')[0]

    def _is_ccu_ip(self, ip: str) -> bool:
        return bool(ip) and ip == self._device_ip_from_row(CCU_DEVICE_INDEX)

    def _is_isomon_ip(self, ip: str) -> bool:
        return bool(ip) and ip == self._device_ip_from_row(ISOMON_DEVICE_INDEX)

    def _system_start_isomon(self):
        """Start standalone ISOMON and pre-open firewall pinholes for its traffic."""
        dev = self._system_isomon()
        if dev is None:
            return True, False

        if not dev.start_sampling(0):
            self._logger.error(f'Could not start standalone ISOMON {dev.ip} (no ACK).')
            self._set_device_status_color(dev.ip, SYSTEM_STATUS_COLOR_ERROR)
            return False, True

        self._logger.info(f'Standalone ISOMON started on {dev.ip}.')
        self._set_device_status_color(dev.ip, SYSTEM_STATUS_COLOR_BUSY)

        if self.manager.data_socket is None:
            self._logger.warning(f'Cannot open ISOMON firewall pinhole on {dev.ip}: data socket is not available.')
            return True, True

        silent = FIREWALL_PENETRATION != 'verbose'
        # Open both tuples from the data socket: data stream (data port) and sparse
        # logs/ACKs (command port).
        dev.ping(self.manager.data_socket, silent=silent, port=dev.data_port)
        dev.ping(self.manager.data_socket, silent=silent, port=dev.cmd_port)
        self._logger.info(f'Opened ISOMON firewall pinholes via data socket: data_port={dev.data_port}, cmd_port={dev.cmd_port}.')
        return True, True

    def _set_system_status(self, text, color=''):
        """Set the system status label text and background colour."""
        self.system_status_lbl.setText(text)
        style = 'font-family: monospace'
        if color:
            style += f'; background-color: {color}'
        self.system_status_lbl.setStyleSheet(style)
        # Drive the live indicators from the system status. A RUNNING/OK status lets
        # incoming packets colour them; any other status (stopped/idle/failed/stalled)
        # ARMS a deferred grey-out that only greys if data actually stopped (no new
        # packet across two refreshes, see _update_plot). This keeps a stopped-but-
        # still-fed system (e.g. test/spoofed faults) coloured, while a genuinely idle
        # one greys out. Armed only on an OK -> non-OK transition (one per stop).
        if color:
            ok = (color == SYSTEM_STATUS_COLOR_OK)
            if ok:
                self._grey_pending = 0          # cancel a pending grey; packets colour
            elif self._system_status_ok:        # OK -> non-OK transition: arm the check
                self._arm_grey_check()
            self._system_status_ok = ok

    def _system_state_color(self, state):
        """Map a startup-state code to its status-label colour."""
        if state == SYSTEM_STATE_IDLE:
            return SYSTEM_STATUS_COLOR_IDLE
        if state == SYSTEM_STATE_RUNNING:
            return SYSTEM_STATUS_COLOR_OK
        if state == SYSTEM_STATE_FAILED:
            return SYSTEM_STATUS_COLOR_ERROR
        return SYSTEM_STATUS_COLOR_BUSY

    def _system_refresh_state(self):
        """Query the CCU system state once and react to it (used after Apply config)."""
        dev = self._system_ccu()
        if dev is None:
            self._set_system_status('System: no CCU', SYSTEM_STATUS_COLOR_ERROR)
            return
        st = dev.get_system_state()
        if st is None:
            self._logger.warning('Could not read system state (no response from CCU).')
            self._set_system_status('System: state unknown (no response)', SYSTEM_STATUS_COLOR_BUSY)
            return
        state = st['startup_state']
        name = SYSTEM_STARTUP_STATE_NAMES.get(state, f'UNKNOWN({state})')
        self._logger.info(f'Current system state: {name}.')
        self._set_system_status(f'System: {name}', self._system_state_color(state))
        if state == SYSTEM_STATE_IDLE:
            # Idle: nothing running, ready to start.
            self._system_status_timer.stop()
            self._system_watchdog_timer.stop()
            self._system_stalled = False
        elif state == SYSTEM_STATE_RUNNING:
            # Already running: data should be flowing -> passive watchdog, no polling.
            self._logger.info('System already RUNNING; monitoring data flow.')
            now = time.monotonic()
            for d in self.manager.devices.values():
                if d.last_data_time == 0.0:
                    d.last_data_time = now
            self._system_status_timer.stop()
            self._system_stalled = False
            self._system_watchdog_timer.start()
        elif state == SYSTEM_STATE_FAILED:
            self._system_status_timer.stop()
            self._system_watchdog_timer.stop()
            self._system_report_failure(dev, st)
        else:
            # Startup in progress (PINGING..STARTING_MEASUREMENT): follow until done.
            self._logger.info('System startup in progress; following until RUNNING/FAILED.')
            self._system_watchdog_timer.stop()
            self._system_stalled = False
            self._system_poll_count = 0
            self._system_status_timer.start()

    def _system_start(self):
        ccu = self._system_ccu(warn=False)
        if ccu is not None:
            if not ccu.system_startup_start(0):
                self._logger.error(f'Start command not acknowledged by CCU {ccu.ip}.')
                self._set_system_status('System: start failed (no ACK)', SYSTEM_STATUS_COLOR_ERROR)
                return
            self._logger.info(f'Startup sequence started on CCU {ccu.ip}.')

            isomon_ok, isomon_present = self._system_start_isomon()
            if isomon_present and not isomon_ok:
                self._logger.warning('CCU startup started, but standalone ISOMON start failed.')

            self._set_system_status('System: starting...', SYSTEM_STATUS_COLOR_BUSY)
            self._system_watchdog_timer.stop()
            self._system_stalled = False
            self._system_poll_count = 0
            self._system_status_timer.start()
            return

        isomon_ok, isomon_present = self._system_start_isomon()
        if not isomon_present:
            self._set_system_status('System: no CCU and no ISOMON', SYSTEM_STATUS_COLOR_ERROR)
            return
        if not isomon_ok:
            self._set_system_status('System: ISOMON start failed (no ACK)', SYSTEM_STATUS_COLOR_ERROR)
            return

        # Standalone ISOMON path: no CCU startup state exists, so go directly to RUNNING.
        self._set_system_status('System: RUNNING (ISOMON standalone)', SYSTEM_STATUS_COLOR_OK)
        self._system_status_timer.stop()
        self._system_stalled = False
        self._system_watchdog_timer.start()

    def _system_stop(self):
        self._system_status_timer.stop()
        self._system_watchdog_timer.stop()
        self._system_stalled = False
        ccu = self._system_ccu(warn=False)
        isomon = self._system_isomon()
        ccu_ok = None

        if ccu is not None:
            ccu_ok = bool(ccu.system_stop())
            if ccu_ok:
                self._logger.info(f'Stop command sent to CCU {ccu.ip}.')
            else:
                self._logger.error(f'Stop command not acknowledged by CCU {ccu.ip}.')

        isomon_ok = None
        if isomon is not None:
            isomon_ok = bool(isomon.stop_sampling())
            if isomon_ok:
                self._logger.info(f'Stop command sent to standalone ISOMON {isomon.ip}.')
            else:
                self._logger.error(f'Stop command not acknowledged by standalone ISOMON {isomon.ip}.')

        if ccu is None and isomon is None:
            self._set_system_status('System: no CCU and no ISOMON', SYSTEM_STATUS_COLOR_ERROR)
            return

        if ((ccu_ok is not None and not ccu_ok) or (isomon_ok is not None and not isomon_ok)):
            self._set_system_status('System: stop failed (no ACK)', SYSTEM_STATUS_COLOR_ERROR)
            return

        self._set_system_status('System: stopped', SYSTEM_STATUS_COLOR_IDLE)

    def _system_poll_status(self):
        """Poll the CCU startup state until RUNNING or FAILED (FW-style)."""
        self._system_poll_count += 1
        if self._system_poll_count > SYSTEM_STATUS_POLL_MAX:
            self._system_status_timer.stop()
            self._logger.warning('Timeout waiting for system startup to complete.')
            self._set_system_status('System: start timeout', SYSTEM_STATUS_COLOR_ERROR)
            return
        dev = self._system_ccu()
        if dev is None:
            self._system_status_timer.stop()
            self._set_system_status('System: no CCU', SYSTEM_STATUS_COLOR_ERROR)
            return
        st = dev.get_system_state()
        if st is None:
            self._set_system_status('System: starting... (no response)', SYSTEM_STATUS_COLOR_BUSY)
            return
        state = st['startup_state']
        name = SYSTEM_STARTUP_STATE_NAMES.get(state, f'UNKNOWN({state})')
        self._set_system_status(f'System: {name}', self._system_state_color(state))
        if state == SYSTEM_STATE_RUNNING:
            self._system_status_timer.stop()
            self._logger.info('System is RUNNING.')
            # Data should flow now; stop polling and switch to a passive data-flow
            # watchdog that only reads state by command if data stops.
            now = time.monotonic()
            for d in self.manager.devices.values():
                if d.last_data_time == 0.0:
                    d.last_data_time = now
            self._system_stalled = False
            self._system_watchdog_timer.start()
        elif state == SYSTEM_STATE_FAILED:
            self._system_status_timer.stop()
            self._system_report_failure(dev, st)

    def _system_report_failure(self, dev, st):
        err = st['startup_error']
        err_name = SYSTEM_STARTUP_ERROR_NAMES.get(err, f'UNKNOWN({err})')
        culprit = 'CCU' if st['err_node'] == 0 else f"Node {st['err_node']}"
        self._logger.error(f'System startup FAILED: {err_name} (culprit: {culprit}).')
        self._set_system_status(f'System: FAILED - {err_name} ({culprit})', SYSTEM_STATUS_COLOR_ERROR)
        if err == SYSTEM_ERROR_CLOCK_FREQ:
            val = st['err_value']
            if val == 0:
                self._logger.error(f'  {culprit}: 0 Hz - NO CLOCK SIGNAL detected.')
            else:
                self._logger.error(f'  {culprit}: measured {val} Hz '
                                   f'(expected {SYSTEM_CLOCK_FREQ_MIN}..{SYSTEM_CLOCK_FREQ_MAX}).')
            self._logger.error(f'  CCU local clock: {st["freq_hz"]} Hz.')
        # Per-device diagnostics: acquisition freq + PTP lock + packet count.
        self._system_log_device_diagnostics()

    def _system_log_device_diagnostics(self):
        for idx, (ip, dev) in enumerate(self.manager.devices.items()):
            acq = dev.get_acquisition_state()
            if acq is None:
                self._logger.warning(f'  [dev{idx} {ip}] no acquisition state (no response).')
                continue
            freq = acq['freq_hz']
            if freq == 0:
                verdict = '0 Hz (NO CLOCK)'
            elif freq < SYSTEM_CLOCK_FREQ_MIN:
                verdict = f'{freq} Hz (TOO LOW)'
            elif freq > SYSTEM_CLOCK_FREQ_MAX:
                verdict = f'{freq} Hz (TOO HIGH)'
            else:
                verdict = f'{freq} Hz (OK)'
            self._logger.info(f'  [dev{idx} {ip}] freq={verdict}, ptp_locked={acq["ptp_sync_locked"]}, '
                              f'packets={acq["packets"]}, flags=0x{acq["state_flags"]:04X}')

    def _system_watchdog(self):
        """After RUNNING: only read system state by command if data stops flowing."""
        if not self.manager.devices:
            return
        now = time.monotonic()
        stalled = []
        for idx, (ip, dev) in enumerate(self.manager.devices.items()):
            age = (now - dev.last_data_time) if dev.last_data_time else None
            if age is None or age > SYSTEM_DATA_STALL_TIMEOUT_S:
                stalled.append((idx, ip))
        if not stalled:
            if self._system_stalled:
                self._system_stalled = False
                self._logger.info('Data flow restored on all devices.')
                self._set_system_status('System: RUNNING', SYSTEM_STATUS_COLOR_OK)
                for ip in self.manager.devices:
                    self._set_device_status_color(ip, SYSTEM_STATUS_COLOR_OK)
            return
        if self._system_stalled:
            return  # already diagnosing this stall; wait for recovery
        self._system_stalled = True
        stalled_ips = [ip for _, ip in stalled]
        for ip in stalled_ips:
            self._set_device_status_color(ip, SYSTEM_STATUS_COLOR_BUSY)
        names = ', '.join(f'dev{idx} ({ip})' for idx, ip in stalled)
        self._logger.warning(f'Data stopped from: {names}. Diagnosing...')
        # FW-side view (informative): read the CCU system state.
        dev = self._system_ccu()
        st = dev.get_system_state() if dev is not None else None
        self._system_diag_keep_status = False
        if st is None:
            self._logger.error('  System state: no response from CCU.')
            self._system_stall_status_base = 'System: data stalled'
        else:
            state = st['startup_state']
            name = SYSTEM_STARTUP_STATE_NAMES.get(state, f'UNKNOWN({state})')
            self._system_stall_status_base = f'System: data stalled - state {name}'
            if state == SYSTEM_STATE_FAILED:
                self._system_report_failure(dev, st)
                self._system_diag_keep_status = True
            else:
                self._logger.warning(f'  System state: {name}, packets={st["packets"]}, '
                                     f'CCU clock={st["freq_hz"]} Hz.')
        if not self._system_diag_keep_status:
            self._set_system_status(f'{self._system_stall_status_base} (diagnosing...)', SYSTEM_STATUS_COLOR_ERROR)
        # Per-device receiver-registration + firewall diagnostic (async chain).
        self._system_diag_pending = set(stalled_ips)
        self._system_diag_firewall = False
        self._system_diag_unresponsive = False
        self._system_diagnose_stalled(stalled_ips)

    def _device_data_fresh(self, dev):
        """True if the device has produced data within the stall timeout."""
        return bool(dev.last_data_time) and (time.monotonic() - dev.last_data_time) <= SYSTEM_DATA_STALL_TIMEOUT_S

    def _set_device_status_color(self, ip, color):
        """Colour the top-left 'Device n' label whose IP matches, to signal its state."""
        for de, dl in zip(self.device_edits, self.device_labels):
            if de.text().strip().split(':')[0] == ip:
                dl.setStyleSheet(f'background-color: {color}' if color else '')
                break

    def _flash_device_trigger(self, ip):
        """Briefly flash the matching 'Device n' label blue when a trigger packet arrives."""
        for de, dl in zip(self.device_edits, self.device_labels):
            if de.text().strip().split(':')[0] != ip:
                continue
            timer = getattr(dl, '_trigger_timer', None)
            if timer is None:
                timer = QTimer(self)
                timer.setSingleShot(True)
                timer.timeout.connect(lambda dl=dl: dl.setStyleSheet(getattr(dl, '_trigger_base_style', '')))
                dl._trigger_timer = timer
            if not timer.isActive():
                dl._trigger_base_style = dl.styleSheet()
            dl.setStyleSheet(TRIGGER_FLASH_STYLE)
            timer.start(TRIGGER_FLASH_MS)
            break

    def _system_diagnose_stalled(self, stalled_ips):
        """Diagnose devices that stopped sending data: receiver registration, then firewall."""
        for ip in stalled_ips:
            dev = self.manager.devices.get(ip)
            if dev is not None:
                self._system_diag_register(dev)

    def _system_diag_complete(self, dev):
        """Mark one device's diagnosis as done; when all finish, drop the (diagnosing...) tag."""
        self._system_diag_pending.discard(dev.ip)
        if self._system_diag_pending:
            return  # other devices are still being diagnosed
        if self._system_diag_keep_status:
            return  # a more specific status (e.g. FAILED) is already shown
        if self._system_diag_unresponsive:
            self._set_system_status('System: data stalled - device unresponsive', SYSTEM_STATUS_COLOR_ERROR)
        elif self._system_diag_firewall:
            self._set_system_status('System: data stalled - firewall blocking data socket', SYSTEM_STATUS_COLOR_ERROR)
        elif any(not self._device_data_fresh(d) for d in self.manager.devices.values()):
            self._set_system_status(self._system_stall_status_base, SYSTEM_STATUS_COLOR_ERROR)
        # else: data resumed on all devices; the watchdog will restore RUNNING on its next tick.

    def _system_diag_register(self, dev):
        # Step 1: check whether SCADA is registered as a data receiver on this device.
        try:
            addr, pr = self.receiver_edit.text().split(':')
            want = (addr, int(pr))
        except Exception:
            self._logger.warning(f'[{dev.ip}] Bad receiver address; cannot check registration.')
            QTimer(self).singleShot(0, lambda d=dev: self._system_diag_after_register(d))
            return
        recv = dev.get_receivers(RECEIVER_TYPE_DATA)
        if recv is None:
            # No reply to GET_RECEIVERS -> device is in an incorrect/unresponsive state.
            # Stop here: a data-socket firewall test makes no sense and firewall is not the main issue.
            self._logger.error(f'[{dev.ip}] GET_RECEIVERS failed -> device unresponsive/incorrect state; '
                               f'skipping firewall test (firewall not the likely cause).')
            self._system_diag_unresponsive = True
            self._set_device_status_color(dev.ip, SYSTEM_STATUS_COLOR_ERROR)
            self._system_diag_complete(dev)
            return
        elif want in recv['active']:
            self._logger.info(f'[{dev.ip}] Already registered as data receiver {want[0]}:{want[1]} '
                              f'(active={recv["active"]}); skipping re-registration.')
            self._system_diag_after_register(dev, was_registered=True)
            return
        else:
            self._logger.info(f'[{dev.ip}] Not registered as data receiver (active={recv["active"]}) '
                              f'-> registering {want[0]}:{want[1]}.')
            dev.register_receiver(*want)
        QTimer(self).singleShot(SYSTEM_DIAG_WAIT_MS, lambda d=dev: self._system_diag_after_register(d))

    def _system_diag_after_register(self, dev, was_registered=False):
        if self._device_data_fresh(dev):
            if not was_registered:
                self._logger.info(f'[{dev.ip}] Data resumed after registration -> was not registered as receiver.')
            else:
                self._logger.info(f'[{dev.ip}] Data resumed.')
            self._set_device_status_color(dev.ip, SYSTEM_STATUS_COLOR_OK)
            self._system_diag_complete(dev)
            return
        # Step 2: firewall test - ping out of the data socket (unless disabled).
        if FIREWALL_PENETRATION == 'off':
            self._logger.info(f'[{dev.ip}] Still no data; firewall penetration disabled (off) -> '
                              f'not testing the data socket, treating stall as a genuine/correct state.')
            self._set_device_status_color(dev.ip, SYSTEM_STATUS_COLOR_ERROR)
            self._system_diag_complete(dev)
            return
        silent = FIREWALL_PENETRATION != 'verbose'
        ping_kind = 'silent' if silent else 'verbose'
        self._logger.info(f'[{dev.ip}] Still no data -> {ping_kind} ping via data socket to data port {dev.data_port} (firewall test).')
        dev.last_ack_time = 0.0
        t0 = time.monotonic()
        dev.ping(self.manager.data_socket, silent=silent, port=dev.data_port)
        QTimer(self).singleShot(SYSTEM_DIAG_WAIT_MS, lambda d=dev, t=t0: self._system_diag_after_ping(d, t))

    def _system_diag_after_ping(self, dev, t0):
        if self._device_data_fresh(dev):
            self._logger.info(f'[{dev.ip}] Data resumed after firewall ping.')
            self._set_device_status_color(dev.ip, SYSTEM_STATUS_COLOR_OK)
        elif dev.last_ack_time >= t0:
            self._logger.info(f'[{dev.ip}] Data socket reachable (ping ACK received) but still no data '
                              f'-> stall is a genuine/correct state.')
            self._set_device_status_color(dev.ip, SYSTEM_STATUS_COLOR_ERROR)
        else:
            self._logger.error(f'[{dev.ip}] No ping ACK on data socket -> firewall is likely blocking '
                               f'incoming packets on the data socket.')
            self._system_diag_firewall = True
            self._set_device_status_color(dev.ip, SYSTEM_STATUS_COLOR_ERROR)
        self._system_diag_complete(dev)

    def _reset_counter(self):
        #self.manager.broadcast('reset_counter')
        self.manager.reset_counter()
        self._logger.info('Reset counter on all devices')
        self.last_order.clear()

    def _reset_fault_state(self):
        if self.manager.reset_fault_state():
            self._logger.info('Reset latched faults on CCU')
        else:
            self._logger.error('Reset latched faults command not acknowledged by CCU')

    def _force_trigger(self):
        #self.manager.broadcast('force_trigger')
        #self._logger.info('Force trigger on all devices')
        #leader_id = self.leader_buttons.checkedId()
        #leader_ip = self.device_edits[leader_id].text().strip().split(':')[0]
        self.manager.force_trigger()

    def _penetrate_firewall(self):
        self._logger.info('Trying to penetrate firewall')
        self.manager.penetrate_firewall(False)

    def _firewall_keepalive(self):
        """Keep the firewall pinhole open for the device log stream (PACKET_LOG).

        The firmware delivers logs to SCADA's data socket but sends them FROM the device
        COMMAND port, so the firewall (which keys on both endpoints' ports) does not
        cover them with the data stream's pinhole. Re-send a ping out of the data socket
        to the device command port whenever a device has been silent (no data/log/ACK)
        for FIREWALL_KEEPALIVE_TIMEOUT_S; the ping's ACK (or any real packet) refreshes
        last_recv_time, so an actively streaming device is skipped. Gated by
        FIREWALL_PENETRATION: 'off' disables it, 'verbose' makes the ping non-silent
        (visible in the device log), otherwise the ping is silent."""
        if FIREWALL_PENETRATION == 'off':
            return
        if not self.manager.devices or self.manager.data_socket is None:
            return
        now = time.monotonic()
        silent = FIREWALL_PENETRATION != 'verbose'
        for dev in self.manager.devices.values():
            if dev.last_recv_time and (now - dev.last_recv_time) < FIREWALL_KEEPALIVE_TIMEOUT_S:
                continue
            dev.ping(self.manager.data_socket, silent=silent, port=dev.cmd_port)
    
    def _reset_devices(self):
        self._logger.info('Reset devices')
        #self.manager.broadcast('reset_device')
        for i, (ip, dev) in enumerate(self.manager.devices.items()):
            if i == 0:
                dev.reset_device()
            else:
                QTimer(self).singleShot(2000, dev.reset_device)

    def _get_clock_config(self):
        cfgs = self.manager.get_clock_config_all()
        for k in self.device_clock_settings:
            k.blockSignals(True)
        for ip, cfg in cfgs.items():
            if cfg is None:
                self._logger.warning(f"Clock config for {ip}: not available")
                continue
            active, stored = cfg
            for i, edit in enumerate(self.device_edits):
                line_ip = edit.text().strip().split(':')[0]
                if line_ip == ip:
                    self.device_clock_settings[i].setCurrentIndex(active)
                    break
            self._logger.info(f"Clock config for {ip}: active={active:02X}, stored={stored:02X}")
        for k in self.device_clock_settings:
            k.blockSignals(False)

    def _save_clock_config(self, confirmed=False):
        if not confirmed:
            reply = QMessageBox.question(self, "Save?",
                                        "Do you really want to save clock configuration to EEPROM?",
                                        QMessageBox.Yes | QMessageBox.No)
            if reply != QMessageBox.Yes:
                return
            
        for row in range(DeviceManager.MAX_DEVICES):
            if not self.device_checks[row].isChecked():
                continue
            ip = self.device_edits[row].text().strip().split(':')[0]
            dev = self.manager.devices.get(ip)
            if dev is not None:
                dev.set_clock_ctrl(clock_ctrl=self.device_clock_settings[row].currentIndex(), save=True)

    def _get_trigger_config(self):
        cfgs = self.manager.get_trigger_config_all()
        widgets = self.device_trigger_settings + self.device_trigger_holdoff
        for k in widgets:
            k.blockSignals(True)
        for ip, cfg in cfgs.items():
            if cfg is None:
                self._logger.warning(f"Trigger config for {ip}: not available")
                continue
            config_byte, holdoff_ns = cfg
            for i, edit in enumerate(self.device_edits):
                line_ip = edit.text().strip().split(':')[0]
                if line_ip == ip:
                    self.device_trigger_settings[i].setCurrentIndex(trigger_byte_to_index(config_byte))
                    self.device_trigger_holdoff[i].setValue(int(holdoff_ns // 1000))
                    break
            self._logger.info(f"Trigger config for {ip}: byte={config_byte:02X}, holdoff={holdoff_ns} ns")
        for k in widgets:
            k.blockSignals(False)

    def _update_trigger_settings(self, row: int):
        """Compose trigger config from combo+holdoff and apply (RAM only)."""
        txt = self.device_edits[row].text().strip()
        if not txt:
            self._logger.warning(f'[TriggerCtrl] Row {row}: no IP set')
            return
        ip = txt.split(':')[0]
        dev = self.manager.devices.get(ip)
        if not dev:
            self._logger.warning(f'[TriggerCtrl] {ip}: device not applied yet')
            return
        index = self.device_trigger_settings[row].currentIndex()
        config_byte = trigger_index_to_byte(index)
        holdoff_ns = self.device_trigger_holdoff[row].value() * 1000
        dev.set_trigger_config(config_byte=config_byte, holdoff_ns=holdoff_ns, save=False)
        self._logger.info(
            f'[TriggerCtrl] {ip}: {TRIGGER_SETTINGS[index]} ({config_byte:02X}), holdoff={holdoff_ns} ns command sent'
        )

    def _save_trigger_config(self, confirmed=False):
        if not confirmed:
            reply = QMessageBox.question(self, "Save?",
                                        "Do you really want to save trigger configuration to EEPROM?",
                                        QMessageBox.Yes | QMessageBox.No)
            if reply != QMessageBox.Yes:
                return
        for row in range(DeviceManager.MAX_DEVICES):
            if not self.device_checks[row].isChecked():
                continue
            ip = self.device_edits[row].text().strip().split(':')[0]
            dev = self.manager.devices.get(ip)
            if dev is not None:
                config_byte = trigger_index_to_byte(self.device_trigger_settings[row].currentIndex())
                holdoff_ns = self.device_trigger_holdoff[row].value() * 1000
                dev.set_trigger_config(config_byte=config_byte, holdoff_ns=holdoff_ns, save=True)

    def _debug_btn_style(self, state: bool | None) -> str:
        """Red/green/gray colouring for the ISOMON debug buttons, matching the
        digital fault-output indicator convention (gray = unknown state)."""
        if state is None:
            color, text_color = DEBUG_BTN_COLOR_UNKNOWN, 'black'
        elif state:
            color, text_color = DEBUG_BTN_COLOR_ON, 'white'
        else:
            color, text_color = DEBUG_BTN_COLOR_OFF, 'white'
        return (
            'QPushButton {'
            f'background-color: {color}; color: {text_color}; border: 1px solid #555; '
            'min-width: 56px; padding: 2px 4px;'
            '}'
        )

    def _toggle_isomon_debug_panel(self, checked: bool):
        self.isomon_debug_panel.setVisible(checked)
        if checked:
            self._realign_isomon_row2_label()
            QTimer.singleShot(0, self._realign_isomon_row2_label)
            self._poll_isomon_alg_enable()
            self._refresh_isomon_debug_pins()
            self._isomon_debug_alg_timer.start()
        else:
            self._isomon_debug_alg_timer.stop()
            self._realign_isomon_row2_label()

    def _poll_isomon_alg_enable(self):
        """Query isomon_iso.enable (CMD_GET_ALG_CONFIG) and colour the ALG button."""
        dev = self._system_isomon()
        state = dev.get_isomon_alg_iso_enable() if dev is not None else None
        self._isomon_alg_enable_state = state
        self.isomon_alg_enable_btn.setStyleSheet(self._debug_btn_style(state))
        if dev is None:
            tip = 'ISOMON device not applied yet.'
        elif state is None:
            tip = 'ISOMON isolation-monitoring algorithm: unknown state (read failed).'
        else:
            tip = f"ISOMON isolation-monitoring algorithm (ALG_SEC_ISOMON_ISO): {'enabled' if state else 'disabled'}. Click to toggle."
        self.isomon_alg_enable_btn.setToolTip(tip)

    def _toggle_isomon_alg_enable(self):
        dev = self._system_isomon()
        if dev is None:
            self._logger.warning('ISOMON debug: no ISOMON device applied.')
            return
        current = dev.get_isomon_alg_iso_enable()
        if current is None:
            self._logger.warning(f'ISOMON debug: failed to read algorithm enable state on {dev.ip}.')
            self._poll_isomon_alg_enable()
            return
        ok = dev.set_isomon_alg_iso_enable(not current)
        if not ok:
            self._logger.warning(f'ISOMON debug: failed to set algorithm enable={not current} on {dev.ip}.')
        else:
            self._logger.info(f'ISOMON debug: algorithm enable set to {not current} on {dev.ip}.')
        self._poll_isomon_alg_enable()

    def _refresh_isomon_debug_pins(self):
        """Colour the AGPIO0..4 buttons from the live WIDE-packet agpio_bits snapshot
        (no CMD round-trip needed; the level is already streamed with every packet)."""
        if not self.isomon_debug_panel.isVisible():
            return
        dev = self._system_isomon()
        for idx, btn in enumerate(self.isomon_agpio_btns):
            if dev is not None and dev.last_agpio_valid:
                level = bool((dev.last_agpio_bits >> idx) & 1)
                btn.setStyleSheet(self._debug_btn_style(level))
                btn.setToolTip(f'ISOMON AGPIO{idx}: level={int(level)} (live). Click to toggle.')
            else:
                btn.setStyleSheet(self._debug_btn_style(None))
                btn.setToolTip(f'ISOMON AGPIO{idx}: no live data yet. Click to toggle.')

    def _toggle_isomon_agpio(self, idx: int):
        dev = self._system_isomon()
        if dev is None:
            self._logger.warning('ISOMON debug: no ISOMON device applied.')
            return
        current = (dev.last_agpio_bits >> idx) & 1 if dev.last_agpio_valid else dev.gpio_diag_agpio(idx)
        if current is None:
            self._logger.warning(f'ISOMON debug: failed to read AGPIO{idx} on {dev.ip}.')
            return
        new_level = dev.gpio_diag_agpio(idx, value=0 if current else 1)
        if new_level is None:
            self._logger.warning(f'ISOMON debug: failed to set AGPIO{idx} on {dev.ip}.')
            return
        dev.last_agpio_bits = (dev.last_agpio_bits & ~(1 << idx)) | ((new_level & 1) << idx)
        dev.last_agpio_valid = True
        self._refresh_isomon_debug_pins()
        self._logger.info(f'ISOMON debug: AGPIO{idx} set to {new_level} on {dev.ip}.')

    def clear_plot(self):
        for dev in self.manager.devices.values():
            with dev.buffer.lock:
                dev.buffer.time.clear()
                for dq in dev.buffer.signal: dq.clear()
                for dq in dev.buffer.error: dq.clear()
                dev.buffer.ptp.clear()
                dev.buffer.result_fault_state.clear()
                dev.buffer.result_fault_latched.clear()
                dev.buffer.result_parity_errors.clear()
                dev.buffer.result_crc_error_mask.clear()
                for dq in dev.buffer.wide_sums: dq.clear()
                for dq in dev.buffer.wide_present: dq.clear()
                dev.buffer.wide_agg_counts.clear()
                dev.buffer.wide_agpio_bits.clear()
                dev.buffer.iso_time.clear()
                dev.buffer.iso_ptp.clear()
                for ring in dev.buffer.iso_u.values(): ring.clear()
                for ring in dev.buffer.iso_r.values(): ring.clear()
                dev.buffer.iso_fault_state.clear()
                dev.buffer.iso_fault_latched.clear()
        self.ax.clear()
        self.curves.clear()

        #if hasattr(self, 'ax_result'):
        self.ax_result.clear()
        self.ax_result_curves.clear()
        self.ax_iso_r.clear()
        self.ax_iso_r_curves.clear()

        self._sort_state.clear()
        self._update_plot(force=True)
        self._logger.info('Graf cleaned')
    
    def save_measurement(self):
        self._save_measurement(show_dialog=True)

    def _save_measurement(self, show_dialog):
        try:
            measurement_nr = int(self.measurement_number_edit.text())
        except ValueError:
            if show_dialog:
                QMessageBox.warning(self, "Saving error", "Measurement number is invalid.")
                return
            raise APIError(400, 'invalid_measurement_number', 'Measurement number must be an integer')

        try:
            dir_path = 'RICE_mereni'
            os.makedirs(dir_path, exist_ok=True)

            file_name = os.path.join(dir_path, str(measurement_nr).zfill(4))
            files = self.save_data(file_prefix=file_name, strict=True)

        except Exception as e:
            self._logger.exception("Measurement save failed")
            if show_dialog:
                QMessageBox.critical(
                    self,
                    "Measurement was not saved correctly",
                    f"Saving failed:\n{e}"
                )
                return
            raise

        measurement_nr += 1
        self.measurement_number_edit.setText(str(measurement_nr))
        return files

        #QMessageBox.information(
        #    self,
        #    "Measurement saved",
        #    "Saved files:\n" + "\n".join(files)
        #)

    def _identity_from_loaded_id(self, dev: Device) -> dict:
        """Extract FW/HW identity and FW build metadata for calibration export."""
        info = getattr(dev, 'info', None) or {}
        fw_info = dev.get_fw_info() or {}
        identity = {}

        fw = {}
        fw_id = fw_info.get('fw_id', info.get('fw_id'))
        fw_major = fw_info.get('fw_ver_major', info.get('fw_ver_major'))
        fw_minor = fw_info.get('fw_ver_minor', info.get('fw_ver_minor'))
        build_number = fw_info.get('build_number')
        build_date = fw_info.get('build_time')
        build_author = fw_info.get('built_by')
        if fw_id is not None:
            fw['id'] = int(fw_id)
        if fw_major is not None:
            fw['major'] = int(fw_major)
        if fw_minor is not None:
            fw['minor'] = int(fw_minor)
        if build_number is not None:
            fw['build_number'] = int(build_number)
        if build_date:
            fw['build_date'] = str(build_date)
        if build_author:
            fw['build_author'] = str(build_author)
        if fw:
            identity['fw'] = fw

        hw_digital = {}
        hw_id = info.get('hw_id')
        hw_major = info.get('hw_ver_major')
        hw_minor = info.get('hw_ver_minor')
        if hw_id is not None:
            hw_digital['id'] = int(hw_id)
        if hw_major is not None:
            hw_digital['major'] = int(hw_major)
        if hw_minor is not None:
            hw_digital['minor'] = int(hw_minor)
        if hw_digital:
            identity['hw_digital'] = hw_digital

        hw_analog = {}
        adc_hw_id = info.get('adc_hw_id')
        adc_major = info.get('adc_ver_major')
        adc_minor = info.get('adc_ver_minor')
        if adc_hw_id is not None:
            hw_analog['id'] = int(adc_hw_id)
        if adc_major is not None:
            hw_analog['major'] = int(adc_major)
        if adc_minor is not None:
            hw_analog['minor'] = int(adc_minor)
        if hw_analog:
            identity['hw_analog'] = hw_analog

        return identity

    def _calibration_from_loaded_id(self, dev: Device) -> dict:
        """Build calibration snapshot from data currently loaded in SCADA."""
        if dev.role == 'isomon' or dev.is_isomon:
            calibration = dev.get_calibration(source=0)
            if calibration is None:
                raise RuntimeError(f'Zařízení {dev.ip}: nelze načíst ISOMON kalibraci.')
            if not calibration.get('isomon_resistors'):
                raise RuntimeError(
                    f'Zařízení {dev.ip}: odpověď neobsahuje kalibrační rezistory ISOMON.')
            return calibration

        info = getattr(dev, 'info', None)
        if dev.role != 'ccu' and (not info or 'channels' not in info):
            info = dev.get_id()
        is_ccu = dev.role == 'ccu' or (
            info is not None and int(info.get('fw_id', -1)) == 0)
        if is_ccu:
            node_slots = []
            for device_idx in range(GATHERING_DEVICES):
                channels = dev.get_ccu_calibration(device_idx)
                if channels is None:
                    detail = getattr(dev, 'last_ack_error', None) or 'Neplatná odpověď CCU.'
                    raise RuntimeError(
                        f'Zařízení {dev.ip}: nepodařilo se načíst kalibraci CCU slotu '
                        f'{device_idx}: {detail}')
                node_slots.append({
                    'device_idx': device_idx,
                    'channels': channels,
                })
            return {
                'source': 0,
                'channels': [],
                'calibration_info': None,
                'origin': 'ccu_cached_node_ids',
                'node_slots': node_slots,
            }

        if not info or 'channels' not in info:
            raise RuntimeError(f'Zařízení {dev.ip} nemá načtené ID/kalibraci.')

        channels = []
        for ch in info.get('channels', []):
            unit = ch.get('unit', '')
            if isinstance(unit, bytes):
                unit = unit.decode('utf-8', errors='replace')
            unit = str(unit).rstrip('\x00')
            channels.append({
                'unit': unit,
                'offset': float(ch.get('offset', 0.0)),
                'gain': float(ch.get('gain', 1.0)),
            })

        return {
            'source': 0,
            'channels': channels,
            'calibration_info': None,
            'origin': 'scada_loaded_id',
        }

    def _read_alg_config_snapshot(self, dev: Device) -> dict:
        """Read current algorithm sections in utils/alg_config.py export format."""
        prefetched = {}
        hdr = dev.get_alg_config_section(0xFF)
        if hdr is None:
            detail = getattr(dev, 'last_alg_config_error', None) or 'Chybí platná odpověď.'
            role = getattr(dev, 'role', None)
            probe_devices = list(fdds_alg_config.DEVICE_TABLES)
            if role in probe_devices:
                probe_devices.remove(role)
                probe_devices.insert(0, role)
            probe_errors = []
            for probe_device in probe_devices:
                probe = min(
                    fdds_alg_config.sections_for_device(probe_device),
                    key=lambda section: section.size)
                candidate = dev.get_alg_config_section(probe.id)
                if (candidate is not None
                        and fdds_alg_config.device_for_tag(candidate['tag']) == probe_device):
                    hdr = candidate
                    prefetched[probe.id] = candidate
                    self._logger.warning(
                        f'Zařízení {dev.ip}: čtení celého alg_config (0xFF) selhalo: {detail} '
                        f'Pokračuji po sekcích, typ {probe_device}, sekce '
                        f'{probe.name} (0x{probe.id:02X}).')
                    break
                probe_detail = (getattr(dev, 'last_alg_config_error', None)
                                or 'Odpověď neodpovídá očekávanému typu zařízení.')
                probe_errors.append(
                    f'{probe_device}/{probe.name} (0x{probe.id:02X}): {probe_detail}')
            if hdr is None and probe_errors:
                detail += ' Záložní čtení sekcí: ' + '; '.join(probe_errors)
            if hdr is None:
                raise RuntimeError(
                    f'Zařízení {dev.ip}: nelze načíst hlavičku alg_config '
                    f'(GET_ALG_CONFIG={int(CMD.GET_ALG_CONFIG)}, sekce 0xFF). {detail}')

        tag = int(hdr.get('tag', 0))
        schema = int(hdr.get('schema', 0))
        device_name = fdds_alg_config.device_for_tag(tag)
        if device_name is None:
            body = hdr.get('body', b'')
            # Unknown FW tag (e.g. ISOMON-private schema): keep the raw blob so
            # the snapshot still contains the full on-device configuration.
            return {
                'device': 'unknown',
                'tag': tag,
                'schema': schema,
                'source': 'current',
                'sections': {},
                'raw_blob_hex': body.hex(),
                'note': f'unknown alg_config tag 0x{tag:04X}',
            }

        sections_out = {}
        missing_sections = []
        section_errors = {}
        for sec in fdds_alg_config.sections_for_device(device_name):
            res = prefetched.get(sec.id)
            if res is None:
                res = dev.get_alg_config_section(sec.id)
            if res is None:
                missing_sections.append(sec.name)
                section_errors[sec.name] = (
                    getattr(dev, 'last_alg_config_error', None) or 'Chybí platná odpověď.')
                continue
            body = res.get('body', b'')
            if len(body) < sec.size:
                missing_sections.append(sec.name)
                section_errors[sec.name] = (
                    f'Sekce 0x{sec.id:02X}: přijato {len(body)} B, minimum je {sec.size} B '
                    f'(tag=0x{res.get("tag", 0):04X}, schema={res.get("schema", 0)}).')
                continue
            sections_out[sec.name] = sec.unpack(body)

        if not sections_out:
            raise RuntimeError(
                f'Zařízení {dev.ip}: nepodařilo se načíst žádnou alg_config sekci. '
                + '; '.join(f'{name}: {detail}' for name, detail in section_errors.items()))

        if missing_sections:
            self._logger.warning(
                f'Zařízení {dev.ip}: chybějící/nesouhlasné alg_config sekce: {", ".join(missing_sections)} '
                + '; '.join(f'{name}: {detail}' for name, detail in section_errors.items()))

        out = {
            'device': device_name,
            'tag': tag,
            'schema': schema,
            'source': 'current',
            'sections': sections_out,
        }
        if missing_sections:
            out['missing_sections'] = missing_sections
            out['section_errors'] = section_errors
        return out

    def _save_calibration_bundle(self, path=None):
        requested_path = path is not None
        if not self.manager.devices:
            if path is not None:
                raise APIError(409, 'no_devices', 'No devices are currently applied')
            QMessageBox.warning(self, 'Save calibration', 'Nejsou aplikovaná žádná zařízení.')
            return

        os.makedirs('RICE_mereni', exist_ok=True)
        if path is None:
            default_name = datetime.now().strftime('RICE_mereni/calibration_%Y%m%d_%H%M%S.json')
            path, _ = QFileDialog.getSaveFileName(self, 'Save calibration + alg config', default_name,
                                                  'JSON Files (*.json)')
            if not path:
                return

        try:
            devices_out = []
            read_errors = []
            for ip, dev in self.manager.devices.items():
                try:
                    cal = self._calibration_from_loaded_id(dev)
                    alg = self._read_alg_config_snapshot(dev)
                    identity = self._identity_from_loaded_id(dev)
                except Exception as exc:
                    self._logger.exception(f'Calibration/config read failed for {ip}')
                    if requested_path:
                        raise
                    read_errors.append({'ip': ip, 'error': str(exc)})
                    continue
                devices_out.append({
                    'ip': ip,
                    'cmd_port': int(dev.cmd_port),
                    'identity': identity,
                    'calibration': cal,
                    'alg_config': alg,
                })

            if read_errors:
                details = '\n\n'.join(f"{item['ip']}: {item['error']}" for item in read_errors)
                if not devices_out:
                    QMessageBox.critical(
                        self, 'Save calibration',
                        f'Čtení selhalo u všech zařízení. Soubor nebyl uložen.\n\n{details}')
                    return
                dialog = QMessageBox(self)
                dialog.setIcon(QMessageBox.Warning)
                dialog.setWindowTitle('Save calibration')
                dialog.setText(
                    f'Čtení selhalo u {len(read_errors)} zařízení.\n'
                    f'Uložit zbývající zařízení ({len(devices_out)})?\n\n{details}')
                save_button = dialog.addButton('Uložit zbytek', QMessageBox.AcceptRole)
                discard_button = dialog.addButton('Zahodit zbytek', QMessageBox.RejectRole)
                dialog.setDefaultButton(discard_button)
                dialog.setEscapeButton(discard_button)
                dialog.exec_()
                if dialog.clickedButton() is not save_button:
                    return

            payload = {
                'format': 'fdds_scada_calibration_alg_config_v1',
                'created_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                'app': {
                    'name': APPLICATION_NAME,
                    'version': APPLICATION_VERSION,
                },
                'devices': devices_out,
            }
            if read_errors:
                payload['read_errors'] = read_errors

            with open(path, 'w', encoding='utf-8') as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
                f.write('\n')

            self._logger.info(f'Saved calibration+alg config JSON: {path}')
            return path
        except Exception as e:
            self._logger.exception('Calibration/config save failed')
            if requested_path:
                raise
            QMessageBox.critical(self, 'Save calibration', f'Uložení selhalo:\n{e}')

    def save_data(self, file_prefix=None, strict=True):
        if not file_prefix:
            path, _ = QFileDialog.getSaveFileName(self, 'Save Data', '', 'CSV Files (*.csv)')
            if not path:
                return
            base = path.rstrip('.csv')
        else:
            base = file_prefix

        files = []

        if not self.manager.devices:
            raise RuntimeError("Nejsou aplikovaná žádná zařízení.")

        for idx, (ip, dev) in enumerate(self.manager.devices.items()):
            fname = f"{base}_dev{idx}.csv"

            with dev.buffer.lock:
                # Read the per-sample columns as numpy arrays (one contiguous copy)
                # instead of materialising python lists up front; the expensive
                # per-element python conversion is deferred until after the window
                # trim below, so only the kept rows are ever turned into python ints.
                times_a = np.asarray(dev.buffer.time)
                ptp_a = np.asarray(dev.buffer.ptp)
                result_fault_state = list(dev.buffer.result_fault_state)
                result_fault_latched = list(dev.buffer.result_fault_latched)
                result_parity_errors = list(dev.buffer.result_parity_errors)
                result_crc_error_mask = list(dev.buffer.result_crc_error_mask)
                wide_agpio_bits = list(dev.buffer.wide_agpio_bits)
                wide_agg_counts = list(dev.buffer.wide_agg_counts)
                wide_sums = [list(s) for s in dev.buffer.wide_sums]
                wide_present = [list(p) for p in dev.buffer.wide_present]
                iso_time_a = np.asarray(dev.buffer.iso_time, dtype=np.int64)
                iso_ptp_a = np.asarray(dev.buffer.iso_ptp, dtype=np.int64)
                iso_u_a = {name: np.asarray(dev.buffer.iso_u[name], dtype=np.float32) for name in ISO_U_FIELDS}
                iso_r_a = {name: np.asarray(dev.buffer.iso_r[name], dtype=np.float32) for name in ISO_R_FIELDS}
                iso_fault_state_a = np.asarray(dev.buffer.iso_fault_state, dtype=np.int32)
                iso_fault_latched_a = np.asarray(dev.buffer.iso_fault_latched, dtype=np.int32)

            # CCU devices carry per-result-packet metadata; nodes leave these empty.
            has_result_meta = bool(result_crc_error_mask)
            has_wide_meta = bool(wide_agpio_bits)
            csv_channels = dev.result_channels if has_result_meta else dev.channels
            signals_a = [np.asarray(dev.buffer.signal[c + 1]) for c in range(csv_channels)]

            # Node buffers store one sample per row (5 us step); the CCU result buffer
            # stores one result packet per row (1 ms step).
            time_scale = PACKET_PERIOD if has_result_meta else SAMPLING_PERIOD

            # Align CSV time so the trigger sample is at t = 0 (matches the plot).
            stream_key = STREAM_RESULT if has_result_meta else (STREAM_WIDE if has_wide_meta else STREAM_DATA)
            _tsi = dev.trigger_sample_index(stream_key)
            time_zero_s = _tsi * SAMPLING_PERIOD if _tsi is not None else 0.0
            # Same window trim as the plot: keep exactly pre+post packets. Trim by
            # integer sample/packet number relative to the trigger so every device
            # yields the same count regardless of PTP float rounding.
            _pre = int(dev.pretrigger_packets_by_stream.get(stream_key, 0))
            _expected = int(dev.capture_expected_by_stream.get(stream_key, 0))
            _post = max(0, _expected - _pre)
            _trim_window = _tsi is not None and _post > 0
            _n_lo, _n_hi, result_time_zero_s = _capture_window_bounds(
                _tsi, _pre, _post, result_rows=has_result_meta)
            if result_time_zero_s is not None:
                # Result rows sit on the 1 ms packet grid; zero on the trigger packet.
                time_zero_s = result_time_zero_s

            if strict and len(times_a) == 0 and iso_ptp_a.size == 0:
                raise RuntimeError(f"Zařízení {ip} nemá žádná data k uložení.")

            lengths = [len(times_a), len(ptp_a), *(len(s) for s in signals_a)]
            if has_result_meta:
                lengths += [len(result_fault_state), len(result_fault_latched), len(result_parity_errors), len(result_crc_error_mask)]
            if has_wide_meta:
                lengths += [len(wide_agpio_bits), len(wide_agg_counts)]
                lengths += [len(s) for s in wide_sums]
                lengths += [len(p) for p in wide_present]
            row_count = min(lengths)

            if strict and row_count == 0 and iso_ptp_a.size == 0:
                raise RuntimeError(f"Zařízení {ip} má prázdný buffer.")

            tmp_name = fname + ".tmp"

            # Truncate every column to the common row count, then apply the same
            # window trim as the plot in a single vectorised pass over numpy arrays.
            times_a = times_a[:row_count]
            ptp_a = ptp_a[:row_count]
            signals_a = [s[:row_count] for s in signals_a]
            if has_wide_meta:
                wide_agpio_bits = wide_agpio_bits[:row_count]
                wide_agg_counts = wide_agg_counts[:row_count]
                wide_sums = [s[:row_count] for s in wide_sums]
                wide_present = [p[:row_count] for p in wide_present]
            if _trim_window:
                keep = (times_a >= _n_lo) & (times_a < _n_hi)
            else:
                keep = np.ones(row_count, dtype=bool)
            t_shift_a = times_a * time_scale - time_zero_s

            with open(tmp_name, 'w', newline='') as f:
                w = csv.writer(f)
                if has_result_meta:
                    ch_headers = [f'ch{c}' for c in range(csv_channels)]
                elif has_wide_meta:
                    # WIDE export stores only integer sums (no calibrated channels).
                    ch_headers = [f'ch{c}' for c in range(len(wide_sums))]
                else:
                    # Analog channels: append the calibrated unit in the same
                    # '[unit]' format as the plot legend (skip the '-' placeholder).
                    ch_headers = []
                    for c in range(csv_channels):
                        unit = dev.analog_units[c] if c < len(dev.analog_units) else ''
                        ch_headers.append(f'ch{c} [{unit}]' if unit and unit != '-' else f'ch{c}')
                header = ['time', 'ptp_ns'] + ch_headers
                if has_result_meta:
                    n_fault = GATHERING_DEVICES
                    n_parity = GATHERING_DEVICES * ACQUISITION_CHANNELS
                    header += [f'fault_state{d}' for d in range(n_fault)]
                    header += [f'fault_latched{d}' for d in range(n_fault)]
                    header += [f'parity_n{p // ACQUISITION_CHANNELS}c{p % ACQUISITION_CHANNELS}' for p in range(n_parity)]
                    header += ['crc_error_mask']
                if has_wide_meta:
                    header += ['agg_count', 'agpio_bits']
                w.writerow(header)

                if has_result_meta:
                    # Result rows carry per-packet metadata tuples (few rows, 1 ms
                    # grid): expand them in a small python loop over the kept indices.
                    # The time column uses the same fixed 6-decimal format as the
                    # node path so all saved CSVs read with an aligned time column.
                    t_shift_list = t_shift_a.tolist()
                    ptp_list = ptp_a.tolist()
                    sig_lists = [s.tolist() for s in signals_a]
                    rows = []
                    for i in np.nonzero(keep)[0].tolist():
                        row = [sig_lists[ch][i] for ch in range(csv_channels)]
                        row += list(result_fault_state[i])
                        row += list(result_fault_latched[i])
                        row += list(result_parity_errors[i])
                        row += [result_crc_error_mask[i]]
                        rows.append(['%.6f' % t_shift_list[i], ptp_list[i], *row])
                    w.writerows(rows)
                else:
                    # Node path (the large 2.2M-row case): format each row with a
                    # single % template and bulk-write -- ~1.6x faster than
                    # csv.writer. The time column uses a fixed 6-decimal format
                    # (microsecond resolution; the sample step is 5 us) so the
                    # column stays aligned and easy to read by hand. csv's default
                    # line terminator is '\r\n', matched here.
                    t_shift_list = t_shift_a[keep].tolist()
                    ptp_list = ptp_a[keep].tolist()
                    sig_lists = [s[keep].tolist() for s in signals_a]
                    
                    if has_wide_meta:
                        # For WIDE data, export only integer sums as chX columns,
                        # then append agg_count and agpio_bits metadata.
                        # Some FW variants send POS/NEG in separate packets with the
                        # same logical timestamp/PTP time. Merge those rows so one CSV
                        # row always contains all channel values for that sample step.
                        wide_sums_arr = [np.array(s) for s in wide_sums]
                        wide_present_arr = [np.array(p, dtype=bool) for p in wide_present]
                        wide_sums_kept = [s[keep].tolist() for s in wide_sums_arr]
                        wide_present_kept = [p[keep].tolist() for p in wide_present_arr]
                        wide_agg_counts_kept = np.array(wide_agg_counts)[keep].tolist()
                        wide_agpio_bits_kept = np.array(wide_agpio_bits)[keep].tolist()
                        times_kept = times_a[keep].tolist()
                        
                        if t_shift_list:
                            # Merge split-channel rows by logical sample key.
                            merged_rows = []
                            merged_index = {}
                            for i in range(len(t_shift_list)):
                                key = (int(times_kept[i]), int(ptp_list[i]))
                                row_idx = merged_index.get(key)
                                if row_idx is None:
                                    row_idx = len(merged_rows)
                                    merged_index[key] = row_idx
                                    merged_rows.append({
                                        'time': float(t_shift_list[i]),
                                        'ptp': int(ptp_list[i]),
                                        'ch': [0] * len(wide_sums_kept),
                                        'present': [False] * len(wide_sums_kept),
                                        'agg': int(wide_agg_counts_kept[i]),
                                        'agpio': int(wide_agpio_bits_kept[i]),
                                    })

                                row = merged_rows[row_idx]
                                row['agg'] = max(int(row['agg']), int(wide_agg_counts_kept[i]))
                                row['agpio'] = int(wide_agpio_bits_kept[i])
                                for ch_idx in range(len(wide_sums_kept)):
                                    present = bool(wide_present_kept[ch_idx][i]) if ch_idx < len(wide_present_kept) else True
                                    if present:
                                        row['ch'][ch_idx] = int(wide_sums_kept[ch_idx][i])
                                        row['present'][ch_idx] = True

                            # Template: time, ptp_ns, ch0, ch1, ..., agg_count, agpio_bits
                            tmpl = '%.6f,' + ','.join(['%d'] * (len(wide_sums) + 3))
                            rows = []
                            for merged in merged_rows:
                                row = [merged['time'], merged['ptp']]
                                row.extend(merged['ch'])
                                row.append(merged['agg'])
                                row.append(merged['agpio'])
                                rows.append(row)
                            lines = [tmpl % tuple(row) for row in rows]
                            f.write('\r\n'.join(lines))
                            f.write('\r\n')
                    else:
                        if t_shift_list:
                            tmpl = '%.6f,' + ','.join(['%d'] * (csv_channels + 1))
                            lines = [tmpl % row for row in zip(t_shift_list, ptp_list, *sig_lists)]
                            f.write('\r\n'.join(lines))
                            f.write('\r\n')

                f.flush()
                os.fsync(f.fileno())

            os.replace(tmp_name, fname)
            files.append(fname)

            if strict and os.path.getsize(fname) == 0:
                raise RuntimeError(f"Soubor {fname} je prázdný.")

            # PACKET_ISO_RESULT export into a dedicated CSV file.
            iso_lengths = [
                int(iso_time_a.size),
                int(iso_ptp_a.size),
                *(int(v.size) for v in iso_u_a.values()),
                *(int(v.size) for v in iso_r_a.values()),
                int(iso_fault_state_a.size),
                int(iso_fault_latched_a.size),
            ]
            iso_row_count = min(iso_lengths) if iso_lengths else 0
            if iso_row_count > 0:
                iso_time_a = iso_time_a[:iso_row_count]
                iso_ptp_a = iso_ptp_a[:iso_row_count]
                iso_u_a = {k: v[:iso_row_count] for k, v in iso_u_a.items()}
                iso_r_a = {k: v[:iso_row_count] for k, v in iso_r_a.items()}
                iso_fault_state_a = iso_fault_state_a[:iso_row_count]
                iso_fault_latched_a = iso_fault_latched_a[:iso_row_count]

                iso_time_shift_s, iso_keep = dev.iso_capture_rows(iso_ptp_a)
                iso_time_list = iso_time_shift_s.tolist()
                iso_ptp_list = iso_ptp_a[iso_keep].tolist()
                iso_u_lists = {k: v[iso_keep].tolist() for k, v in iso_u_a.items()}
                iso_r_lists = {k: v[iso_keep].tolist() for k, v in iso_r_a.items()}
                iso_fault_state_list = iso_fault_state_a[iso_keep].tolist()
                iso_fault_latched_list = iso_fault_latched_a[iso_keep].tolist()

                iso_name = f"{base}_dev{idx}_iso_result.csv"
                iso_tmp_name = iso_name + ".tmp"
                with open(iso_tmp_name, 'w', newline='') as f_iso:
                    w_iso = csv.writer(f_iso)
                    iso_header = ['time', 'ptp_ns', *ISO_U_FIELDS, *ISO_R_FIELDS, 'fault_state', 'fault_latched']
                    w_iso.writerow(iso_header)
                    for i in range(len(iso_time_list)):
                        row = ['%.6f' % iso_time_list[i], int(iso_ptp_list[i])]
                        row.extend(float(iso_u_lists[name][i]) for name in ISO_U_FIELDS)
                        row.extend(float(iso_r_lists[name][i]) for name in ISO_R_FIELDS)
                        row.append(int(iso_fault_state_list[i]))
                        row.append(int(iso_fault_latched_list[i]))
                        w_iso.writerow(row)
                    f_iso.flush()
                    os.fsync(f_iso.fileno())

                os.replace(iso_tmp_name, iso_name)
                files.append(iso_name)

                if strict and os.path.getsize(iso_name) == 0:
                    raise RuntimeError(f"Soubor {iso_name} je prázdný.")

        #png_data = f"{base}_data.png"
        #exporter_data = pyqtgraph.exporters.ImageExporter(self.ax)
        #exporter_data.export(png_data)

        png_name = f"{base}.png"
        # Export celé GUI části s oběma grafy pod sebou.
        # On some systems grab() can leave the viewport visually stale until
        # the next input event, so flush paints before grabbing and force a
        # repaint right after saving.
        self.plot_widget.viewport().repaint()
        QApplication.processEvents()
        if USE_OPENGL:
            # QWidget.grab() may return a white image with OpenGL-backed paint
            # engines on some drivers. Capture the native widget window instead.
            screen = QApplication.screenAt(self.plot_widget.mapToGlobal(self.plot_widget.rect().center()))
            if screen is None:
                screen = QApplication.primaryScreen()
            pixmap = screen.grabWindow(int(self.plot_widget.winId())) if screen is not None else self.plot_widget.grab()
        else:
            pixmap = self.plot_widget.grab()
        if not pixmap.save(png_name, "PNG"):
            raise RuntimeError(f"Nepodařilo se uložit obrázek {png_name}.")

        self.plot_widget.viewport().update()
        self.plot_widget.update()
        self._update_plot(force=True)
        QApplication.processEvents()

        if strict:
            if not os.path.exists(png_name):
                raise RuntimeError(f"Nepodařilo se vytvořit obrázek {png_name}.")
            if os.path.getsize(png_name) == 0:
                raise RuntimeError(f"Obrázek {png_name} je prázdný.")
        
        files.append(png_name)

        self._logger.info('Saved data: ' + ', '.join(files))
        return files
        
    def _update_plot(self, force=False):
        # Deferred grey-out after a stop/stall transition (armed by _arm_grey_check):
        # wait two GUI refreshes and grey the indicators only if no new packet arrived
        # in between, so a stopped system still fed sporadic (e.g. test/spoofed)
        # packets keeps colouring while a genuinely idle one greys out.
        if self._grey_pending:
            total_rev = sum(dev.live_revision for dev in self.manager.devices.values())
            if self._grey_baseline_rev is None:
                # First refresh after arming: snapshot the received-packet counter
                # (trailing packets from just before the stop settle into it here).
                self._grey_baseline_rev = total_rev
                self._grey_pending -= 1
            else:
                # Second refresh: if no packet arrived since the snapshot, grey out.
                if total_rev == self._grey_baseline_rev:
                    for dev in self.manager.devices.values():
                        dev.last_fault_valid = False
                        dev.last_analog_valid = False
                    self._live_revisions = None  # force the refresh below to redraw
                self._grey_pending = 0
        # Indicators/labels reflect the latest LIVE fault/analog values, which update
        # on every incoming packet even when nothing is being appended to the plot
        # buffer (e.g. PTP mode waiting for a trigger). Refresh them whenever a new
        # packet bumped live_revision, independently of the plot's buffer.revision skip.
        live_revisions = {ip: dev.live_revision for ip, dev in self.manager.devices.items()}
        if force or self._live_revisions != live_revisions:
            self._live_revisions = live_revisions
            self._refresh_fault_indicators()
            self._refresh_analog_values()
            self._refresh_isomon_debug_pins()
        if self._system_status_ok:
            for ip, dev in self.manager.devices.items():
                if self._device_data_fresh(dev):
                    self._set_device_status_color(ip, SYSTEM_STATUS_COLOR_OK)
        self._arm_sampling_phase_timer_if_needed()
        # Skip the (expensive) full redraw when no device buffer has changed since the
        # last frame -- e.g. a trigger / "start new sampling" capture is complete and
        # already holds all the data it asked for, even though the system keeps running
        # and sending. Every append bumps buffer.revision; a changed set of devices or
        # force=True (used after clear_plot) also redraws.
        revisions = {ip: dev.buffer.revision for ip, dev in self.manager.devices.items()}
        if not force and self._plot_revisions == revisions:
            return
        self._plot_revisions = revisions
        lines = []
        received_counts: Dict[Tuple[str, str], int] = {}
        #for (ip, dev) in self.manager.devices.items():
        for dev_index, (ip, dev) in enumerate(self.manager.devices.items()):
            buf = dev.buffer
            if not buf.time and not buf.iso_time:
                continue
            iso_received = None
            with buf.lock:
                # Data processing
                if not self._is_ccu_ip(ip):
                    idx0 = np.asarray(buf.signal[0])
                    # Sort the per-sample buffer by time so a late/replayed packet
                    # around the trigger cannot draw a zig-zag at the pre/post
                    # boundary. The column is append-only and only locally reordered,
                    # so this is done incrementally (new tail + overlap) and returns
                    # None whenever the data is already ordered (the common case).
                    order_perm, self._sort_state[ip] = plot_sort_order(
                        idx0, self._sort_state.get(ip))
                    idx = idx0.astype(float)
                    tsi = dev.trigger_sample_index(STREAM_WIDE if self._is_isomon_ip(ip) else STREAM_DATA)
                    if tsi is not None:
                        # Shift so the trigger sample sits at t = 0 (per-sample, on
                        # the unified buffer rather than per packet).
                        idx -= tsi
                    if order_perm is not None:
                        idx = idx[order_perm]
                    stream_key = STREAM_WIDE if self._is_isomon_ip(ip) else STREAM_DATA
                    pre_packets = int(dev.pretrigger_packets_by_stream.get(stream_key, 0))
                    expected_packets = int(dev.capture_expected_by_stream.get(stream_key, 0))
                    post_packets = max(0, expected_packets - pre_packets)
                    if tsi is not None:
                        trim = int(np.searchsorted(idx, -pre_packets * SAMPLES_PER_PACKET, side='left'))
                    else:
                        trim = 0
                    # Cut the tail of the extra packet so exactly the requested
                    # post-trigger window is shown (samples_awaited packets).
                    if tsi is not None and post_packets > 0:
                        trim_end = int(np.searchsorted(idx, post_packets * SAMPLES_PER_PACKET, side='left'))
                    else:
                        trim_end = len(idx)
                    idx_i64 = idx.astype(np.int64, copy=False)
                    pkt_bins = np.floor_divide(idx_i64, SAMPLES_PER_PACKET)
                    received_full = int(np.unique(pkt_bins).size)
                    x_all = idx[trim:trim_end] * SAMPLING_PERIOD
                    avgs = [0] * dev.channels
                    for ch in range(dev.channels):
                        key = (ip, ch)

                        #y = np.array(buf.signal[ch + 1])[-len(x):]
                        raw = np.array(buf.signal[ch + 1], dtype=float)
                        if order_perm is not None:
                            raw = raw[order_perm]
                        raw = raw[trim:trim_end]
                        x_ch = x_all
                        if self._is_isomon_ip(ip):
                            present = np.asarray(list(buf.wide_present[ch]), dtype=bool)
                            if order_perm is not None and present.size == len(order_perm):
                                present = present[order_perm]
                            present = present[trim:trim_end]
                            if present.size == raw.size:
                                raw = raw[present]
                                x_ch = x_all[present]
                            if x_ch.size > 1:
                                # Duplicate x for a channel can still occur; keep
                                # the last point at each time step.
                                _, rev_pos = np.unique(x_ch[::-1], return_index=True)
                                keep = (x_ch.size - 1 - rev_pos)
                                keep.sort()
                                x_ch = x_ch[keep]
                                raw = raw[keep]
                        # Kalibrace z ID paketu
                        gain = 1.0
                        offset = 0.0
                        unit = ""
                        if hasattr(dev, "info"):
                            try:
                                gain = dev.info["channels"][ch]["gain"]
                                offset = dev.info["channels"][ch]["offset"]
                                # Unit is decoded to a str once in parse_id_packet.
                                unit = str(dev.info["channels"][ch]["unit"])
                            except Exception:
                                pass
                        if key not in self.curves:
                            pen = pg.mkPen(Plotter.Colors[len(self.curves)], width=2)
                            curve_name = f'{ip}[{ch}]'
                            if unit:
                                curve_name += f' [{unit}]'
                            self.curves[key] = self.ax.plot(pen=pen, name=curve_name)
                        # Přepočet pouze pro zobrazení
                        if gain == 1.0 and offset == 0.0:
                            y = raw
                        else:
                            y = raw * gain
                            y += offset

                        tail = y[-min(len(y), SAMPLES_PER_PACKET * DEFAULT_AVG_LEN_MS):]
                        avgs[ch] = float(np.nanmean(tail)) if np.any(~np.isnan(tail)) else 0.0
                        self.curves[key].setData(x_ch, y)
                
                    # Error calculation: only the most recent packet's worth of
                    # per-sample parity counts is shown, so read just that tail
                    # instead of materialising the whole (multi-million) ring.
                    errs = ','.join(str(int(buf.error[c].tail(SAMPLES_PER_PACKET).sum(dtype=np.int64)))
                                    for c in range(dev.channels))

                    # ISOMON digital (AGPIO) traces come from WIDE metadata. Draw
                    # them on the result pane also when no CCU/result packets exist.
                    if self._is_isomon_ip(ip):
                        agpio_bits_rows = np.asarray(list(buf.wide_agpio_bits), dtype=np.uint8)
                        if order_perm is not None and agpio_bits_rows.size == len(order_perm):
                            agpio_bits_rows = agpio_bits_rows[order_perm]
                        if agpio_bits_rows.size:
                            agpio_bits_rows = agpio_bits_rows[trim:trim_end]
                            x_agpio = x_all
                            if x_agpio.size > 1 and agpio_bits_rows.size == x_agpio.size:
                                _, rev_pos = np.unique(x_agpio[::-1], return_index=True)
                                keep = (x_agpio.size - 1 - rev_pos)
                                keep.sort()
                                x_agpio = x_agpio[keep]
                                agpio_bits_rows = agpio_bits_rows[keep]
                            center = (bin(WIDE_AGPIO_DISPLAY_MASK & 0xFF).count('1') - 1) / 2.0
                            offset_step = 0.05
                            series_idx = 0
                            for bit_idx in range(8):
                                if not (WIDE_AGPIO_DISPLAY_MASK & (1 << bit_idx)):
                                    continue
                                curve_key = ("agpio", bit_idx)
                                curve_name = f'AGPIO{bit_idx}'
                                if curve_key not in self.ax_result_curves:
                                    color = Plotter.Colors[len(self.ax_result_curves) % len(Plotter.Colors)]
                                    self.ax_result_curves[curve_key] = self.ax_result.plot(pen=color, name=curve_name)
                                y_bits = ((agpio_bits_rows >> bit_idx) & 1).astype(float)
                                y_bits += (series_idx - center) * offset_step
                                self.ax_result_curves[curve_key].setData(x_agpio, y_bits)
                                series_idx += 1

                        # PACKET_ISO_RESULT analog U-series are plotted directly as
                        # floats (no calibration), on the analog pane.
                        iso_ptp = np.asarray(buf.iso_ptp, dtype=np.int64)
                        if iso_ptp.size:
                            iso_total_len = int(iso_ptp.size)
                            x_iso, iso_keep = dev.iso_capture_rows(iso_ptp)
                            iso_received = int(len(x_iso))
                            if dev.iso_capture_window_ns is not None:
                                lower, upper = dev.iso_capture_window_ns
                                if dev.iso_trigger_ptp_ns is None:
                                    raise RuntimeError('ISO capture has no trigger PTP timestamp.')
                                clip_bounds = ((lower - dev.iso_trigger_ptp_ns) * 1e-9,
                                               (upper - dev.iso_trigger_ptp_ns) * 1e-9)
                            else:
                                clip_bounds = None
                            for name in ISO_U_FIELDS:
                                y_iso = np.asarray(buf.iso_u[name], dtype=float)
                                if y_iso.size != iso_total_len:
                                    continue
                                y_iso = y_iso[iso_keep]
                                key = (ip, name)
                                if key not in self.curves:
                                    pen = pg.mkPen(Plotter.Colors[len(self.curves) % len(Plotter.Colors)], width=2)
                                    self.curves[key] = self.ax.plot(pen=pen, name=f'{ip}[{name}]')
                                x_plot, y_plot = (_clip_curve_window(x_iso, y_iso, *clip_bounds)
                                                  if clip_bounds is not None else (x_iso, y_iso))
                                self.curves[key].setData(x_plot, y_plot)

                            if ISOMON_ENABLED:
                                for name in ISO_R_FIELDS:
                                    y_r = np.asarray(buf.iso_r[name], dtype=float)
                                    if y_r.size != iso_total_len:
                                        continue
                                    y_r = y_r[iso_keep]
                                    if name not in self.ax_iso_r_curves:
                                        color = Plotter.Colors[len(self.ax_iso_r_curves) % len(Plotter.Colors)]
                                        self.ax_iso_r_curves[name] = self.ax_iso_r.plot(
                                            pen=color, name=name, connect='finite')
                                    x_plot, y_plot = (_clip_curve_window(x_iso, y_r, *clip_bounds)
                                                      if clip_bounds is not None else (x_iso, y_r))
                                    self.ax_iso_r_curves[name].setData(x_plot, y_plot)

                    # Statistics part
                    received = received_full
                    # Count only packets inside the requested window so a missing
                    # packet anywhere (start, middle, end) shows up as a shortfall.
                    if tsi is not None and post_packets > 0:
                        received = int(np.unique(pkt_bins[trim:trim_end]).size)

                # Result processing
                else:
                    x = np.array(buf.signal[0]) * PACKET_PERIOD
                    # Statistics part
                    received = int(len(x))
                    # interpolete x to stretch graph to the same width as signal plot, so each packet corresponds to SAMPLES_PER_PACKET samples on the graph 
                    n = x.size
                    if n < 2:
                        received = n
                        avgs = [0]
                        errs = ','.join('0' for _ in range(dev.channels))
                        continue

                    x_pkt = np.array(buf.signal[0], dtype=float) * PACKET_PERIOD
                    received = int(len(x_pkt))
                    avgs = [0]
                    if received == 0:
                        continue
                    # create 200 samples per 1 ms packet interval:
                    # packet result at t=0 is valid on <0 ms, 1 ms>
                    x = (
                        np.repeat(x_pkt, SAMPLES_PER_PACKET)
                        + np.tile(np.arange(SAMPLES_PER_PACKET), received) * SAMPLING_PERIOD
                    )

                    tsi = dev.trigger_sample_index(STREAM_RESULT)
                    if tsi is not None:
                        # Same per-sample time-zero shift + pre-trigger window trim
                        # as the node path (tsi is in sample units). Packet-align the
                        # zero (drop trigger's intra-packet offset) so result rows stay
                        # on the whole-ms grid, matching the saved CSV.
                        x = x - round(tsi / SAMPLES_PER_PACKET) * PACKET_PERIOD
                        pre_packets = int(dev.pretrigger_packets_by_stream.get(STREAM_RESULT, 0))
                        expected_packets = int(dev.capture_expected_by_stream.get(STREAM_RESULT, 0))
                        post_packets = max(0, expected_packets - pre_packets)
                        trim = int(np.searchsorted(x, -pre_packets * PACKET_PERIOD, side='left'))
                        # Cut the tail of the extra packet to exactly post packets;
                        # include the sample that lands exactly on the window edge.
                        if post_packets > 0:
                            trim_end = int(np.searchsorted(x, post_packets * PACKET_PERIOD, side='right'))
                        else:
                            trim_end = x.size
                    else:
                        trim = 0
                        trim_end = x.size
                    x = x[trim:trim_end]
                    # Count only result packets inside the window so a missing one
                    # shows up as a shortfall (matches the node statistics).
                    if tsi is not None and post_packets > 0:
                        received = int((trim_end - trim) // SAMPLES_PER_PACKET)

                    avgs = [0]  # Dummy for uniform output
                    offset_step = 0.05  # vertical spacing between bit lines

                    # Build all displayed digital series: CCU output bits from
                    # result_code (stored in signal[]) + per-node fault_state bits
                    # carried in RESULT metadata.
                    series: List[Tuple[Tuple[str, int], str, np.ndarray]] = []

                    # CCU digital outputs (legacy plotting path).
                    for bit_idx in range(dev.result_channels):
                        y_pkt = np.array(buf.signal[bit_idx + 1], dtype=float)
                        lbl = self._digital_bit_label(dev, bit_idx)
                        name = f'ccu_bit{bit_idx}' + (f' [{lbl}]' if lbl else '')
                        series.append((("ccu", bit_idx), name, y_pkt))

                    # Node digital outputs from fault_state[node_idx] bitfields.
                    node_devices = [(i, ip_n, dev_n) for i, (ip_n, dev_n) in enumerate(self.manager.devices.items())
                                    if not self._is_ccu_ip(ip_n)]
                    fault_state_rows = list(buf.result_fault_state)
                    if fault_state_rows:
                        fault_state_arr = np.asarray(fault_state_rows, dtype=np.uint16)
                        if fault_state_arr.ndim == 1:
                            fault_state_arr = fault_state_arr.reshape(-1, 1)
                        node_slots = min(fault_state_arr.shape[1], len(node_devices))
                        for node_idx in range(node_slots):
                            node_ip = node_devices[node_idx][1]
                            node_dev = node_devices[node_idx][2]
                            node_bits = int(getattr(node_dev, 'result_channels', 0))
                            node_word = fault_state_arr[:, node_idx]
                            for bit_idx in range(node_bits):
                                y_pkt = ((node_word >> bit_idx) & 1).astype(float)
                                lbl = self._digital_bit_label(node_dev, bit_idx)
                                name = f'{node_ip}_bit{bit_idx}' + (f' [{lbl}]' if lbl else '')
                                series.append(((f"node{node_idx}", bit_idx), name, y_pkt))

                    # WIDE packet AGPIO bits (from Isomon device, typically dev_index 5)
                    if self._is_isomon_ip(ip):
                        agpio_bits_rows = list(buf.wide_agpio_bits)
                        if agpio_bits_rows:
                            agpio_arr = np.asarray(agpio_bits_rows, dtype=np.uint8)
                            # Build one series per AGPIO bit in the mask
                            for bit_idx in range(8):  # AGPIO has bits 0-7
                                if not (WIDE_AGPIO_DISPLAY_MASK & (1 << bit_idx)):
                                    continue  # Skip bits outside the mask
                                y_pkt = ((agpio_arr >> bit_idx) & 1).astype(float)
                                name = f'AGPIO{bit_idx}'
                                series.append((("agpio", bit_idx), name, y_pkt))

                    center = (len(series) - 1) / 2.0 if series else 0.0
                    for series_idx, (curve_key, curve_name, y_pkt) in enumerate(series):
                        if curve_key not in self.ax_result_curves:
                            color = Plotter.Colors[len(self.ax_result_curves) % len(Plotter.Colors)]
                            self.ax_result_curves[curve_key] = self.ax_result.plot(pen=color, name=curve_name)

                        y = np.repeat(y_pkt, SAMPLES_PER_PACKET)  # Y interpolation - steps
                        offset = (series_idx - center) * offset_step
                        y_bits = (y + offset)[trim:trim_end]
                        self.ax_result_curves[curve_key].setData(x[-len(y_bits):], y_bits)
                    
                    # Error calculation
                    errs = ','.join(str(int(buf.error[c].tail(1).sum(dtype=np.int64))) for c in range(dev.result_channels))

            # Statistics
            primary_stream = STREAM_RESULT if self._is_ccu_ip(ip) else (STREAM_WIDE if self._is_isomon_ip(ip) else STREAM_DATA)
            received_counts[(ip, primary_stream)] = int(received)
            avgs = ', '.join(map(lambda v: f'{v:.3f}', avgs))
            sent = self.last_order.get((ip, primary_stream))
            if sent is None:
                sent = 0
            else:
                sent += 1
            #received = int(len(x)//SAMPLES_PER_PACKET)
            sent = max(sent, received) # sent is updated in data_ready signal, which can be delayed from receiving buffer on heavy load
            expected_primary = int(self.expected_by_stream.get((ip, primary_stream), self.expected_samples))
            stat_line = f'{ip}/{primary_stream}: packets = {received}/{sent}/{expected_primary}; errs = {errs}; avg = {avgs}'

            if (received == dev.received_last):
                if received < expected_primary:
                    stat_line = f'<span style="color:red;">{stat_line}</span>'
            lines.append(stat_line)
            dev.received_last = received

            if self._is_isomon_ip(ip):
                if iso_received is None:
                    iso_received = 0
                iso_first = dev.first_order_by_stream.get(STREAM_ISO_RESULT)
                iso_last = dev.last_order_by_stream.get(STREAM_ISO_RESULT)
                if iso_first is None or iso_last is None:
                    iso_sent = int(iso_received)
                else:
                    # Sent in current capture window is the order span actually
                    # observed for this stream (inclusive), not cumulative runtime.
                    iso_sent = int(_signed_u16_delta(int(iso_last), int(iso_first)) + 1)
                    iso_sent = max(int(iso_sent), int(iso_received))
                received_counts[(ip, STREAM_ISO_RESULT)] = int(iso_received)
                iso_line = f'{ip}/{STREAM_ISO_RESULT}: packets = {iso_received}/{iso_sent}/?; errs = -; avg = -'
                lines.append(iso_line)

        self.error_lbl.setText(f'Statistic (ip/stream: received / sent / expected packets; channels parity errors; channels average per {DEFAULT_AVG_LEN_MS} ms):<br>' + 
                               "<br>".join(lines))
        self.error_lbl.setTextFormat(Qt.RichText)
        self._clear_sampling_indicator_if_complete(received_counts)
    
    def _update_clock_settings(self, row: int, index: int):
        """Compose command using index as type and send a single command."""
        txt = self.device_edits[row].text().strip()
        if not txt:
            self._logger.warning(f'[ClockCtrl] Row {row}: no IP set')
            return

        ip = txt.split(':')[0]
        dev = self.manager.devices.get(ip)
        if not dev:
            self._logger.warning(f'[ClockCtrl] {ip}: device not applied yet')
            return

        clock_ctrl = self.device_clock_settings[row].currentIndex()

        dev.set_clock_ctrl(clock_ctrl=clock_ctrl, save=False)
        self._logger.info(
            f'[ClockCtrl] {ip}: type={CLOCK_SETTINGS[clock_ctrl]} ({clock_ctrl:02X}) command sent'
        )

    def _leader_changed(self, leader_id):
        for row in range(DeviceManager.MAX_DEVICES):
            if self.device_checks[row].isChecked():
                self.device_clock_settings[row].setCurrentIndex(1 if row == leader_id else 2)
    
    def _apply_config(self):
        #self._penetrate_firewall()
        #for i, f in enumerate((self._ping_all, self._register_logger_all, self._get_ids, self._get_clock_config, self._register_all, self._reset_counter)):
        # TODO: add self._leader_changed
        init_fns = (self._ping_all, self._register_logger_all, self._get_ids, self._discover_isomon_stream_rates, self._get_digital_channels, self._get_clock_config, self._get_trigger_config, self._register_all, self._register_ccu, self._reset_counter)
        for i, f in enumerate(init_fns):
            QTimer(self).singleShot(i * 100, f)
        # After init, query the current system state, display it and react to it.
        QTimer(self).singleShot(len(init_fns) * 100, self._system_refresh_state)

def _parse_cli_args(argv):
    parser = argparse.ArgumentParser(description='Eaton FDDS SCADA')
    parser.add_argument(
        '--remote_control',
        metavar='ADDR:PORT',
        help='enable the remote-control HTTP API and bind it to ADDR:PORT, overriding default_settings.py',
    )
    parser.add_argument(
        '--remote_control_token',
        metavar='TOKEN',
        help='set or replace the HTTP API bearer token, overriding REMOTE_CONTROL_TOKEN in default_settings.py',
    )
    options, remaining = parser.parse_known_args(argv[1:])
    return options, [argv[0], *remaining]


def _remote_control_startup_settings(settings, cli_address=None, cli_token=None):
    enabled = bool(getattr(settings, 'REMOTE_CONTROL_ENABLED', False))
    address = str(getattr(settings, 'REMOTE_CONTROL_ADDR_PORT', REMOTE_CONTROL_ADDR_PORT))
    token = str(getattr(settings, 'REMOTE_CONTROL_TOKEN', '') or '')
    if cli_address is not None:
        enabled = True
        address = cli_address
    if cli_token is not None:
        token = cli_token
    return enabled, address, token


def main(argv):
    cli_options, qt_argv = _parse_cli_args(argv)
    with ExitStack() as stack:
        stack.enter_context(logging_:=logger.Logging())

        try:
            import default_settings as ds
        except ImportError:
            ds = None

        global PTP_TRIGGER_RING_PACKETS
        global FIREWALL_PENETRATION
        global FIREWALL_KEEPALIVE_TIMEOUT_S
        global DATA_SOCKET_RCVBUF_BYTES
        global TRIGGER_CAPTURE_MARGIN_PACKETS
        global BUFFER_LENGTH_S, BUFFER_SIZE, MAX_CAPTURE_PACKETS
        global USE_OPENGL
        global GUI_REFRESH_INTERVAL_MS
        global ISOMON_ENABLED
        global REMOTE_CONTROL_ENABLED, REMOTE_CONTROL_ADDR_PORT, REMOTE_CONTROL_TOKEN

        DEFAULT_FIRST_IP = getattr(ds, 'DEFAULT_FIRST_IP', "192.168.137.100")
        DEFAULT_LEADER = getattr(ds, 'DEFAULT_LEADER', 1)
        DEVICES_COUNT = getattr(ds, 'DEVICES_COUNT', 5)
        # ISOMON is disabled by default: until it actually streams data, enabling it
        # would break the running-system status (a checked device with no data).
        ISOMON_ENABLED = bool(getattr(ds, 'ISOMON_ENABLED', False))
        REMOTE_CONTROL_ENABLED, REMOTE_CONTROL_ADDR_PORT, REMOTE_CONTROL_TOKEN = _remote_control_startup_settings(
            ds, cli_options.remote_control, cli_options.remote_control_token)
        DEFAULT_AVG_LEN_MS = getattr(ds, 'DEFAULT_AVG_LEN_MS', 1000)
        DEFAULT_PRETRIGGER_MS = int(getattr(ds, 'DEFAULT_PRETRIGGER_MS', getattr(ds, 'DEFAULT_PRETRIGGER_PACKETS', 0)))
        # Fall back to DEFAULT_AVG_LEN_MS so behaviour is unchanged when the setting/file is absent.
        DEFAULT_POSTTRIGGER_MS = int(getattr(ds, 'DEFAULT_POSTTRIGGER_MS', getattr(ds, 'DEFAULT_POSTTRIGGER_PACKETS', DEFAULT_AVG_LEN_MS)))
        PTP_TRIGGER_RING_PACKETS = getattr(ds, 'PTP_TRIGGER_RING_PACKETS', PTP_TRIGGER_RING_PACKETS)
        TRIGGER_CAPTURE_MARGIN_PACKETS = int(getattr(ds, 'TRIGGER_CAPTURE_MARGIN_PACKETS', TRIGGER_CAPTURE_MARGIN_PACKETS))
        # Sample-buffer length: recompute the derived sizes (used by DeviceBuffer ring
        # allocation and the post-trigger spinbox) before any device/GUI is created.
        BUFFER_LENGTH_S = int(getattr(ds, 'BUFFER_LENGTH_S', BUFFER_LENGTH_S))
        BUFFER_SIZE = int(BUFFER_LENGTH_S * SAMPLES_PER_PACKET * PACKET_RATE_HZ)
        MAX_CAPTURE_PACKETS = BUFFER_SIZE // SAMPLES_PER_PACKET
        ptp_mode.enabled = getattr(ds, 'DEFAULT_PTP_MODE_ENABLED', False)
        SOCKET_BACKEND = getattr(ds, 'SOCKET_BACKEND', DEFAULT_SOCKET_BACKEND)
        DATA_SOCKET_RCVBUF_BYTES = int(getattr(ds, 'DATA_SOCKET_RCVBUF_BYTES', DATA_SOCKET_RCVBUF_BYTES))
        GUI_REFRESH_INTERVAL_MS = int(getattr(ds, 'GUI_REFRESH_INTERVAL_MS', GUI_REFRESH_INTERVAL_MS))
        FIREWALL_PENETRATION = str(getattr(ds, 'FIREWALL_PENETRATION', FIREWALL_PENETRATION)).lower()
        if FIREWALL_PENETRATION not in FIREWALL_PENETRATION_MODES:
            logging_.logger.warning(f"Invalid FIREWALL_PENETRATION={FIREWALL_PENETRATION!r}; falling back to 'on'. "
                                    f"Valid options: {FIREWALL_PENETRATION_MODES}.")
            FIREWALL_PENETRATION = 'on'
        FIREWALL_KEEPALIVE_TIMEOUT_S = float(getattr(ds, 'FIREWALL_KEEPALIVE_TIMEOUT_S', FIREWALL_KEEPALIVE_TIMEOUT_S))

        USE_OPENGL = bool(getattr(ds, 'USE_OPENGL', USE_OPENGL))
        if USE_OPENGL:
            # pyqtgraph's GL curve painting (paintGL) needs PyOpenGL; without it the
            # curves silently fail to draw. Fall back to the CPU painter so the plot
            # stays visible instead of going blank.
            try:
                import OpenGL  # noqa: F401  (PyOpenGL)
            except ImportError:
                logging_.logger.warning("USE_OPENGL=True but PyOpenGL is not installed "
                                        "(pip install PyOpenGL); falling back to the CPU painter.")
                USE_OPENGL = False
        pg.setConfigOptions(useOpenGL=USE_OPENGL, enableExperimental=USE_OPENGL)

        if sys.platform.startswith('win'):
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling,True)
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps,True)
        app=QApplication(qt_argv)
        manager=DeviceManager(socket_backend=SOCKET_BACKEND, data_rcvbuf=DATA_SOCKET_RCVBUF_BYTES)
        gui=Plotter(manager)
        gui_log_handler = logger.CallbackHandler(sink_text=gui.log_signal.emit)
        gui_log_handler.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d\t%(levelname)-8s\t%(name)-10s\t%(message)s"))
        gui_log_handler.formatter.datefmt='%H:%M:%S'
        gui_log_handler.setLevel(logging.DEBUG)
        logging_.log_printer.add_handler(gui_log_handler)
        logging_.logger.critical(f"Logging to file: {logging_.log_path}") # This has to be in console, so critical
        logging_.logger.info(f"Application started with settings: DEFAULT_FIRST_IP={DEFAULT_FIRST_IP}, DEFAULT_LEADER={DEFAULT_LEADER}, DEVICES_COUNT={DEVICES_COUNT}, DEFAULT_AVG_LEN_MS={DEFAULT_AVG_LEN_MS}, DEFAULT_PRETRIGGER_MS={DEFAULT_PRETRIGGER_MS}, DEFAULT_POSTTRIGGER_MS={DEFAULT_POSTTRIGGER_MS}, PTP_TRIGGER_RING_PACKETS={PTP_TRIGGER_RING_PACKETS}, DEFAULT_PTP_MODE_ENABLED={ptp_mode.enabled}, SOCKET_BACKEND={SOCKET_BACKEND}, DATA_SOCKET_RCVBUF_BYTES={DATA_SOCKET_RCVBUF_BYTES}, TRIGGER_CAPTURE_MARGIN_PACKETS={TRIGGER_CAPTURE_MARGIN_PACKETS}, BUFFER_LENGTH_S={BUFFER_LENGTH_S}, FIREWALL_PENETRATION={FIREWALL_PENETRATION}, USE_OPENGL={USE_OPENGL}, GUI_REFRESH_INTERVAL_MS={GUI_REFRESH_INTERVAL_MS}, ISOMON_ENABLED={ISOMON_ENABLED}")
        def start_loop():
            loop=asyncio.SelectorEventLoop()
            asyncio.set_event_loop(loop)
            manager.attach_loop(loop)
            manager.dispatch_loop(gui.data_ready)
            try:
                loop.run_forever()
            finally:
                loop.close()
        loop_thread = threading.Thread(target=start_loop, daemon=False, name='udp_loop')
        manager.set_loop_thread(loop_thread)
        loop_thread.start()
        def autoinit():
            gui._update_defaults(DEFAULT_FIRST_IP + ':')
            debug = len(qt_argv) > 1 and qt_argv[1] == "DEBUG"
            for i, checkbox in enumerate(gui.device_checks):
                if debug:
                    checkbox.setChecked(i in (0,))
                else:
                    # DEVICES_COUNT >= 0: enable from the start (CCU..), with optional ISOMON.
                    # DEVICES_COUNT < 0 : enable from the end (..ISOMON), e.g. -1 => only ISOMON.
                    if DEVICES_COUNT >= 0:
                        # ISOMON is enabled only when ISOMON_ENABLED; otherwise it stays off so
                        # a device with no data doesn't break the running-system status.
                        checkbox.setChecked(i < DEVICES_COUNT or (i == ISOMON_DEVICE_INDEX and ISOMON_ENABLED))
                    else:
                        n_from_end = min(-int(DEVICES_COUNT), DeviceManager.MAX_DEVICES)
                        first_idx = DeviceManager.MAX_DEVICES - n_from_end
                        use = i >= first_idx
                        # Keep ISOMON opt-in behavior also for end-based selection.
                        if i == ISOMON_DEVICE_INDEX and not ISOMON_ENABLED:
                            use = False
                        checkbox.setChecked(use)
            gui.leader_buttons.button(DEFAULT_LEADER).setChecked(True)
            gui._apply_devices()
            gui._apply_config()
            gui.sample_spin.setValue(int(DEFAULT_POSTTRIGGER_MS))
            gui.pretrigger_spin.setValue(int(DEFAULT_PRETRIGGER_MS))
        QTimer(gui).singleShot(500, autoinit)
        #gui.show()
        gui.showMaximized()
        try:
            return app.exec_()
        finally:
            gui._remote_stop()
            manager.shutdown()

if __name__=='__main__':
    sys.exit(main(sys.argv))
