"""
stat_query_merged.py -- запрос счётчиков CAN у платы через сервер на порту 2003.

Бинарный формат (см. stat_server.c). На каждый '?' плата присылает
NUM_CHANNELS блоков по 144 байта: заголовок 8 байт + 34 поля uint32 (little-endian).

Таблица выводится на одном месте, изменения подсвечиваются, при сбросе
накопительного счётчика начинается новый блок.
"""

import os
import socket
import struct
import sys
import time

PLATE_HOST = "192.168.1.123"
STAT_PORT = 2003
TIMEOUT_S = 3.0
REPEAT_PAUSE_S = 10.0

NUM_CHANNELS = 2
HDR_SIZE = 8
FIELDS_COUNT = 34

# Порядок полей ДОЛЖЕН совпадать с CanTask_PackStats() в can_task.c (w[0..33]).
FIELDS = [
    "tec", "rec", "tec_max", "rec_max", "err_frames", "last_lec",
    "rx_ok", "rx_q_drop", "rx_irq", "rx_resid", "fifo_fill_max",
    "fifo0_lost", "fifo1_lost", "tx_ok", "tx_drop", "tx_full", "tx_evt_lost",
    "pea", "ped", "elo", "wdi", "ara",
    "err_stuff", "err_form", "err_ack", "err_bit1", "err_bit0", "err_crc",
    "warn_cnt", "passive_cnt", "bus_off_cnt",
    "bus_off", "passive", "warning",   # флаги состояния (0/1), в таблице не выводятся
]
STATE_FLAGS = ("bus_off", "passive", "warning")
assert len(FIELDS) == FIELDS_COUNT

# Поля, которые отражают текущее состояние и могут уменьшаться без сброса платы
NON_MONOTONIC_KEYS = {"tec", "rec", "last_lec", "state"}

# Накопительные счётчики ошибок: при росте подсвечиваются красным
ERROR_KEYS = {
    "rx_q_drop", "fifo0_lost", "fifo1_lost", "tx_drop", "tx_full", "tx_evt_lost",
    "pea", "ped", "elo", "wdi", "ara",
    "err_stuff", "err_form", "err_ack", "err_bit1", "err_bit0", "err_crc",
    "warn_cnt", "passive_cnt", "bus_off_cnt", "err_frames",
}

# Счётчики успешной работы: при росте подсвечиваются зелёным
GOOD_KEYS = {"rx_ok", "rx_irq", "tx_ok"}

# Счётчики, которые растут и падают: зелёный при уменьшении, красный при росте
TEC_REC_KEYS = {"tec", "rec"}

# Расшифровка кодов LEC по стандарту Bosch M_CAN (STM32 FDCAN)
LEC_NAMES = {
    "0": "NO_ERR",
    "1": "STUFF",
    "2": "FORM",
    "3": "ACK",
    "4": "BIT1",
    "5": "BIT0",
    "6": "CRC",
    "7": "NO_CHG",
}

# ANSI-цвета
CLR_RESET = "\033[0m"
CLR_GREEN = "\033[92m"
CLR_RED = "\033[91m"
CLR_YELLOW = "\033[93m"

if os.name == "nt":
    os.system("")


def recv_exact(sock, n):
    """TCP -- поток байтов, recv может вернуть меньше n. Читаем в цикле."""
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("плата закрыла соединение")
        buf += chunk
    return bytes(buf)


def read_block(sock):
    """Читает один блок канала. Возвращает (имя канала, {поле: строка})."""
    hdr = recv_exact(sock, HDR_SIZE)
    if hdr[0:2] != b"ST" or hdr[2] != 1:
        raise ValueError(f"неверный заголовок блока: {hdr[:4]!r}")

    channel = hdr[3]
    count = hdr[4]
    if count != FIELDS_COUNT:
        raise ValueError(f"плата прислала {count} полей, ожидалось {FIELDS_COUNT}")

    values = struct.unpack("<%dI" % count, recv_exact(sock, 4 * count))
    kv = dict(zip(FIELDS, (str(v) for v in values)))

    # Состояние узла собирается из флагов, как в CanTask_FormatStats
    if kv["bus_off"] == "1":
        kv["state"] = "BUS_OFF"
    elif kv["passive"] == "1":
        kv["state"] = "PASSIVE"
    elif kv["warning"] == "1":
        kv["state"] = "WARNING"
    else:
        kv["state"] = "ACTIVE"

    return f"CH{channel}", kv


def query_once(sock):
    """Шлёт '?' и читает NUM_CHANNELS блоков. Возвращает (channels, all_keys)."""
    sock.sendall(b"?")
    channels = {}
    for _ in range(NUM_CHANNELS):
        ch_name, kv = read_block(sock)
        channels[ch_name] = kv

    all_keys = ["state"] + [k for k in FIELDS if k not in STATE_FLAGS]
    return channels, all_keys


def try_int(val_str):
    try:
        return int(val_str)
    except (ValueError, TypeError):
        return None


def format_display_value(key, val_str):
    """Для last_lec добавляет текстовое имя кода."""
    if key == "last_lec" and val_str in LEC_NAMES:
        return f"{val_str} ({LEC_NAMES[val_str]})"
    return val_str


def get_highlight_color(key, val_str, prev_val_str, is_new_block):
    """ANSI-цвет, если значение изменилось с прошлого шага, иначе пустая строка."""
    if is_new_block or prev_val_str is None or val_str == prev_val_str:
        return ""

    if key in ERROR_KEYS:
        return CLR_RED
    if key in GOOD_KEYS:
        return CLR_GREEN
    if key in TEC_REC_KEYS:
        cur_n, prev_n = try_int(val_str), try_int(prev_val_str)
        if cur_n is not None and prev_n is not None:
            return CLR_RED if cur_n > prev_n else CLR_GREEN
    if key == "state":
        return CLR_GREEN if val_str == "ACTIVE" else CLR_RED
    if key == "last_lec":
        return CLR_GREEN if val_str in ("0", "7") else CLR_RED

    return CLR_YELLOW


def render_table(
        block_num,
        query_num,
        start_time,
        channels,
        all_keys,
        prev_channels,
        prev_lines_count,
        is_new_block,
):
    """Рисует таблицу на одном месте консоли, подсвечивает изменения."""
    if not is_new_block and prev_lines_count > 0:
        sys.stdout.write(f"\033[{prev_lines_count}A\033[J")

    ch_names = list(channels.keys())
    col_w = 15
    key_w = 22

    header_title = (f"=== Блок #{block_num} (старт {start_time}) | "
                    f"Запрос #{query_num} ({time.strftime('%H:%M:%S')}) ===")
    table_header = f"{'Параметр':<{key_w}} | " + " | ".join(f"{ch:>{col_w}}" for ch in ch_names)
    sep_line = "-" * len(table_header)

    lines = [header_title, table_header, sep_line]

    for key in all_keys:
        row_vals = []
        row_changed = False

        for ch in ch_names:
            raw_val = channels[ch].get(key, "-")
            prev_val = prev_channels.get(ch, {}).get(key)
            color = get_highlight_color(key, raw_val, prev_val, is_new_block)

            disp_val = format_display_value(key, raw_val)
            padded_val = f"{disp_val:>{col_w}}"
            if color:
                padded_val = f"{color}{padded_val}{CLR_RESET}"
                row_changed = True
            row_vals.append(padded_val)

        key_label = f"{key:<{key_w}}"
        if row_changed:
            key_label = f"{CLR_YELLOW}{key_label}{CLR_RESET}"

        lines.append(f"{key_label} | " + " | ".join(row_vals))

    lines.append("=" * len(table_header))

    output = "\n".join(lines) + "\n"
    sys.stdout.write(output)
    sys.stdout.flush()
    return len(lines)


def get_errors(repeats=10**9):
    """Опрашивает плату repeats раз с паузой REPEAT_PAUSE_S между запросами."""
    sock = socket.create_connection((PLATE_HOST, STAT_PORT), timeout=TIMEOUT_S)

    last_nums = {}       # {(ch_name, key): int_value}
    prev_channels = {}   # {'CH0': {'state': 'ACTIVE', ...}}
    block_num = 1
    block_start_time = time.strftime("%H:%M:%S")
    prev_lines_count = 0

    try:
        for i in range(repeats):
            if i > 0:
                time.sleep(REPEAT_PAUSE_S)

            channels, all_keys = query_once(sock)

            counter_decreased = False
            current_nums = {}

            for ch_name, kv in channels.items():
                for key, val_str in kv.items():
                    num_val = try_int(val_str)
                    if num_val is not None:
                        current_nums[(ch_name, key)] = num_val
                        if key not in NON_MONOTONIC_KEYS:
                            prev_val = last_nums.get((ch_name, key))
                            if prev_val is not None and num_val < prev_val:
                                counter_decreased = True

            is_new_block = (i == 0) or counter_decreased
            if counter_decreased:
                block_num += 1
                block_start_time = time.strftime("%H:%M:%S")
                prev_lines_count = 0

            prev_lines_count = render_table(
                block_num=block_num,
                query_num=i + 1,
                start_time=block_start_time,
                channels=channels,
                all_keys=all_keys,
                prev_channels=prev_channels,
                prev_lines_count=prev_lines_count,
                is_new_block=is_new_block,
            )
            last_nums = current_nums
            prev_channels = channels

    except KeyboardInterrupt:
        print("\nОстановлено пользователем.")
    finally:
        sock.close()


if __name__ == "__main__":
    repeats = int(sys.argv[1]) if len(sys.argv) > 1 else 10**9
    get_errors(repeats)