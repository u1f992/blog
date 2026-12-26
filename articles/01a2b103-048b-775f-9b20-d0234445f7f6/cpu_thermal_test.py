#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["matplotlib>=3.8", "numpy>=1.26"]
# ///
from __future__ import annotations

import argparse
import csv
import itertools
import math
import multiprocessing
import os
import signal
import statistics
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

HWMON_ROOT = Path("/sys/class/hwmon")
CPU_ROOT = Path("/sys/devices/system/cpu")

DEFAULT_LIMIT_BELOW_CRITICAL_C = 10.0
MIN_LIMIT_BELOW_CRITICAL_C = 5.0
REQUIRED_HEADROOM_BEFORE_LOAD_C = 25.0
HEARTBEAT_TIMEOUT_S = 3.0
MAX_SAMPLING_INTERVAL_S = 1.0
IDLE_WORKER_POLL_S = 0.05
CACHE_RESIDENT_MATRIX_SIZE = 160
MATMULS_PER_CHUNK = 20
STATUS_REPORT_PERIOD_S = 5.0

IDLE = "idle"
LOAD = "load"
COOLDOWN = "cooldown"
PHASE_LABELS = {IDLE: "アイドル", LOAD: "負荷", COOLDOWN: "冷却"}


class SensorError(Exception):
    pass


@dataclass(frozen=True)
class Reading:
    package_c: float
    core_min_c: float
    core_max_c: float

    @property
    def hottest_c(self) -> float:
        return max(self.package_c, self.core_max_c)


@dataclass(frozen=True)
class Sample:
    elapsed_s: float
    phase: str
    reading: Reading
    active_workers: int
    mean_clock_ghz: float


@dataclass(frozen=True)
class Abort:
    elapsed_s: float
    reason: str


@dataclass(frozen=True)
class Config:
    idle_s: float
    load_s: float
    cooldown_s: float
    ramp_s: float
    interval_s: float
    workers: int
    workload: str
    limit_c: float

    def active_workers_at(self, seconds_into_load: float) -> int:
        if self.ramp_s <= 0:
            return self.workers
        progress = min(1.0, seconds_into_load / self.ramp_s)
        return max(1, math.ceil(self.workers * progress))


class CoreTemp:
    def __init__(self, package_input: Path, core_inputs: list[Path], critical_c: float):
        self._package_input = package_input
        self._core_inputs = core_inputs
        self.critical_c = critical_c

    @classmethod
    def discover(cls) -> CoreTemp:
        for hwmon in sorted(HWMON_ROOT.glob("hwmon*")):
            try:
                if (hwmon / "name").read_text().strip() != "coretemp":
                    continue
                labels = {
                    path.name.removesuffix("_label"): path.read_text().strip()
                    for path in hwmon.glob("temp*_label")
                }
                packages = sorted(k for k, label in labels.items() if label.startswith("Package id"))
                cores = sorted(k for k, label in labels.items() if label.startswith("Core"))
                if not packages or not cores:
                    continue
                critical_c = _read_millidegrees(hwmon / f"{packages[0]}_crit")
            except OSError:
                continue
            return cls(
                hwmon / f"{packages[0]}_input",
                [hwmon / f"{core}_input" for core in cores],
                critical_c,
            )
        raise SensorError("coretemp の温度センサーが見つかりません")

    def read(self) -> Reading:
        cores = [_read_millidegrees(path) for path in self._core_inputs]
        return Reading(_read_millidegrees(self._package_input), min(cores), max(cores))


def _read_millidegrees(path: Path) -> float:
    try:
        return int(path.read_text()) / 1000
    except (OSError, ValueError) as error:
        raise SensorError(f"{path}: {error}") from error


class ThermalThrottleCounter:
    def __init__(self) -> None:
        self._paths = sorted(CPU_ROOT.glob("cpu[0-9]*/thermal_throttle/*_throttle_count"))

    def read(self) -> int:
        try:
            return sum(int(path.read_text()) for path in self._paths)
        except (OSError, ValueError) as error:
            raise SensorError(f"スロットリングカウンタ: {error}") from error


class ClockProbe:
    def __init__(self) -> None:
        self._paths = sorted(CPU_ROOT.glob("cpu[0-9]*/cpufreq/scaling_cur_freq"))

    def mean_ghz(self) -> float:
        try:
            return statistics.fmean(int(path.read_text()) for path in self._paths) / 1e6
        except (OSError, ValueError, statistics.StatisticsError):
            return math.nan


def _scalar_chunk():
    def chunk() -> None:
        total = 0
        for i in range(200_000):
            total += i * i

    return chunk


def _matmul_chunk():
    numpy = _import_single_threaded_numpy()
    shape = (CACHE_RESIDENT_MATRIX_SIZE, CACHE_RESIDENT_MATRIX_SIZE)
    matrix = numpy.random.default_rng().random(shape)
    product = numpy.empty(shape)

    def chunk() -> None:
        for _ in range(MATMULS_PER_CHUNK):
            numpy.matmul(matrix, matrix, out=product)

    return chunk


def _import_single_threaded_numpy():
    for variable in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[variable] = "1"
    import numpy

    return numpy


WORKLOADS = {"scalar": _scalar_chunk, "matmul": _matmul_chunk}


def _burn(index: int, active_workers, heartbeat, workload: str) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    chunk = WORKLOADS[workload]()
    while time.monotonic() - heartbeat.value < HEARTBEAT_TIMEOUT_S:
        if index < active_workers.value:
            chunk()
        else:
            time.sleep(IDLE_WORKER_POLL_S)


class LoadGenerator:
    """Worker processes that burn CPU only while the monitor keeps beating.

    Every worker exits on its own once `beat` has not been called for
    HEARTBEAT_TIMEOUT_S, so the load ends even if the monitor hangs or is killed.
    """

    def __init__(self, workers: int, workload: str):
        context = multiprocessing.get_context("fork")
        self._active_workers = context.RawValue("i", 0)
        self._heartbeat = context.RawValue("d", 0.0)
        self._processes = [
            context.Process(
                target=_burn,
                args=(index, self._active_workers, self._heartbeat, workload),
                daemon=True,
            )
            for index in range(workers)
        ]

    @property
    def active_workers(self) -> int:
        return self._active_workers.value

    def start(self, active_workers: int) -> None:
        self.beat()
        self._active_workers.value = active_workers
        for process in self._processes:
            process.start()

    def set_active_workers(self, count: int) -> None:
        self._active_workers.value = count

    def beat(self) -> None:
        self._heartbeat.value = time.monotonic()

    def stop(self) -> None:
        self._active_workers.value = 0
        started = [process for process in self._processes if process.pid is not None]
        for process in started:
            process.terminate()
        for process in started:
            process.join()


class Recorder:
    def __init__(self, csv_path: Path):
        self.samples: list[Sample] = []
        self._file = csv_path.open("w", newline="")
        self._writer = csv.writer(self._file)
        self._writer.writerow(
            ["elapsed_s", "phase", "package_c", "core_min_c", "core_max_c", "active_workers", "mean_clock_ghz"]
        )

    def add(self, sample: Sample) -> None:
        self.samples.append(sample)
        self._writer.writerow(
            [
                f"{sample.elapsed_s:.2f}",
                sample.phase,
                f"{sample.reading.package_c:.1f}",
                f"{sample.reading.core_min_c:.1f}",
                f"{sample.reading.core_max_c:.1f}",
                sample.active_workers,
                f"{sample.mean_clock_ghz:.3f}",
            ]
        )
        self._file.flush()

    def close(self) -> None:
        self._file.close()


def ticks(interval_s: float):
    started = time.monotonic()
    for n in itertools.count():
        delay = started + n * interval_s - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        yield time.monotonic() - started


def run_test(config: Config, sensor: CoreTemp, recorder: Recorder) -> Abort | None:
    load = LoadGenerator(config.workers, config.workload)
    throttle_counter = ThermalThrottleCounter()
    clock = ClockProbe()
    throttle_baseline = 0
    phase = IDLE
    phase_started = 0.0
    elapsed = 0.0
    next_report = 0.0
    abort = None
    announce_phase(phase, elapsed)
    try:
        for elapsed in ticks(config.interval_s):
            reading = sensor.read()
            recorder.add(Sample(elapsed, phase, reading, load.active_workers, clock.mean_ghz()))
            if elapsed >= next_report:
                report_status(elapsed, phase, reading, load.active_workers)
                next_report += STATUS_REPORT_PERIOD_S
            in_phase = elapsed - phase_started

            if phase == IDLE:
                if in_phase < config.idle_s:
                    continue
                ceiling = config.limit_c - REQUIRED_HEADROOM_BEFORE_LOAD_C
                if reading.hottest_c > ceiling:
                    return Abort(
                        elapsed,
                        f"無負荷で {reading.hottest_c:.0f}°C あり、負荷開始の上限 {ceiling:.0f}°C を超過",
                    )
                throttle_baseline = throttle_counter.read()
                load.start(config.active_workers_at(0.0))
                phase, phase_started = LOAD, elapsed
                announce_phase(phase, elapsed)
            elif phase == LOAD:
                reason = None
                if reading.hottest_c >= config.limit_c:
                    reason = f"{reading.hottest_c:.0f}°C が停止閾値 {config.limit_c:.0f}°C に到達"
                elif throttle_counter.read() > throttle_baseline:
                    reason = "CPU のサーマルスロットリングを検出"
                if reason is None and in_phase < config.load_s:
                    load.set_active_workers(config.active_workers_at(in_phase))
                    load.beat()
                    continue
                load.stop()
                if reason is not None:
                    abort = Abort(elapsed, reason)
                    print(f"[{elapsed:7.1f}s] 緊急停止: {reason}", flush=True)
                phase, phase_started = COOLDOWN, elapsed
                announce_phase(phase, elapsed)
            elif in_phase >= config.cooldown_s:
                return abort
    except SensorError as error:
        return Abort(elapsed, f"センサー読み取り失敗: {error}")
    finally:
        load.stop()
    return abort


def announce_phase(phase: str, elapsed_s: float) -> None:
    print(f"[{elapsed_s:7.1f}s] フェーズ開始: {PHASE_LABELS[phase]}", flush=True)


def report_status(elapsed_s: float, phase: str, reading: Reading, active_workers: int) -> None:
    print(
        f"[{elapsed_s:7.1f}s] {PHASE_LABELS[phase]:<4} "
        f"最高 {reading.hottest_c:5.1f}°C  "
        f"パッケージ {reading.package_c:.0f}°C  "
        f"コア {reading.core_min_c:.0f}〜{reading.core_max_c:.0f}°C  "
        f"ワーカー {active_workers}",
        flush=True,
    )


def print_summary(samples: list[Sample]) -> None:
    def hottest_temps(phase: str) -> list[float]:
        return [s.reading.hottest_c for s in samples if s.phase == phase]

    idle, load, cooldown = hottest_temps(IDLE), hottest_temps(LOAD), hottest_temps(COOLDOWN)
    print("--- 結果 (パッケージと全コアのうち最高の温度) ---")
    if idle:
        print(f"アイドル平均        : {statistics.fmean(idle):.1f}°C")
    if load:
        tail = load[-max(1, len(load) // 4):]
        print(f"負荷中ピーク        : {max(load):.1f}°C")
        print(f"負荷終盤 1/4 の平均 : {statistics.fmean(tail):.1f}°C")
    if cooldown:
        print(f"冷却終了時          : {cooldown[-1]:.1f}°C")


def phase_spans(samples: list[Sample]) -> list[tuple[str, float, float]]:
    spans = []
    for phase, group in itertools.groupby(samples, key=lambda s: s.phase):
        times = [s.elapsed_s for s in group]
        spans.append((phase, times[0], times[-1]))
    return [
        (phase, spans[i - 1][2] if i > 0 else start, end)
        for i, (phase, start, end) in enumerate(spans)
    ]


def render_chart(
    path: Path,
    samples: list[Sample],
    config: Config,
    critical_c: float,
    abort: Abort | None,
    cpu_model: str,
) -> None:
    import matplotlib

    matplotlib.use("Agg")
    from matplotlib import pyplot as plt
    from matplotlib.ticker import FuncFormatter, MaxNLocator

    surface, ink, muted = "#ffffff", "#191919", "#666666"
    grid, axis, series, context, critical = "#e7e7e7", "#c2c2c2", "#257de0", "#8c8c8c", "#dc3c3d"
    plt.rcParams.update(
        {
            "font.family": ["Noto Sans CJK JP", "DejaVu Sans"],
            "font.size": 9,
            "text.color": ink,
            "axes.edgecolor": axis,
            "axes.labelcolor": muted,
            "xtick.color": muted,
            "ytick.color": muted,
            "figure.facecolor": surface,
            "axes.facecolor": surface,
        }
    )

    times = [s.elapsed_s for s in samples]
    hottest = [s.reading.hottest_c for s in samples]
    core_min = [s.reading.core_min_c for s in samples]
    core_max = [s.reading.core_max_c for s in samples]
    x_end = max(times[-1], config.interval_s)

    fig, (temp_ax, load_ax, clock_ax) = plt.subplots(
        3, 1, sharex=True, figsize=(11, 7.5), height_ratios=[3.4, 1, 1], layout="constrained"
    )
    fig.suptitle("CPU 温度の推移", x=0.012, ha="left", fontsize=14, fontweight="bold")

    for ax in (temp_ax, load_ax, clock_ax):
        ax.spines[["top", "right"]].set_visible(False)
        ax.grid(axis="y", color=grid, linewidth=1)
        ax.set_axisbelow(True)
        ax.tick_params(length=0)
        ax.set_xlim(0, x_end)

    phase_labels = []
    for phase, start, end in phase_spans(samples):
        if start > 0:
            for ax in (temp_ax, load_ax, clock_ax):
                ax.axvline(start, color=axis, linewidth=1)
        label = temp_ax.text(
            (start + end) / 2, 0.975, PHASE_LABELS[phase],
            transform=temp_ax.get_xaxis_transform(), ha="center", va="top", color=muted,
        )
        phase_labels.append((label, start, end))

    y_bottom = math.floor((min(core_min) - 5) / 10) * 10
    temp_ax.set_ylim(y_bottom, critical_c + 14)
    temp_ax.set_yticks(range(y_bottom, int(critical_c) + 1, 10))
    temp_ax.yaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:.0f}°C"))
    temp_ax.set_title(
        f"{cpu_model} / {config.workers} ワーカー ({config.workload})",
        loc="left", color=muted, fontsize=9,
    )

    for value, name in ((config.limit_c, "停止閾値"), (critical_c, "Tjmax")):
        temp_ax.axhline(value, color=muted, linewidth=1.5, dashes=(4, 2.7))
        temp_ax.annotate(
            f"{name} {value:.0f}°C", (1, value), xytext=(-6, 3), textcoords="offset points",
            xycoords=temp_ax.get_yaxis_transform(), color=muted, ha="right", va="bottom",
        )

    temp_ax.fill_between(
        times, core_min, core_max, color=series, alpha=0.12, linewidth=0,
        label="コア温度の範囲 (最低〜最高)",
    )
    temp_ax.plot(
        times, hottest, color=series, linewidth=2,
        solid_joinstyle="round", solid_capstyle="round", label="最高温度 (パッケージと全コアの最大)",
    )
    peak_index = max(range(len(samples)), key=hottest.__getitem__)
    temp_ax.scatter(
        [times[peak_index]], [hottest[peak_index]], s=64, color=series,
        edgecolor=surface, linewidth=2, zorder=5,
    )
    peak_on_right_half = times[peak_index] > x_end / 2
    temp_ax.annotate(
        f"ピーク {hottest[peak_index]:.0f}°C",
        (times[peak_index], hottest[peak_index]),
        xytext=(-8 if peak_on_right_half else 8, 8), textcoords="offset points",
        ha="right" if peak_on_right_half else "left", va="bottom", fontweight="bold",
        bbox={"facecolor": surface, "edgecolor": "none", "pad": 1.5}, zorder=6,
    )
    temp_ax.legend(
        loc="lower right", bbox_to_anchor=(1.0, 1.0), ncols=2, frameon=False,
        labelcolor=muted, borderaxespad=0.3,
    )

    if abort is not None:
        abort_on_right_half = abort.elapsed_s > x_end / 2
        temp_ax.axvline(abort.elapsed_s, color=critical, linewidth=1.5)
        temp_ax.annotate(
            f"× 緊急停止: {abort.reason}",
            (abort.elapsed_s, 0.04), xycoords=temp_ax.get_xaxis_transform(),
            xytext=(-6 if abort_on_right_half else 6, 0), textcoords="offset points",
            ha="right" if abort_on_right_half else "left", va="bottom",
        )

    load_ax.step(
        times, [s.active_workers for s in samples], where="pre", color=context, linewidth=2,
    )
    load_ax.set_ylim(0, config.workers * 1.15)
    load_ax.yaxis.set_major_locator(MaxNLocator(nbins=4, integer=True))
    load_ax.set_title("負荷をかけているワーカー数", loc="left", color=muted, fontsize=9)

    clock_ax.plot(times, [s.mean_clock_ghz for s in samples], color=context, linewidth=2)
    clock_ax.set_ylim(bottom=0)
    clock_ax.set_title("全論理 CPU の平均クロック (GHz)", loc="left", color=muted, fontsize=9)
    clock_ax.set_xlabel("経過時間 (秒)")

    fig.canvas.draw()
    for label, start, end in phase_labels:
        span_px = temp_ax.transData.transform((end, 0))[0] - temp_ax.transData.transform((start, 0))[0]
        if label.get_window_extent().width > span_px:
            label.remove()

    fig.savefig(path, dpi=150)
    plt.close(fig)


def read_cpu_model() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return "CPU"


def parse_config(sensor: CoreTemp) -> tuple[Config, Path]:
    cpu_count = os.cpu_count() or 1
    highest_limit_c = sensor.critical_c - MIN_LIMIT_BELOW_CRITICAL_C
    parser = argparse.ArgumentParser(
        description="CPU に負荷をかけ、温度の推移を CSV と PNG に記録する。"
        "温度が停止閾値に達するか、サーマルスロットリングやセンサー異常を検出すると負荷を停止する。"
    )
    parser.add_argument("--idle", type=float, default=30, metavar="秒", help="負荷前に無負荷で記録する時間 (既定 30)")
    parser.add_argument("--load", type=float, default=300, metavar="秒", help="負荷をかける時間 (既定 300)")
    parser.add_argument("--cooldown", type=float, default=120, metavar="秒", help="負荷停止後に記録を続ける時間 (既定 120)")
    parser.add_argument("--ramp", type=float, default=30, metavar="秒", help="ワーカーを 1 から全数まで増やす時間 (既定 30)")
    parser.add_argument("--interval", type=float, default=0.5, metavar="秒", help=f"温度の監視周期。0.1〜{MAX_SAMPLING_INTERVAL_S:.0f} (既定 0.5)")
    parser.add_argument("--workers", type=int, default=cpu_count, metavar="数", help=f"負荷ワーカー数。1〜{cpu_count} (既定 {cpu_count})")
    parser.add_argument("--workload", choices=sorted(WORKLOADS), default="scalar", help="scalar: 整数演算。matmul: AVX を使う行列積 (既定 scalar)")
    parser.add_argument(
        "--limit", type=float, default=sensor.critical_c - DEFAULT_LIMIT_BELOW_CRITICAL_C, metavar="℃",
        help=f"負荷を停止する温度。この CPU では {highest_limit_c:.0f} 以下 "
        f"(既定 {sensor.critical_c - DEFAULT_LIMIT_BELOW_CRITICAL_C:.0f})",
    )
    parser.add_argument("--out-dir", type=Path, default=Path.cwd(), metavar="DIR", help="CSV と PNG の出力先 (既定 カレントディレクトリ)")
    args = parser.parse_args()

    if args.limit > highest_limit_c:
        parser.error(
            f"--limit は {highest_limit_c:.0f} 以下にしてください "
            f"(Tjmax {sensor.critical_c:.0f}°C から {MIN_LIMIT_BELOW_CRITICAL_C:.0f}°C の余裕を確保)"
        )
    if not 0.1 <= args.interval <= MAX_SAMPLING_INTERVAL_S:
        parser.error(f"--interval は 0.1〜{MAX_SAMPLING_INTERVAL_S:.0f} の範囲で指定してください")
    if not 1 <= args.workers <= cpu_count:
        parser.error(f"--workers は 1〜{cpu_count} の範囲で指定してください")
    if args.load <= 0 or min(args.idle, args.cooldown, args.ramp) < 0:
        parser.error("--load は正、--idle / --cooldown / --ramp は 0 以上で指定してください")

    config = Config(
        idle_s=args.idle,
        load_s=args.load,
        cooldown_s=args.cooldown,
        ramp_s=args.ramp,
        interval_s=args.interval,
        workers=args.workers,
        workload=args.workload,
        limit_c=args.limit,
    )
    return config, args.out_dir


def main() -> int:
    try:
        sensor = CoreTemp.discover()
    except SensorError as error:
        print(f"エラー: {error}", file=sys.stderr)
        return 1
    config, out_dir = parse_config(sensor)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"cpu-thermal-{datetime.now():%Y%m%d-%H%M%S}"
    csv_path, png_path = out_dir / f"{stem}.csv", out_dir / f"{stem}.png"

    print(
        f"停止閾値 {config.limit_c:.0f}°C / Tjmax {sensor.critical_c:.0f}°C / "
        f"{config.workers} ワーカー ({config.workload})",
        flush=True,
    )
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    recorder = Recorder(csv_path)
    interrupted = False
    abort = None
    try:
        abort = run_test(config, sensor, recorder)
    except KeyboardInterrupt:
        interrupted = True
        print("\n中断されました。負荷を停止し、ここまでの記録を出力します。", flush=True)
    finally:
        recorder.close()

    if recorder.samples:
        print_summary(recorder.samples)
        render_chart(png_path, recorder.samples, config, sensor.critical_c, abort, read_cpu_model())
        print(f"CSV: {csv_path}")
        print(f"PNG: {png_path}")
    if abort is not None:
        print(f"安全ガードにより停止: {abort.reason}", file=sys.stderr)
        return 1
    return 130 if interrupted else 0


if __name__ == "__main__":
    sys.exit(main())
