"""Health of the Pi itself (CPU, memory, disk), read from /proc and /sys."""
import shutil
import time
from pathlib import Path

CPU_SAMPLE_S = 1.0


def _cpu_times(root):
    """(busy, total) jiffies of all cores since boot."""
    # user nice system idle iowait irq softirq steal (guest time is already part of user)
    times = [int(v) for v in (root / "proc/stat").read_text().split("\n", 1)[0].split()[1:9]]
    total = sum(times)
    return total - times[3] - times[4], total


def cpu_usage(root, sleep=time.sleep):
    busy, total = _cpu_times(root)
    sleep(CPU_SAMPLE_S)
    busy_after, total_after = _cpu_times(root)
    return round(100 * (busy_after - busy) / (total_after - total), 1)


def _meminfo_mb(root, key):
    for line in (root / "proc/meminfo").read_text().splitlines():
        name, value = line.split(":", 1)
        if name == key:
            return int(value.split()[0]) // 1024  # the file is in KiB
    raise ValueError(f"{key} not in meminfo")


def _disk_used_pct(root):
    usage = shutil.disk_usage(root)
    return round(100 * usage.used / (usage.used + usage.free), 1)  # as df does


def collect(root=Path("/"), errors=None, sleep=time.sleep):
    """One sample as a flat dict. A value that cannot be read is None and, if
    `errors` is a dict, its error is added to it."""
    readers = {
        "cpu_temp": lambda: round(int((root / "sys/class/thermal/thermal_zone0/temp").read_text()) / 1000, 1),
        "cpu_usage": lambda: cpu_usage(root, sleep),
        "load_1m": lambda: float((root / "proc/loadavg").read_text().split()[0]),
        "mem_total_mb": lambda: _meminfo_mb(root, "MemTotal"),
        "mem_available_mb": lambda: _meminfo_mb(root, "MemAvailable"),
        "disk_used_pct": lambda: _disk_used_pct(root),
        "uptime_s": lambda: int(float((root / "proc/uptime").read_text().split()[0])),
    }
    sample = {}
    for name, read in readers.items():
        try:
            sample[name] = read()
        except Exception as exc:  # one unreadable value must not drop the others
            sample[name] = None
            if errors is not None:
                errors[name] = f"{type(exc).__name__}: {exc}"
    return sample
