#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import signal
import time
from datetime import datetime
from pathlib import Path

HWMON_ROOT = Path("/sys/class/hwmon")
BOARD_TEMPERATURE_COLUMNS = {
    1: "peci_c",
    2: "diode0_c",
    3: "thermistor15_c",
    4: "pch_c",
    5: "thermistor16_c",
    6: "thermistor0_c",
    7: "thermistor1_c",
}
CONNECTED_FAN_CHANNELS = (1, 2, 3, 5)


def find_hwmon(name: str) -> Path | None:
    for hwmon in sorted(HWMON_ROOT.glob("hwmon*")):
        try:
            if (hwmon / "name").read_text().strip() == name:
                return hwmon
        except OSError:
            continue
    return None


def read_int(path: Path) -> int | None:
    try:
        return int(path.read_text())
    except (OSError, ValueError):
        return None


def read_celsius(path: Path) -> float | None:
    millidegrees = read_int(path)
    return None if millidegrees is None else millidegrees / 1000


def sample() -> list[object]:
    coretemp = find_hwmon("coretemp")
    board = find_hwmon("nct6687")
    package_c = read_celsius(coretemp / "temp1_input") if coretemp else None
    if board is None:
        board_values: list[object] = [None] * (
            len(BOARD_TEMPERATURE_COLUMNS) + 2 * len(CONNECTED_FAN_CHANNELS)
        )
    else:
        board_values = [
            *(read_celsius(board / f"temp{n}_input") for n in BOARD_TEMPERATURE_COLUMNS),
            *(read_int(board / f"pwm{n}") for n in CONNECTED_FAN_CHANNELS),
            *(read_int(board / f"fan{n}_input") for n in CONNECTED_FAN_CHANNELS),
        ]
    now = datetime.now()
    return [now.isoformat(timespec="milliseconds"), f"{now.timestamp():.3f}", package_c, *board_values]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="CPU 温度と、nct6687 が公開するボード温度・PWM・ファン回転数を CSV に記録する。"
        "SIGINT か SIGTERM を受けるまで記録を続ける。"
    )
    parser.add_argument("output", type=Path, help="出力する CSV のパス")
    parser.add_argument("--interval", type=float, default=1.0, metavar="秒", help="記録の周期 (既定 1)")
    args = parser.parse_args()

    signal.signal(signal.SIGTERM, signal.default_int_handler)
    with args.output.open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(
            [
                "time",
                "epoch_s",
                "package_c",
                *BOARD_TEMPERATURE_COLUMNS.values(),
                *(f"pwm{n}" for n in CONNECTED_FAN_CHANNELS),
                *(f"fan{n}_rpm" for n in CONNECTED_FAN_CHANNELS),
            ]
        )
        started = time.monotonic()
        ticks = 0
        try:
            while True:
                writer.writerow(["" if value is None else value for value in sample()])
                file.flush()
                ticks += 1
                time.sleep(max(0.0, started + ticks * args.interval - time.monotonic()))
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
