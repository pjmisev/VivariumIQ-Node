"""Hardware access for the VivariumIQ node: QMP6988, DHT22, and PIR.

Wiring (Raspberry Pi 400):
    QMP6988 -- hardware I2C: SDA GPIO2 (physical pin 3), SCL GPIO3 (physical pin 5)
               VCC 3.3V (pin 1), GND (pin 6). I2C address 0x70 or 0x56 (SDO).
    DHT22   -- single-wire data on GPIO4 (physical pin 7)
    PIR     -- single-wire digital out on GPIO22 (physical pin 15)

The QMP6988 is a Bosch-style compensated pressure sensor, so the driver (ported
from the M5Stack reference implementation) reads the on-chip calibration
coefficients and applies the datasheet compensation. It reports pressure in
hectopascals to match the backend and the enclosure targets.

Every read function returns a dict of raw values, or None when that sensor
fails, so one dead or glitching sensor never takes down the others.
"""

from __future__ import annotations

import time

import adafruit_dht
import board
import busio
import digitalio
from adafruit_bus_device.i2c_device import I2CDevice

DHT_PIN = board.D4
PIR_PIN = board.D22  # Physical Pin 15

# QMP6988 register map (from the datasheet / M5Stack reference driver)
_QMP_CHIP_ID_REG = 0xD1
_QMP_CHIP_ID = 0x5C
_QMP_RESET_REG = 0xE0
_QMP_CTRLMEAS_REG = 0xF4
_QMP_CONFIG_REG = 0xF1
_QMP_DATA_MSB_REG = 0xF7  # 6 bytes: pressure (0xF7-0xF9), temperature (0xFA-0xFC)
_QMP_CALIB_START = 0xA0
_QMP_CALIB_LENGTH = 25
_QMP_ADDRESSES = (0x70, 0x56)  # QMP6988 I2C addresses (SDO low / high)
_QMP_SUBTRACTOR = 0x800000  # 2**23, converts the 24-bit reading to signed


def _signed(value, bits):
    """Interpret ``value`` as a two's-complement ``bits``-wide integer."""
    return value - (1 << bits) if value & (1 << (bits - 1)) else value


def _cdiv(a, b):
    """C-style integer division: truncate toward zero, unlike Python's //."""
    quotient = abs(a) // abs(b)
    return quotient if (a >= 0) == (b >= 0) else -quotient


def _conv_temp(ik, dt):
    wk1 = ik["a1"] * dt
    wk2 = (ik["a2"] * dt) >> 14
    wk2 = (wk2 * dt) >> 10
    wk2 = _cdiv(wk1 + wk2, 32767) >> 19
    return (ik["a0"] + wk2) >> 4


def _conv_pressure(ik, dp, tx):
    wk1 = ik["bt1"] * tx
    wk2 = (ik["bp1"] * dp) >> 5
    wk1 += wk2
    wk2 = (ik["bt2"] * tx) >> 1
    wk2 = (wk2 * tx) >> 8
    wk3 = wk2
    wk2 = (ik["b11"] * tx) >> 4
    wk2 = (wk2 * dp) >> 1
    wk3 += wk2
    wk2 = (ik["bp2"] * dp) >> 13
    wk2 = (wk2 * dp) >> 1
    wk3 += wk2
    wk1 += wk3 >> 14
    wk2 = ik["b12"] * tx
    wk2 = (wk2 * tx) >> 22
    wk2 = (wk2 * dp) >> 1
    wk3 = wk2
    wk2 = (ik["b21"] * tx) >> 6
    wk2 = (wk2 * dp) >> 23
    wk2 = (wk2 * dp) >> 1
    wk3 += wk2
    wk2 = (ik["bp3"] * dp) >> 12
    wk2 = (wk2 * dp) >> 23
    wk2 = wk2 * dp
    wk3 += wk2
    wk1 += wk3 >> 15
    wk1 = _cdiv(wk1, 32767)
    wk1 >>= 11
    return wk1 + ik["b00"]


class QMP6988:
    """Minimal QMP6988 driver: detect the address, load calibration, read."""

    def __init__(self, i2c):
        address = self._find_address(i2c)
        if address is None:
            raise RuntimeError("QMP6988 not found on I2C (tried 0x70 and 0x56)")
        self._device = I2CDevice(i2c, address)
        self.address = address
        self._ik = {}
        self._setup()

    @staticmethod
    def _find_address(i2c):
        responders = []
        for address in _QMP_ADDRESSES:
            try:
                device = I2CDevice(i2c, address)
                buffer = bytearray(1)
                with device:
                    device.write_then_readinto(bytes([_QMP_CHIP_ID_REG]), buffer)
                if buffer[0] == _QMP_CHIP_ID:
                    return address
                responders.append(address)
            except Exception:
                continue
        return responders[0] if responders else None

    def _read(self, register, length):
        buffer = bytearray(length)
        with self._device:
            self._device.write_then_readinto(bytes([register]), buffer)
        return buffer

    def _write(self, register, value):
        # Some Linux/Blinka I2C stacks NAK a standalone write to this sensor
        # (Errno 121) while combined write-then-read transactions succeed, so
        # piggyback a throwaway read on every register write.
        buffer = bytearray(1)
        with self._device:
            self._device.write_then_readinto(bytes([register, value & 0xFF]), buffer)

    def _setup(self):
        # soft reset is best-effort: a few QMP6988 boards NAK the reset write,
        # but calibration and measurement still work without it
        try:
            self._write(_QMP_RESET_REG, 0xE6)
            time.sleep(0.02)
            self._write(_QMP_RESET_REG, 0x00)
        except Exception as error:
            print(f"QMP6988 reset skipped: {error}")
        time.sleep(0.01)
        self._load_calibration()
        # normal mode, IIR filter x4, pressure oversampling x8, temperature x1
        self._write(_QMP_CTRLMEAS_REG, (self._read(_QMP_CTRLMEAS_REG, 1)[0] & 0xFC) | 0x03)
        self._write(_QMP_CONFIG_REG, 0x02)
        self._write(_QMP_CTRLMEAS_REG, (self._read(_QMP_CTRLMEAS_REG, 1)[0] & 0xE3) | (0x04 << 2))
        self._write(_QMP_CTRLMEAS_REG, (self._read(_QMP_CTRLMEAS_REG, 1)[0] & 0x1F) | (0x01 << 5))

    def _load_calibration(self):
        a = self._read(_QMP_CALIB_START, _QMP_CALIB_LENGTH)
        coe = {
            "a0": _signed((a[18] << 12) | (a[19] << 4) | (a[24] & 0x0F), 20),
            "a1": _signed((a[20] << 8) | a[21], 16),
            "a2": _signed((a[22] << 8) | a[23], 16),
            "b00": _signed((a[0] << 12) | (a[1] << 4) | ((a[24] & 0xF0) >> 4), 20),
            "bt1": _signed((a[2] << 8) | a[3], 16),
            "bt2": _signed((a[4] << 8) | a[5], 16),
            "bp1": _signed((a[6] << 8) | a[7], 16),
            "b11": _signed((a[8] << 8) | a[9], 16),
            "bp2": _signed((a[10] << 8) | a[11], 16),
            "b12": _signed((a[12] << 8) | a[13], 16),
            "b21": _signed((a[14] << 8) | a[15], 16),
            "bp3": _signed((a[16] << 8) | a[17], 16),
        }
        self._ik = {
            "a0": coe["a0"],
            "b00": coe["b00"],
            "a1": 3608 * coe["a1"] - 1731677965,
            "a2": 16889 * coe["a2"] - 87619360,
            "bt1": 2982 * coe["bt1"] + 107370906,
            "bt2": 329854 * coe["bt2"] + 108083093,
            "bp1": 19923 * coe["bp1"] + 1133836764,
            "b11": 2406 * coe["b11"] + 118215883,
            "bp2": 3079 * coe["bp2"] - 181579595,
            "b12": 6846 * coe["b12"] + 85590281,
            "b21": 13836 * coe["b21"] + 79333336,
            "bp3": 2915 * coe["bp3"] + 157155561,
        }

    def read(self):
        data = self._read(_QMP_DATA_MSB_REG, 6)
        dp = ((data[0] << 16) | (data[1] << 8) | data[2]) - _QMP_SUBTRACTOR
        dt = ((data[3] << 16) | (data[4] << 8) | data[5]) - _QMP_SUBTRACTOR
        tx = _conv_temp(self._ik, dt)
        pressure = _conv_pressure(self._ik, dp, tx) / 16.0  # pascals
        return {
            "pressure": pressure / 100.0,  # hectopascals, as the backend expects
            "temperature": tx / 256.0,
        }


def init_sensors():
    """Open every sensor, returning ``(i2c, qmp, dht, pir)``.

    Any sensor that fails to initialise is returned as ``None`` so the loop
    keeps running with the rest.
    """
    i2c = None
    qmp = None
    try:
        i2c = busio.I2C(board.SCL, board.SDA)
        qmp = QMP6988(i2c)
    except Exception as e:
        print(f"QMP6988 init failed: {e}")

    dht = None
    try:
        dht = adafruit_dht.DHT22(DHT_PIN, use_pulseio=False)
    except Exception as e:
        print(f"DHT22 init failed: {e}")

    pir = None
    try:
        pir = digitalio.DigitalInOut(PIR_PIN)
        pir.direction = digitalio.Direction.INPUT
    except Exception as e:
        print(f"PIR init failed: {e}")

    return i2c, qmp, dht, pir


def read_dht22(device, quiet=False):
    try:
        return {
            "temperature": device.temperature,
            "humidity": device.humidity,
        }
    except Exception as error:
        # Catches RuntimeErrors and any hardware dropouts gracefully
        if not quiet:
            print(f"DHT22 read error: {error}")
        return None


def read_qmp6988(device):
    try:
        return device.read()
    except Exception as error:
        print(f"QMP6988 read error: {error}")
        return None


def read_pir(sensor):
    try:
        return {"motion": bool(sensor.value)}
    except Exception as error:
        print(f"PIR read error: {error}")
        return None


def close_sensors(*, dht=None, pir=None, i2c=None):
    """Release hardware handles on shutdown."""
    if dht is not None:
        dht.exit()
    if pir is not None:
        pir.deinit()
    if i2c is not None:
        i2c.deinit()
