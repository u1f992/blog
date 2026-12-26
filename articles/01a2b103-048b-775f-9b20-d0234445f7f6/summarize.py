#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import statistics
from datetime import datetime
from pathlib import Path

FAN_LOG_COLUMNS = [
    "package_c", "peci_c", "thermistor15_c", "thermistor16_c", "pch_c", "diode0_c",
    "pwm1", "pwm2", "pwm3", "pwm5", "fan1_rpm", "fan2_rpm", "fan3_rpm", "fan5_rpm",
]
TEMPERATURE_THRESHOLDS_C = (85, 88, 89, 90)
COOLDOWN_OFFSETS_S = (1, 3, 5, 10, 30, 60, 115)
THERMAL_SAMPLE_INTERVAL_S = 0.5


def mean(values) -> float:
    values = list(values)
    return statistics.fmean(values) if values else float("nan")


def load_thermal(path: Path) -> list[dict]:
    rows = []
    with path.open() as file:
        for record in csv.DictReader(file):
            row = {
                "t": float(record["elapsed_s"]),
                "phase": record["phase"],
                "package": float(record["package_c"]),
                "core_min": float(record["core_min_c"]),
                "workers": int(record["active_workers"]),
                "clock": float(record["mean_clock_ghz"]),
            }
            row["hottest"] = max(row["package"], float(record["core_max_c"]))
            rows.append(row)
    return rows


def load_fan_log(path: Path) -> list[dict]:
    with path.open() as file:
        return [record for record in csv.DictReader(file) if record["pwm1"] != ""]


def thermal_start_epoch(path: Path) -> float:
    return datetime.strptime(path.stem.removeprefix("cpu-thermal-"), "%Y%m%d-%H%M%S").timestamp()


def slope_per_minute(rows: list[dict]) -> float:
    minutes = [row["t"] / 60 for row in rows]
    temps = [row["hottest"] for row in rows]
    mean_minute, mean_temp = mean(minutes), mean(temps)
    return sum((m - mean_minute) * (t - mean_temp) for m, t in zip(minutes, temps)) / sum(
        (m - mean_minute) ** 2 for m in minutes
    )


def print_thermal_summary(path: Path) -> None:
    rows = load_thermal(path)
    full = max(row["workers"] for row in rows)
    load = [row for row in rows if row["phase"] == "load"]
    full_load = [row for row in load if row["workers"] == full]
    ramp = [row for row in load if row["workers"] < full]
    cooldown = [row for row in rows if row["phase"] == "cooldown"]
    idle = [row for row in rows if row["phase"] == "idle" and row["t"] >= 5]
    print(f"== {path} workers={full}")
    if not full_load:
        print("  全数稼働の記録なし")
        return
    start, end = full_load[0]["t"], full_load[-1]["t"]
    last_300s = [row for row in full_load if row["t"] > end - 300]
    last_60s = [row for row in full_load if row["t"] > end - 60]
    print(f"  idle: hottest {mean(r['hottest'] for r in idle):.1f} core_min {mean(r['core_min'] for r in idle):.1f}")
    print(
        f"  full load {start:.0f}-{end:.0f}s: ramp peak {max(r['hottest'] for r in ramp):.0f}"
        f" full-load peak {max(r['hottest'] for r in full_load):.0f}"
    )
    print(
        f"  last 60s {mean(r['hottest'] for r in last_60s):.1f}"
        f" last 300s {mean(r['hottest'] for r in last_300s):.2f}"
        f" slope {slope_per_minute(last_300s):+.3f} C/min"
        f" core_min {mean(r['core_min'] for r in last_60s):.1f}"
        f" clock {mean(r['clock'] for r in full_load):.2f} GHz"
    )
    minute_means = [
        mean(r["hottest"] for r in full_load if start + 60 * k <= r["t"] < start + 60 * (k + 1))
        for k in range(int((end - start) // 60))
    ]
    print("  1-min means: " + " ".join(f"{value:.1f}" for value in minute_means))
    print(
        "  "
        + "  ".join(
            f">={threshold}C {sum(r['hottest'] >= threshold for r in load) * THERMAL_SAMPLE_INTERVAL_S:.1f}s"
            for threshold in TEMPERATURE_THRESHOLDS_C
        )
    )
    if cooldown:
        stopped = cooldown[0]["t"]
        print(
            "  cooldown package: "
            + "  ".join(
                f"+{offset}s {mean(r['package'] for r in cooldown if offset <= r['t'] - stopped < offset + 2):.1f}"
                for offset in COOLDOWN_OFFSETS_S
            )
        )


def print_fan_minutes(fan_log: Path, thermal: Path, minutes: list[int]) -> None:
    records = load_fan_log(fan_log)
    start = thermal_start_epoch(thermal)
    print(f"== {fan_log} aligned to {thermal.name}")
    print("  min " + " ".join(FAN_LOG_COLUMNS))
    for minute in minutes:
        block = [r for r in records if start + 60 * minute <= float(r["epoch_s"]) < start + 60 * (minute + 1)]
        if block:
            print(f"  {minute:3d} " + " ".join(f"{mean(float(r[c]) for r in block):.1f}" for c in FAN_LOG_COLUMNS))


def print_fan_trace(fan_log: Path, start_epoch: float, end_epoch: float, step: int) -> None:
    records = [r for r in load_fan_log(fan_log) if start_epoch <= float(r["epoch_s"]) <= end_epoch]
    for r in records[::step]:
        print(
            f"  {float(r['epoch_s']) - start_epoch:5.0f}s package {r['package_c']} peci {r['peci_c']}"
            f" | pwm {r['pwm1']} {r['pwm2']} {r['pwm3']} {r['pwm5']}"
            f" | rpm {r['fan1_rpm']} {r['fan2_rpm']} {r['fan3_rpm']} {r['fan5_rpm']}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="負荷試験の CSV とファン記録の CSV を集計する。")
    commands = parser.add_subparsers(dest="command", required=True)

    thermal = commands.add_parser("thermal", help="負荷試験の CSV ごとに温度の要約を表示する")
    thermal.add_argument("csv", type=Path, nargs="+")

    fan = commands.add_parser("fan", help="ファン記録を負荷試験の開始時刻に合わせ、指定した分ごとの平均を表示する")
    fan.add_argument("fan_log", type=Path)
    fan.add_argument("thermal_csv", type=Path)
    fan.add_argument("minutes", help="負荷試験の開始からの分。カンマ区切り")

    trace = commands.add_parser("trace", help="ファン記録の指定した区間を時系列で表示する")
    trace.add_argument("fan_log", type=Path)
    trace.add_argument("start_epoch", type=float)
    trace.add_argument("end_epoch", type=float)
    trace.add_argument("--step", type=int, default=1, help="表示する行の間隔 (既定 1)")

    args = parser.parse_args()
    if args.command == "thermal":
        for path in args.csv:
            print_thermal_summary(path)
    elif args.command == "fan":
        print_fan_minutes(args.fan_log, args.thermal_csv, [int(m) for m in args.minutes.split(",")])
    else:
        print_fan_trace(args.fan_log, args.start_epoch, args.end_epoch, args.step)


if __name__ == "__main__":
    main()
