"""
check_all_speeds.py -- проверка всех скоростей SLCAN (S0..S8) на плате.

Работает напрямую по TCP (SLCAN поверх сокета): не нужны vs_can_lib и CANable.
Два канала платы (порт 2001 = FDCAN2, порт 2002 = FDCAN1) стоят на одной шине
и подтверждают кадры друг другу.

Для каждой скорости:
  1. закрыть оба канала (C), задать скорость (S<код>), открыть (O);
  2. FRAMES_PER_DIR кадров A -> B, каждый ждём на B;
  3. FRAMES_PER_DIR кадров B -> A, каждый ждём на A;
  4. опросить счётчики с порта 2003 (если STAT_CHECK = True);
  5. закрыть оба канала.
В конце печатает таблицу по всем скоростям.
"""

import random
import socket
import time

PLATE_HOST = "192.168.0.18"
PORT_A = 2001          # канал 1 (FDCAN2)
PORT_B = 2002          # канал 0 (FDCAN1)
STAT_PORT = 2003

# (код SLCAN, битрейт бит/с) -- какие скорости проверять
SPEEDS = [
    (0, 10000),
    (1, 20000),
    (2, 50000),
    (3, 100000),
    (4, 125000),
    (5, 250000),
    (6, 500000),
    (7, 800000),
    (8, 1000000),
]

FRAMES_PER_DIR = 10    # кадров в каждую сторону на каждой скорости
TEST_ID = 0x123        # стандартный ID тестового кадра
TIMEOUT_S = 3.0        # сколько ждать эха одного кадра
SETTLE_S = 1.0         # пауза после открытия каналов (встать на шину)
STAT_CHECK = True      # опрашивать счётчики с порта 2003 после каждой скорости


def parse_frame(line):
    """Разбирает строку SLCAN 'tIIIDLDATA'. Возвращает (id, data) или None."""
    line = line.strip()
    if len(line) < 5 or line[:1] != b"t":
        return None
    try:
        fid = int(line[1:4], 16)
        dlc = int(line[4:5], 16)
        data = bytes.fromhex(line[5:5 + 2 * dlc].decode("ascii"))
    except ValueError:
        return None
    if len(data) != dlc:
        return None
    return fid, data


def frame_bytes(data):
    """Строка SLCAN для передачи: t, ID (3 hex), DLC, данные, CR."""
    return ("t%03X%d%s\r" % (TEST_ID, len(data), data.hex().upper())).encode("ascii")


class Link:
    """Один TCP-канал платы с буфером приёма (строки делятся по CR)."""

    def __init__(self, host, port, name):
        self.name = name
        self.sock = socket.create_connection((host, port), timeout=TIMEOUT_S)
        self.buf = b""

    def send(self, data):
        self.sock.sendall(data)

    def poll(self, wait_s):
        """Ждёт wait_s секунд и возвращает все принятые кадры."""
        frames = []
        end = time.time() + wait_s
        while True:
            while b"\r" in self.buf:
                line, self.buf = self.buf.split(b"\r", 1)
                fr = parse_frame(line)
                if fr is not None:
                    frames.append(fr)
            remaining = end - time.time()
            if remaining <= 0:
                break
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                raise ConnectionError(self.name + ": плата закрыла соединение")
            self.buf += chunk
        return frames

    def close(self):
        self.sock.close()


def rnd_data():
    return bytes(random.randrange(256) for _ in range(8))


def send_and_wait(src, dst, data):
    """Шлёт один кадр с src и ждёт его на dst. Возвращает 'ok', 'mismatch' или 'timeout'."""
    dst.poll(0.0)                       # выбросить старые кадры
    src.send(frame_bytes(data))
    result = "timeout"
    end = time.time() + TIMEOUT_S
    while time.time() < end:
        for fid, fdata in dst.poll(0.02):
            if fid != TEST_ID:
                continue
            if fdata == data:
                return "ok"
            result = "mismatch"
    return result


def query_stat():
    """Запрашивает счётчики с порта 2003. Возвращает {'CH0': {...}, 'CH1': {...}}."""
    s = socket.create_connection((PLATE_HOST, STAT_PORT), timeout=TIMEOUT_S)
    try:
        s.sendall(b"?")
        buf = b""
        while not buf.endswith(b"END\r\n"):
            chunk = s.recv(1024)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()

    result = {}
    for line in buf.decode("ascii", errors="replace").splitlines():
        if not line.startswith("CH"):
            continue
        name, *pairs = line.split()
        fields = {}
        for p in pairs:
            key, _, val = p.partition("=")
            fields[key] = val
        result[name] = fields
    return result


def stat_summary(stat):
    """Сводка по счётчикам обоих каналов для таблицы."""
    if not stat:
        return "нет ответа с 2003"
    err = 0
    tec = 0
    bus_off = 0
    for ch in stat.values():
        err += int(ch.get("err_frames", 0))
        tec = max(tec, int(ch.get("tec_max", 0)))
        bus_off += int(ch.get("bus_off_ev", 0))
    return "err_frames=%d tec_max=%d bus_off=%d" % (err, tec, bus_off)


def open_pair(a, b, code):
    for link in (a, b):
        link.send(b"C\r")
        link.poll(0.1)
        link.send(("S%d\r" % code).encode("ascii"))
        link.poll(0.1)
        link.send(b"O\r")
        link.poll(0.1)
    time.sleep(SETTLE_S)


def close_pair(a, b):
    for link in (a, b):
        try:
            link.send(b"C\r")
            link.poll(0.05)
        except OSError:
            pass


def main():
    random.seed(2026)
    a = Link(PLATE_HOST, PORT_A, "A(2001,FDCAN2)")
    b = Link(PLATE_HOST, PORT_B, "B(2002,FDCAN1)")
    rows = []

    try:
        for code, bps in SPEEDS:
            row = {"code": "S%d" % code, "bps": bps, "ab": 0, "ba": 0,
                   "ab_fail": {}, "ba_fail": {}, "error": None, "stat": None}
            print("=== S%d (%d бит/с) ===" % (code, bps))
            try:
                open_pair(a, b, code)

                for _ in range(FRAMES_PER_DIR):
                    r = send_and_wait(a, b, rnd_data())
                    if r == "ok":
                        row["ab"] += 1
                    else:
                        row["ab_fail"][r] = row["ab_fail"].get(r, 0) + 1

                for _ in range(FRAMES_PER_DIR):
                    r = send_and_wait(b, a, rnd_data())
                    if r == "ok":
                        row["ba"] += 1
                    else:
                        row["ba_fail"][r] = row["ba_fail"].get(r, 0) + 1

                print("  A->B: %d/%d   B->A: %d/%d" %
                      (row["ab"], FRAMES_PER_DIR, row["ba"], FRAMES_PER_DIR))
            except Exception as e:
                row["error"] = str(e)
                print("  ОШИБКА: %s" % e)

            if STAT_CHECK:
                try:
                    row["stat"] = query_stat()
                    print("  счётчики: " + stat_summary(row["stat"]))
                except Exception as e:
                    print("  счётчики не получены: %s" % e)

            close_pair(a, b)
            rows.append(row)
            print()
    finally:
        a.close()
        b.close()

    print("=" * 78)
    print("ИТОГ")
    print("=" * 78)
    print("%-5s %9s  %-9s %-9s %-8s %s" % ("код", "бит/с", "A->B", "B->A", "статус", "счётчики"))
    all_ok = True
    for row in rows:
        ok = (row["error"] is None and row["ab"] == FRAMES_PER_DIR and row["ba"] == FRAMES_PER_DIR)
        all_ok = all_ok and ok
        status = "OK" if ok else "ОШИБКА"
        stat_text = stat_summary(row["stat"]) if STAT_CHECK else "-"
        print("%-5s %9d  %-9s %-9s %-8s %s" % (
            row["code"], row["bps"],
            "%d/%d" % (row["ab"], FRAMES_PER_DIR),
            "%d/%d" % (row["ba"], FRAMES_PER_DIR),
            status, stat_text))
        if row["ab_fail"] or row["ba_fail"]:
            print("        причины: A->B %s, B->A %s" % (row["ab_fail"] or "-", row["ba_fail"] or "-"))
        if row["error"]:
            print("        исключение: %s" % row["error"])
    print()
    print("Все скорости прошли" if all_ok else "Есть скорости с ошибками (см. выше)")


if __name__ == "__main__":
    main()
