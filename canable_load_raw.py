"""Вариант 1: ПК -> CANable (pyserial) -> шина -> FDCAN1 платы -> TCP 2002 -> ПК.
Приём и разбор строк платы сделаны напрямую через сокет.
Добавлено: проверка подтверждений адаптера (probe до теста) и счётчики
ответов адаптера во время теста.

Перед запуском: pip install pyserial; плата с ETH_BENCH_MODE=0, порт 2002 на канале 0.
"""
import socket
import struct
import threading
import time

import serial

# ============================================================
#                        НАСТРОЙКИ
# ============================================================
PLATE_HOST = "192.168.0.18"
PLATE_PORT = 2002              # после правки это канал 0 (FDCAN1)
CANABLE_PORT = "COM8"          # COM-порт CANable
CAN_SPEED_CMD = b"S8\r"        # S8 = 1 Мбит/с
TEST_CAN_ID = 0x123
PROBE_CAN_ID = 0x7FE           # ID проверочных кадров (не путать с тестовыми)
PROBE_FRAMES = 10              # сколько кадров послать по одному перед тестом
CHECK_XOR = 0xA5A5A5A5
DURATION_S = 300               # секунд непрерывной отправки
BATCH = 500                    # кадров в одной записи в COM-порт
RX_TIMEOUT_S = 0.2
DRAIN_IDLE_S = 2.0             # после остановки отправки: сколько ждать без новых строк
PROGRESS_EVERY_S = 10.0


def make_line(seq, can_id=TEST_CAN_ID):
    """Кадр в SLCAN: t + ID (3 hex) + DLC + 8 байт данных (hex) + CR.
    Для тестовых кадров данные содержат seq и контрольную часть."""
    data = struct.pack(">II", seq & 0xFFFFFFFF, (seq ^ CHECK_XOR) & 0xFFFFFFFF)
    return f"t{can_id:03X}8{data.hex().upper()}\r".encode("ascii")


def plate_open():
    """Подключаемся к плате на 2002 и открываем канал: S8, O."""
    sock = socket.create_connection((PLATE_HOST, PLATE_PORT), timeout=RX_TIMEOUT_S)
    sock.sendall(b"S8\rO\r")
    buf = b""
    deadline = time.time() + 5
    while buf.count(b"\r") < 2 and time.time() < deadline:
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            continue
        if not chunk:
            raise RuntimeError("плата закрыла соединение")
        buf += chunk
    if b"\a" in buf or buf.count(b"\r") < 2:
        raise RuntimeError(f"плата не открыла канал, ответ: {buf!r}")
    print(f"[PLATE] канал открыт, ответы платы: {buf!r}")
    return sock


def canable_open():
    """Открываем CANable: C (на всякий случай), S8, O."""
    ser = serial.Serial(CANABLE_PORT, 115200, timeout=0.05)
    ser.write(b"C\r")
    time.sleep(0.2)
    ser.reset_input_buffer()
    ser.write(CAN_SPEED_CMD)
    time.sleep(0.1)
    ser.write(b"O\r")
    time.sleep(0.2)
    reply = ser.read(256)
    if b"\a" in reply:
        raise RuntimeError(f"CANable вернул ошибку: {reply!r}")
    print(f"[CANABLE] канал открыт, ответ: {reply!r}")
    return ser


def canable_status(ser, label):
    ser.reset_input_buffer()
    ser.write(b"V\r")
    time.sleep(0.2)
    ver = ser.read(256)
    ser.write(b"F\r")
    time.sleep(0.2)
    flags = ser.read(256)
    print(f"[CANABLE {label}] V (версия): {ver!r}")
    print(f"[CANABLE {label}] F (флаги): {flags!r}")


def probe_acks(ser):
    """Проверка ДО теста: шлём PROBE_FRAMES кадров по одному и смотрим,
    что адаптер ответил на каждый. Возвращает True, если подтверждения приходят.
    Кадры идут с ID PROBE_CAN_ID и на счёт теста не влияют (ПК их игнорирует)."""
    ser.reset_input_buffer()
    per_frame = []
    for _ in range(PROBE_FRAMES):
        ser.write(make_line(0, PROBE_CAN_ID))
        time.sleep(0.05)
        per_frame.append(ser.read(ser.in_waiting))
    total = b"".join(per_frame)
    print(f"[PROBE] ответы адаптера по кадрам (по одному): {per_frame!r}")
    if not total:
        print("[PROBE] адаптер НЕ присылает подтверждений на кадры. "
              "Счёт подтверждений в тесте работать не будет.")
        return False
    n_z = total.count(b"z")
    n_Z = total.count(b"Z")
    n_cr = total.count(b"\r")
    n_bel = total.count(b"\a")
    print(f"[PROBE] подтверждения есть: z={n_z} Z={n_Z} CR={n_cr} BEL={n_bel}")
    return True


def collect_replies(ser, st):
    """Забирает всё, что адаптер успел ответить, и считает ответы по типам:
    z и Z -- подтверждение передачи кадра (Lawicel), CR -- ответ 'ок',
    BEL (\\a) -- ошибка."""
    back = ser.read(ser.in_waiting)
    st["ack_z"] += back.count(b"z")
    st["ack_Z"] += back.count(b"Z")
    st["ack_cr"] += back.count(b"\r")
    st["ack_bel"] += back.count(b"\a")


def handle_line(line, st):
    """Разбирает строку от платы. Ответы \\r и прочее игнорируем.
    Кадры с чужим ID (проверочные) считаются отдельно и не влияют на тест."""
    if len(line) < 5 or line[0] != "t":
        return
    try:
        can_id = int(line[1:4], 16)
        dlc = int(line[4], 16)
        data = bytes.fromhex(line[5:5 + 2 * dlc])
    except ValueError:
        st["bad_format"] += 1
        return
    if can_id != TEST_CAN_ID:
        st["other_id"] += 1
        return
    if dlc != 8 or len(data) != 8:
        st["bad_format"] += 1
        return

    seq, check = struct.unpack(">II", data)
    if check != (seq ^ CHECK_XOR) & 0xFFFFFFFF:
        st["corrupted"] += 1
        return
    if seq != st["next"]:
        st["seq_breaks"] += 1
        if seq > st["next"]:
            st["lost"] += seq - st["next"]
        else:
            st["out_of_order"] += 1
        if st["seq_breaks"] <= 10:
            print(f"<Error> разрыв: ожидали {st['next']}, пришло {seq}")
    st["next"] = seq + 1
    st["received"] += 1


def sender(ser, st, sender_done, abort):
    """Поток 1: непрерывно пишет пачки кадров в COM-порт CANable."""
    seq = 0
    st["send_start"] = time.perf_counter()
    try:
        while not abort.is_set() and time.perf_counter() - st["send_start"] < DURATION_S:
            ser.write(b"".join(make_line(seq + i) for i in range(BATCH)))
            seq += BATCH
            st["sent"] = seq
            collect_replies(ser, st)
    except Exception as e:
        st["sender_error"] = repr(e)
        print(f"<Error> отправка остановилась: {e!r}, записано кадров: {seq}")
    finally:
        st["send_end"] = time.perf_counter()
        sender_done.set()


def receiver(sock, st, sender_done, abort):
    """Поток 2: читает строки с платы (порт 2002) и проверяет их."""
    buf = b""
    last_rx = time.perf_counter()
    last_print = time.perf_counter()
    prev_sent = 0          # значения на прошлой строке прогресса (для приростов)
    prev_recv = 0
    try:
        while True:
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                chunk = None
            if chunk == b"":
                break                      # плата закрыла соединение
            if chunk:
                last_rx = time.perf_counter()
                buf += chunk
                *lines, buf = buf.split(b"\r")
                for raw in lines:
                    handle_line(raw.decode("ascii", "replace"), st)

            now = time.perf_counter()
            if now - last_print >= PROGRESS_EVERY_S:
                el = now - st["send_start"]
                dt = now - last_print                  # реальный интервал между строками
                d_sent = st["sent"] - prev_sent        # отправлено за интервал
                d_recv = st["received"] - prev_recv    # принято с платы за интервал
                print(f"[{time.strftime('%H:%M:%S')}] t={el:6.1f} с | "
                      f"за {dt:4.1f} с: отправлено +{d_sent} ({d_sent / dt:.0f}/с), "
                      f"принято с платы +{d_recv} ({d_recv / dt:.0f}/с) | "
                      f"всего: отправлено {st['sent']}, принято {st['received']} | "
                      f"разрывов {st['seq_breaks']} | "
                      f"подтверждений адаптера {st['ack_z'] + st['ack_Z'] + st['ack_cr']}")
                # (обратные слеши только вне f-строк: Python 3.10 их внутри {} не принимает)
                prev_sent = st["sent"]
                prev_recv = st["received"]
                last_print = now
            if sender_done.is_set() and (st["received"] >= st["sent"]
                                         or now - last_rx > DRAIN_IDLE_S):
                break
    except Exception as e:
        st["receiver_error"] = repr(e)
        print(f"<Error> приём остановился: {e!r}")
        abort.set()
    finally:
        st["recv_end"] = time.perf_counter()


def report(st):
    send_dt = st["send_end"] - st["send_start"]
    recv_dt = st["recv_end"] - st["send_start"]
    acks = st["ack_z"] + st["ack_Z"] + st["ack_cr"]
    print()
    print("=" * 60)
    print("ИТОГ (вариант 1: сырой сокет): ПК -> CANable -> FDCAN1 платы -> 2002 -> ПК")
    print("=" * 60)
    print(f"Отправка:  {st['sent']} кадров за {send_dt:.1f} с = {st['sent'] / send_dt:.0f} кадров/с")
    print(f"Приём:     {st['received']} кадров, примерно {st['received'] / recv_dt:.0f} кадров/с "
          f"за весь тест")
    print(f"Недостача:                 {st['sent'] - st['received']}")
    print(f"Пропущено (по seq):        {st['lost']} (разрывов: {st['seq_breaks']})")
    print(f"Искажённых кадров:         {st['corrupted']}")
    print(f"Строк с неверным форматом: {st['bad_format']}")
    print(f"Кадров с чужим ID (проба): {st['other_id']}")
    print(f"Не по порядку:             {st['out_of_order']}")
    print()
    print("Подтверждения адаптера (ответы на кадры от ПК):")
    print(f"  z (подтверждение):       {st['ack_z']}")
    print(f"  Z (подтверждение):       {st['ack_Z']}")
    print(f"  CR (ответ ок):           {st['ack_cr']}")
    print(f"  BEL (ошибка):            {st['ack_bel']}")
    if st["probe_acks_ok"]:
        print(f"  не подтверждено адаптером: {st['sent'] - acks} "
              f"(= отправлено - z - Z - CR; это НЕ потери на шине, см. сверку)")
    else:
        print("  <Внимание> в пробе адаптер не присылал подтверждений. Нули в строках выше "
              "ничего не говорят о потерях: адаптер просто не отвечает.")
    if st["sender_error"]:
        print(f"<Error> отправка: {st['sender_error']}")
    if st["receiver_error"]:
        print(f"<Error> приём: {st['receiver_error']}")
    if (st["received"] == st["sent"] and st["seq_breaks"] == 0 and st["corrupted"] == 0
            and not st["sender_error"] and not st["receiver_error"]):
        print("OK -- все кадры дошли по порядку, без искажений")
    print()
    print("Сверка по счётчикам:")
    print(f"  записано в COM адаптера (sent):    {st['sent']}")
    print(f"  подтверждено адаптером (z+Z+CR):   {acks}")
    print(f"  принято ПК с платы (received):     {st['received']}")
    print("  на шину (ПК не видит, смотреть в логе платы): строка")
    print("      '[CAN] ch0 RX stats: irq=...' (irq = кадры, пришедшие на FDCAN1)")
    print("  внутри адаптера (ПК не видит, см. строки F выше и лог платы)")
    if send_dt > 0 and st["sent"] / send_dt < 6500:
        print("<Внимание> отправка ниже ~7000 кадров/с: шина 1 Мбит/с не загружена полностью, "
              "тест меряет скорость отправителя, а не предел платы")


def main():
    st = {
        "sent": 0, "received": 0, "corrupted": 0, "seq_breaks": 0, "lost": 0,
        "out_of_order": 0, "bad_format": 0, "other_id": 0,
        "ack_z": 0, "ack_Z": 0, "ack_cr": 0, "ack_bel": 0, "probe_acks_ok": False,
        "next": 0, "send_start": None, "send_end": None, "recv_end": None,
        "sender_error": None, "receiver_error": None,
    }

    sock = plate_open()           # сначала плата встаёт на шину (FDCAN1)
    ser = canable_open()          # потом CANable
    # canable_status(ser, "до теста")
    # st["probe_acks_ok"] = probe_acks(ser)
    time.sleep(1.0)

    sender_done = threading.Event()
    abort = threading.Event()
    t_recv = threading.Thread(target=receiver, args=(sock, st, sender_done, abort))
    t_send = threading.Thread(target=sender, args=(ser, st, sender_done, abort))
    t_recv.start()
    t_send.start()
    t_send.join()
    time.sleep(0.5)               # даём адаптеру дописать последние ответы
    collect_replies(ser, st)
    t_recv.join()

    # Закрываем: сначала CANable, потом плата. Всё уже прочитано, поэтому RST не будет.
    try:
        canable_status(ser, "после теста")
        ser.write(b"C\r")
        time.sleep(0.2)
        ser.close()
    except Exception as e:
        print(f"<Error> закрытие CANable: {e!r}")
    try:
        sock.sendall(b"C\r")
        sock.settimeout(0.5)
        try:
            sock.recv(256)
        except socket.timeout:
            pass
    except OSError as e:
        print(f"<Error> закрытие платы: {e!r}")
    finally:
        sock.close()

    report(st)

if __name__ == "__main__":
    main()
