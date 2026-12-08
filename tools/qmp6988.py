import time

import board
import busio

from node.sensors import QMP6988

i2c = busio.I2C(board.SCL, board.SDA)
sensor = QMP6988(i2c)
print(f"QMP6988 detected at 0x{sensor.address:02x}")

while True:
    reading = sensor.read()
    print(
        f"Pressure: {reading['pressure']:.2f} hPa"
        f" | sensor temp: {reading['temperature']:.2f} C"
    )
    time.sleep(3.0)
