#!/usr/bin/env python3
"""Read-only перехват сырых evdev-событий для диагностики layout-fixer.

Не делает grab(), не создаёт устройств и не меняет состояние системы.
Каждое устройство открывается отдельным fd, поэтому демон может читать те же
клавиатуры параллельно.

Запуск:
    python3 layout_fixer_raw_capture.py [ПУТЬ_ВЫВОДА] [СЕКУНД]
    python3 layout_fixer_raw_capture.py --selftest

Устройства перечисляются заново каждую секунду: подключение Bluetooth-гарнитуры
или рестарт демона меняет набор /dev/input/event*, и жёсткий список в коде
молча переставал бы видеть события.

Формат строки (TSV):
    read_wall_ns  kernel_wall_ns  source  path  device  type  code  value  name

source: real | virtual-layout-fixer | virtual-ydotoold | other-virtual
kernel_wall_ns: sec*1e9 + usec*1000 из самого события ядра.
read_wall_ns: время чтения из /dev/input — разница с kernel_wall_ns показывает
задержку доставки события.
"""

from __future__ import annotations

import errno
import os
import selectors
import signal
import socket
import struct
import sys
import time
from pathlib import Path

from evdev import InputDevice, ecodes as e

EVENT = struct.Struct("llHHi")
POLL_SECONDS = 1.0
HEARTBEAT_SECONDS = 60.0

running = True


def stop(_signum, _frame):
    global running
    running = False


signal.signal(signal.SIGINT, stop)
signal.signal(signal.SIGTERM, stop)


def classify(name: str) -> str:
    """Отметить источник события: реальная клавиатура или наша инъекция."""
    low = name.lower()
    if "layout-fixer" in low:
        return "virtual-layout-fixer"
    if "ydotoold" in low:
        return "virtual-ydotoold"
    if "virtual" in low:
        return "other-virtual"
    return "real"


names: dict[int, str] = {}
paths: dict[int, str] = {}
sources: dict[int, str] = {}
states: dict[tuple[int, int], list[int]] = {}
counters = {"events": 0, "syn_dropped": 0, "unmatched_release": 0}
device_counters: dict[int, int] = {}


def emit(log, fd: int, data: bytes, read_wall_ns: int) -> None:
    """Разобрать пачку событий и записать их в лог."""
    for offset in range(0, len(data), EVENT.size):
        sec, usec, etype, code, value = EVENT.unpack_from(data, offset)
        kernel_wall_ns = sec * 1_000_000_000 + usec * 1000
        name = e.KEY.get(code, "") if etype == e.EV_KEY else e.SYN.get(code, "")
        if etype == e.EV_KEY:
            counters["events"] += 1
            device_counters[fd] = device_counters.get(fd, 0) + 1
            state_key = (fd, code)
            if value == 1:
                states.setdefault(state_key, []).append(read_wall_ns)
            elif value == 0:
                stack = states.get(state_key, [])
                if stack:
                    stack.pop()
                else:
                    counters["unmatched_release"] += 1
                    name += " [UNMATCHED_RELEASE]"
        elif etype == e.EV_SYN and code == e.SYN_DROPPED:
            counters["syn_dropped"] += 1
            name += " [QUEUE_OVERFLOW]"
        log.write(
            f"{read_wall_ns}\t{kernel_wall_ns}\t"
            f"{sources.get(fd, '?')}\t{paths.get(fd, '?')}\t{names.get(fd, '?')}\t"
            f"{etype}\t{code}\t{value}\t{name}\n"
        )


def open_devices(selector, log, known: set[str]) -> None:
    """Открыть все /dev/input/event*, которых ещё не открыто."""
    for path in sorted(Path("/dev/input").glob("event*")):
        key = str(path)
        if key in known:
            continue
        try:
            device = InputDevice(key)
        except OSError as exc:
            log.write(f"# open {key}: {exc}\n")
            continue
        known.add(key)
        names[device.fd] = device.name
        paths[device.fd] = key
        sources[device.fd] = classify(device.name)
        os.set_blocking(device.fd, False)
        selector.register(device.fd, selectors.EVENT_READ, device)
        log.write(f"# OPEN\t{key}\t{device.name}\t{sources[device.fd]}\n")


def close_missing(selector, log, known: set[str]) -> None:
    """Закрыть устройства, которых больше нет (отключили, переподключили с другим номером)."""
    present = {str(p) for p in Path("/dev/input").glob("event*")}
    gone = known - present
    if not gone:
        return
    for fd, path in list(paths.items()):
        if path not in gone:
            continue
        log.write(f"# REMOVE\t{path}\t{names.get(fd, '?')}\n")
        try:
            selector.unregister(fd)
        except KeyError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass
        names.pop(fd, None)
        paths.pop(fd, None)
        sources.pop(fd, None)
        device_counters.pop(fd, None)
        known.discard(path)


def selftest() -> int:
    """Проверить разбор событий без обращения к реальным устройствам."""
    out = Path("/tmp/opencode/layout-fixer-selftest.tsv")
    fd = 999
    names[fd] = "selftest device"
    paths[fd] = "/dev/input/event999"
    sources[fd] = "real"
    now = time.time_ns()
    sec, usec = divmod(now // 1000, 1_000_000)
    payload = b"".join(
        [
            EVENT.pack(sec, usec, e.EV_KEY, e.KEY_A, 1),
            EVENT.pack(sec, usec, e.EV_KEY, e.KEY_A, 0),
            EVENT.pack(sec, usec, e.EV_SYN, e.SYN_REPORT, 0),
            EVENT.pack(sec, usec, e.EV_KEY, e.KEY_B, 0),
            EVENT.pack(sec, usec, e.EV_SYN, e.SYN_DROPPED, 0),
        ]
    )
    with out.open("w", encoding="utf-8", buffering=1) as log:
        log.write("read_wall_ns\tkernel_wall_ns\tsource\tpath\tdevice\t"
                  "type\tcode\tvalue\tname\n")
        emit(log, fd, payload, now)
        log.write(f"# SUMMARY\t{counters}\n")
    expected = {"events": 3, "syn_dropped": 1, "unmatched_release": 1}
    ok = counters == expected
    print(f"counters={counters} ожидалось={expected} -> {'OK' if ok else 'FAIL'}")
    print(out.read_text(encoding="utf-8"))
    return 0 if ok else 1


def main() -> int:
    if "--selftest" in sys.argv:
        return selftest()

    out = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/opencode/layout-fixer-raw-capture.tsv")
    max_seconds = float(sys.argv[2]) if len(sys.argv) > 2 else 3600.0

    with out.open("w", encoding="utf-8", buffering=1) as log:
        selector = selectors.DefaultSelector()
        log.write(
            f"# capture start wall={time.time():.6f} pid={os.getpid()} "
            f"host={socket.gethostname()} argv={' '.join(sys.argv)} "
            f"max_seconds={max_seconds}\n"
        )
        log.write(
            "read_wall_ns\tkernel_wall_ns\tsource\tpath\tdevice\t"
            "type\tcode\tvalue\tname\n"
        )
        known: set[str] = set()
        buffers: dict[int, bytes] = {}
        deadline = time.monotonic() + max_seconds
        next_poll = 0.0
        next_beat = time.monotonic() + HEARTBEAT_SECONDS
        try:
            while running and time.monotonic() < deadline:
                now = time.monotonic()
                if now >= next_poll:
                    open_devices(selector, log, known)
                    close_missing(selector, log, known)
                    next_poll = now + POLL_SECONDS
                if now >= next_beat:
                    log.write(
                        f"# HEARTBEAT\t{time.time():.6f}\tdevices={len(paths)}\t{counters}\n"
                    )
                    next_beat = now + HEARTBEAT_SECONDS

                for key, _ in selector.select(timeout=0.2):
                    fd = int(key.fd)
                    try:
                        chunk = os.read(fd, 4096)
                    except BlockingIOError:
                        continue
                    except OSError as exc:
                        if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                            log.write(f"# read {paths.get(fd, fd)}: {exc}\n")
                        continue
                    if not chunk:
                        continue
                    read_wall_ns = time.time_ns()
                    data = buffers.get(fd, b"") + chunk
                    usable = len(data) - (len(data) % EVENT.size)
                    buffers[fd] = data[usable:]
                    emit(log, fd, data[:usable], read_wall_ns)
        finally:
            for key in list(selector.get_map().values()):
                device = key.data
                selector.unregister(device.fd)
                device.close()
            outstanding = []
            for (fd, code), stack in states.items():
                for wall_ns in stack:
                    outstanding.append((wall_ns, names.get(fd, "?"), code))
            log.write(f"# SUMMARY\t{counters}\n")
            log.write("# PER_DEVICE\n")
            for fd, count in sorted(device_counters.items(), key=lambda kv: -kv[1]):
                log.write(
                    f"# {count}\t{sources.get(fd, '?')}\t{paths.get(fd, '?')}\t{names.get(fd, '?')}\n"
                )
            if outstanding:
                log.write("# OUTSTANDING_PRESSES\n")
                for wall_ns, device, code in sorted(outstanding):
                    log.write(f"# {wall_ns}\t{device}\t{code}\t{e.KEY.get(code, '?')}\n")
            else:
                log.write("# OUTSTANDING_PRESSES none\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
