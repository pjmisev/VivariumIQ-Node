"""VivariumIQ node telemetry loop.

Reads the DHT22, QMP6988, and PIR sensors on a fixed interval, prints a
formatted sample, and publishes readings, diagnostics, and heartbeats to the
MQTT broker. Run with ``python -m node``.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from . import config, mqtt_client, sensors

READ_INTERVAL_S = config.get_float(
    "VIVARIUMIQ_READ_INTERVAL_S",
    config.DEFAULT_READ_INTERVAL_S,
    minimum=0.1,
)
CELL_WIDTH = 24  # column width for the per-sensor printout


def fmt(value, spec, unit=""):
    if value is None:
        return "n/a"
    return f"{format(value, spec)} {unit}".rstrip()


def fmt_motion(value):
    if value is None:
        return "n/a"
    return "yes" if value else "no"


def print_sample(ts, seq, air, press, motion):
    rows = [
        (
            "DHT22",
            [
                ("temp", fmt(air.get("temperature"), ".1f", "C")),
                ("rh (humidity)", fmt(air.get("humidity"), ".1f", "%")),
            ],
        ),
        (
            "QMP6988",
            [("pressure", fmt(press.get("pressure"), ".2f", "hPa"))],
        ),
        (
            "PIR",
            [("motion", fmt_motion(motion.get("motion")))],
        ),
    ]

    print(f"{ts}   sample #{seq:05d}")
    for name, cells in rows:
        line = "".join(f"{label} {value}".ljust(CELL_WIDTH) for label, value in cells)
        print(f"  {name:<8}| {line.rstrip()}")
    print()


def read_dht22_with_retries(dht, attempts=3, delay_s=2.0):
    # the DHT22 is timing sensitive and a single read often fails, so try a few
    # times (respecting its ~2s minimum interval) and keep the first good one
    for attempt in range(1, attempts + 1):
        reading = sensors.read_dht22(dht, quiet=True)
        if reading is not None:
            return reading
        if attempt < attempts:
            time.sleep(delay_s)
    return None


def main():
    i2c, qmp, dht, pir = sensors.init_sensors()

    print("Press Ctrl+C to stop.\n")

    dht_cache = {}  # last good DHT22 reading, so a failed read still reports
    seq = 0
    try:
        while True:
            seq += 1
            ts = (
                datetime.now(timezone.utc)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z")
            )

            # Safely query each sensor independently with try/except fallbacks
            try:
                reading = read_dht22_with_retries(dht)
            except Exception as e:
                print(f"DHT22 unexpected failure: {e}")
                reading = None
            if reading is not None:
                dht_cache = reading
                air_ok = True
            else:
                air_ok = False
                print("DHT22 gave no reading; carrying the last good value")
            air = dht_cache

            try:
                press = sensors.read_qmp6988(qmp) or {}
            except Exception as e:
                print(f"QMP6988 unexpected failure: {e}")
                press = {}

            try:
                motion = sensors.read_pir(pir) or {}
            except Exception as e:
                print(f"PIR unexpected failure: {e}")
                motion = {}

            print_sample(ts, seq, air, press, motion)

            if mqtt_client.send_reading(
                temperature=air.get("temperature"),
                humidity=air.get("humidity"),
                pressure=press.get("pressure"),
                motion_detected=motion.get("motion"),
            ):
                print(f"  sent reading #{seq}")

                if seq % 10 == 0:
                    if mqtt_client.send_heartbeat():
                        print(f"  sent heartbeat #{seq}")
                    if mqtt_client.send_diagnostic(
                        pir_ok=motion.get("motion") is not None,
                        air_ok=air_ok,
                        pressure_ok=press.get("pressure") is not None,
                    ):
                        print(f"  sent diagnostic #{seq}")

            time.sleep(READ_INTERVAL_S)
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        mqtt_client.close()
        sensors.close_sensors(dht=dht, pir=pir, i2c=i2c)


if __name__ == "__main__":
    main()
