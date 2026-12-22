"""Тест производительности передачи данных между двумя устройствами NetCAN.

ДОБАВЛЕНО (время, ETA, проценты):
  - В начале каждого теста печатается:
      * реальное время начала (HH:MM:SS);
      * ожидаемое время окончания (расчёт по duration / count);
      * общая длительность теста.
  - В прогрессе (каждые PROGRESS_S секунд) печатается:
      * прошедшее время / общая длительность;
      * процент выполнения;
      * ETA (оставшееся время);
      * текущая скорость (пакет/с);
      * счётчики потерь.

АРХИТЕКТУРА:
  ВСЕ тесты, где есть отправка и приём, работают ПАРАЛЛЕЛЬНО В ДВУХ ПОТОКАХ:
  один поток отправляет, второй одновременно читает. Приём везде читается
  ПОРЦИЯМИ по recv_batch (параметр каждого теста). Это устраняет
  искусственное "залп -> ожидание эха", которое занижало скорость и
  провоцировало переполнение буферов.

  Единый каркас:
    run_parallel(send_fn, recv_fn) -- два потока, ждёт оба, возвращает
      (send_result, recv_result, send_error, recv_error, dt).
    recv_loop(bus, count, timeout, recv_batch, stop_flag) -- читает
      порциями по recv_batch, пока не наберёт count или не истечёт
      timeout, с возможностью остановки извне (stop_flag).

ДИАГНОСТИКА ПОТЕРЬ:
  test_continuous_batches печатает:
    corrupted    -- битые кадры (XOR-проверка не сошлась)
    seq_breaks   -- разрывы последовательности
    lost         -- сколько кадров пропущено (по разрывам seq)
    out_of_order -- кадры, пришедшие не по порядку
    duplicates   -- дубликаты
  Это позволяет отличить потери на ПК (vs_can_lib не успевает) от потерь
  в сети/STM32 (retransmission в Wireshark).

SO_RCVBUF:
  set_so_rcvbuf(bus, bytes) пытается увеличить TCP-буфер приёма, если
  VSCAN даёт доступ к сокету. Если нет -- печатает предупреждение.
"""
import random
import time
import can  # python-can
import vs_can_lib
import threading
import struct
import socket
from contextlib import ExitStack
from types import MappingProxyType
from datetime import datetime, timedelta
from vs_can_lib import VSCAN, VSCAN_SPEED_20K, VSCAN_SPEED_50K, VSCAN_SPEED_100K, VSCAN_SPEED_800K, \
    VSCAN_SPEED_1M, VSCAN_SPEED_125K, VSCAN_SPEED_250K, \
    VSCAN_SPEED_500K, VSCAN_MODE_SELF_RECEPTION

import stat_query

import os
# Включаем поддержку ANSI-цветов в стандартной консоли Windows (если ещё не включено)
if os.name == "nt":
    os.system("")

GREEN = "\033[92m"
RED = "\033[91m"
RESET = "\033[0m"
# ============================================================
#                        НАСТРОЙКИ
# ============================================================
NETCAN_ADDR_1 = "192.168.1.123:2001"
NETCAN_ADDR_2 = "192.168.1.123:2002"
CANABLE_PORT = "COM18"
USB_UART_MODULE_CAN = "COM19"

MSG_DATA_SIZE = 8
TEST_CAN_ID = 0x10203040
MSG_COUNT = 5000

REPEAT_INTERVAL_S = 1.0
PAUSE_S = 1

SO_RCVBUF_BYTES = 16 * 1024 * 1024
RECV_BATCH_SIZE = 200

_speeds = {
    20: VSCAN_SPEED_20K,
    50: VSCAN_SPEED_50K,
    100: VSCAN_SPEED_100K,
    125: VSCAN_SPEED_125K,
    250: VSCAN_SPEED_250K,
    500: VSCAN_SPEED_500K,
    # 800: VSCAN_SPEED_800K,
    1000: VSCAN_SPEED_1M,
}
SPEED_ENUM = MappingProxyType(_speeds)
EMU = 0
random.seed(2026)


# ============================================================
#          ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ДЛЯ ВРЕМЕНИ И ПРОЦЕНТОВ
# ============================================================
def _fmt_duration(sec):
    """Форматирует секунды в HH:MM:SS (или MM:SS, если < 1 часа)."""
    if sec is None or sec < 0:
        return "?:??"
    sec = int(sec)
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _print_test_header(name, est_duration_s):
    """Печатает шапку теста: реальное время начала, ожидаемое окончание,
    длительность. est_duration_s -- оценка длительности в секундах
    (может быть None, если неизвестна)."""
    now = datetime.now()
    print("=" * 70)
    print(f"ТЕСТ: {name}")
    print(f"  Начало:            {now.strftime('%Y-%m-%d %H:%M:%S')}")
    if est_duration_s is not None:
        end = now + timedelta(seconds=est_duration_s)
        print(f"  Ожидаемое окончание: {end.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"  Ожидаемая длительность: {_fmt_duration(est_duration_s)}")
    else:
        print(f"  Ожидаемое окончание: неизвестно (зависит от условий)")
    print("=" * 70)


def _print_progress_line(name, elapsed, total, extra=""):
    """Печатает строку прогресса с процентом и ETA.
    elapsed -- прошло секунд, total -- ожидаемая длительность (или None).
    extra -- дополнительная информация (скорость, потери и т.п.)."""
    if total is not None and total > 0:
        pct = min(100.0, 100.0 * elapsed / total)
        eta = max(0.0, total - elapsed)
        eta_str = _fmt_duration(eta)
        print(f"[{datetime.now().strftime('%H:%M:%S')}] "
              f"{name}: {elapsed:7.1f}/{total:.1f} с "
              f"({pct:5.1f}%), ETA {eta_str} | {extra}")
    else:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] "
              f"{name}: {elapsed:7.1f} с | {extra}")


# ============================================================
#                  ОБЩИЙ КАРКАС ПАРАЛЛЕЛЬНОГО ЗАПУСКА
# ============================================================
def run_parallel(send_fn, recv_fn):
    """Запускает send_fn и recv_fn в двух потоках ОДНОВРЕМЕННО.
    Возвращает (send_result, recv_result, send_error, recv_error, dt)."""
    send_result = [None]
    recv_result = [None]
    send_error = [None]
    recv_error = [None]

    def _send():
        try:
            send_result[0] = send_fn()
        except Exception as e:
            send_error[0] = e

    def _recv():
        try:
            recv_result[0] = recv_fn()
        except Exception as e:
            recv_error[0] = e

    t_send = threading.Thread(target=_send)
    t_recv = threading.Thread(target=_recv)

    t0 = time.perf_counter()
    t_recv.start()
    t_send.start()
    t_recv.join()
    t_send.join()
    t1 = time.perf_counter()

    return send_result[0], recv_result[0], send_error[0], recv_error[0], t1 - t0


def recv_loop(bus, count, timeout, recv_batch, stop_flag=None):
    """Читает из bus порциями по recv_batch, пока не наберёт count кадров
    или не истечёт timeout секунд (или пока stop_flag[0] не станет True)."""
    start_t = time.perf_counter()
    msgs = []
    while len(msgs) < count and (time.perf_counter() - start_t) < timeout:
        if stop_flag is not None and stop_flag[0]:
            break
        need = min(recv_batch, count - len(msgs))
        chunk = bus.read_mes_s(need)
        if chunk:
            msgs.extend(chunk)
    return msgs


# ============================================================
#                  ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================================
def set_so_rcvbuf(bus, bytes_):
    """Пытается увеличить SO_RCVBUF у TCP-сокета внутри VSCAN."""
    if bytes_ <= 0:
        return False
    for attr in ("sock", "socket", "_sock", "_socket"):
        s = getattr(bus, attr, None)
        if s is not None and hasattr(s, "setsockopt"):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, bytes_)
                print(f"  SO_RCVBUF={bytes_} установлен для {bus.port_com}")
                return True
            except Exception as e:
                print(f"  SO_RCVBUF не установлен: {e!r}")
                return False
    print(f"  SO_RCVBUF: доступа к сокету нет")
    return False


def dump_msg(msg, prefix=""):
    if msg is None:
        return f"{prefix}<нет сообщения>"
    msg_id = getattr(msg, "id", None)
    data = getattr(msg, "data", None)
    if msg_id is None or data is None:
        return f"{prefix}{msg!r}"
    data_hex = " ".join(f"{b:02X}" for b in data)
    return f"{prefix}id=0x{msg_id:08X} dlc={len(data)} data=[{data_hex}]"


def reset_channel(addr, speed=1000):
    with VSCAN(addr, emulation=EMU) as bus:
        bus.set_speed(SPEED_ENUM[speed])
        print(f"Канал {bus.port_com} открыт...")
    print(f"Канал {addr} закрыт")


def reset_all_channels(speed=1000):
    reset_channel(NETCAN_ADDR_1, speed)
    reset_channel(NETCAN_ADDR_2, speed)


# ============================================================
#        ОТПРАВКА + ПРИЁМ ПАРАЛЛЕЛЬНО (базовая функция)
# ============================================================
def send_and_check_parallel(bus_send, bus_recv, count=None, timeout=5,
                            verbose=False, recv_batch=None):
    if count is None:
        count = MSG_COUNT
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE

    send_msgs = [VSCAN.form_message(TEST_CAN_ID, random.randbytes(MSG_DATA_SIZE))
                 for _ in range(count)]

    print(f"{bus_send.port_com} -> {bus_recv.port_com}  "
          f"({count} пакет(ов), 2 потока, recv_batch={recv_batch})")

    if verbose:
        for i, msg in enumerate(send_msgs):
            print(dump_msg(msg, prefix=f"  send #{i}: "))

    def _send():
        bus_send.write_mes_s(send_msgs)

    def _recv():
        return recv_loop(bus_recv, count, timeout, recv_batch)

    _, recv_msgs, send_err, recv_err, dt = run_parallel(_send, _recv)

    if send_err is not None:
        print(f"<Error> sender упал: {send_err!r}")
    if recv_err is not None:
        print(f"<Error> receiver упал: {recv_err!r}")
    if recv_msgs is None:
        recv_msgs = []

    if verbose:
        for i, msg in enumerate(recv_msgs):
            print(dump_msg(msg, prefix=f"  recv #{i}: "))

    ok = (send_err is None and recv_err is None
          and len(recv_msgs) == count and recv_msgs == send_msgs)

    if ok:
        print(f"Пакеты успешно переданы: {count} из {count}  ({dt:.3f} с)")
    elif recv_msgs:
        print(f"<Error> Принято {len(recv_msgs)} из {count}  ({dt:.3f} с)")
    else:
        print(f"<Error> Ничего не принято за {timeout} с")
    print()
    return ok


# ============================================================
#                   ТЕСТ С НЕТКАНАМИ (и loopback)
# ============================================================
def test_open_only(speed=1000):
    _print_test_header("test_open_only", est_duration_s=0.5)
    with VSCAN(NETCAN_ADDR_1, emulation=EMU) as bus1, VSCAN(NETCAN_ADDR_2, emulation=EMU) as bus2:
        bus1.set_speed(SPEED_ENUM[speed])
        bus2.set_speed(SPEED_ENUM[speed])
        print(f"Открыты каналы: {bus1.port_com}, {bus2.port_com}  ({speed} Kbit/s)")


def test_open_only_com(speed=1000):
    _print_test_header("test_open_only", est_duration_s=0.5)
    with VSCAN(USB_UART_MODULE_CAN, emulation=EMU) as bus1:
        bus1.set_speed(SPEED_ENUM[speed])
        print(f"Открыты каналы: {bus1.port_com} ({speed} Kbit/s)")


def test_one_direction(speed=1000, reverse=False, loopback=False, count=None,
                       repeat=False, interval_s=None,
                       verbose=False, timeout=1, recv_batch=None,
                       addr1=None, addr2=None):
    if interval_s is None:
        interval_s = REPEAT_INTERVAL_S
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE
    addr1 = addr1 or NETCAN_ADDR_1
    addr2 = addr2 or NETCAN_ADDR_2

    if repeat:
        _print_test_header(f"test_one_direction (repeat, interval={interval_s}s)",
                           est_duration_s=None)
    else:
        _print_test_header("test_one_direction",
                           est_duration_s=timeout)  # оценка: до timeout

    with ExitStack() as stack:
        if loopback:
            bus1 = stack.enter_context(VSCAN(addr1, mode=VSCAN_MODE_SELF_RECEPTION, emulation=EMU))
            bus1.set_speed(SPEED_ENUM[speed])
            bus_send = bus_recv = bus1
        else:
            bus1 = stack.enter_context(VSCAN(addr1, emulation=EMU))
            bus2 = stack.enter_context(VSCAN(addr2, emulation=EMU))
            bus1.set_speed(SPEED_ENUM[speed])
            bus2.set_speed(SPEED_ENUM[speed])
            time.sleep(PAUSE_S)
            if reverse:
                bus_send, bus_recv = bus2, bus1
            else:
                bus_send, bus_recv = bus1, bus2

        if not repeat:
            send_and_check_parallel(bus_send, bus_recv, count, timeout, verbose, recv_batch)
            return

        print(f"Периодическая отправка каждые {interval_s} с (2 потока)")
        try:
            while True:
                print(f"--- {time.strftime('%H:%M:%S')} ---")
                send_and_check_parallel(bus_send, bus_recv, count, timeout, verbose, recv_batch)
                time.sleep(interval_s)
        except KeyboardInterrupt:
            print("\nОстановлено (Ctrl+C)")


# ============================================================
#                   ТЕСТ ВСЕХ СКОРОСТЕЙ
# ============================================================
def test_all_speeds(addr1=None, addr2=None, both_directions=True,
                    count=None, timeout=5, speeds=None, verbose=False,
                    recv_batch=None):
    addr1 = addr1 or NETCAN_ADDR_1
    addr2 = addr2 or NETCAN_ADDR_2
    speeds = speeds or sorted(SPEED_ENUM)
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE

    # Оценка: на каждую скорость -- до 2 направлений по timeout.
    est_per_speed = timeout * (2 if both_directions else 1) + PAUSE_S
    est_total = est_per_speed * len(speeds)
    _print_test_header(f"test_all_speeds (скорости={speeds})",
                       est_duration_s=est_total)

    print(f"Проверяем скорости (Кбит/с): {speeds}")
    results = []
    t_start = time.perf_counter()

    for i, speed in enumerate(speeds):
        elapsed = time.perf_counter() - t_start
        _print_progress_line("test_all_speeds", elapsed, est_total,
                             extra=f"скорость {i + 1}/{len(speeds)}: {speed} Kbit/s")
        print(f"########## {speed} Kbit/s ##########")

        with VSCAN(addr1, emulation=EMU) as bus1, VSCAN(addr2, emulation=EMU) as bus2:
            bus1.set_speed(SPEED_ENUM[speed])
            bus2.set_speed(SPEED_ENUM[speed])
            time.sleep(PAUSE_S)

            directions = [(bus1, bus2, "1 -> 2")]
            if both_directions:
                directions.append((bus2, bus1, "2 -> 1"))

            for bus_send, bus_recv, name in directions:
                ok = send_and_check_parallel(bus_send, bus_recv, count, timeout,
                                             verbose, recv_batch)
                results.append((speed, name, ok))

        time.sleep(PAUSE_S)

    print("=" * 40)
    print("ИТОГ")
    print("=" * 40)
    for speed, name, ok in results:
        print(f"{speed:>5} Kbit/s  {name}:  {'OK' if ok else 'ОШИБКА'}")
    failed = [r for r in results if not r[2]]
    if failed:
        print(f"\nНе прошло: {len(failed)} из {len(results)}")
    else:
        print(f"\nВсе {len(results)} проверок прошли")
    print()


# ============================================================
#                   ТЕСТ С CANABLE
# ============================================================
def test_canable(speed_kbit=1000, reverse=False, count=MSG_COUNT, timeout=5,
                 addr=None, port=None, repeat=False, interval_s=None,
                 recv_batch=None, recv_timeout_canable=0.2):
    if interval_s is None:
        interval_s = REPEAT_INTERVAL_S
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE

    if port is None:
        port = NETCAN_ADDR_1.split(':')[1]
    addr = addr or f"{NETCAN_ADDR_1.split(':')[0]}:{port}"

    if not repeat:
        _print_test_header("test_canable", est_duration_s=timeout)
    else:
        _print_test_header(f"test_canable (repeat, interval={interval_s}s)",
                           est_duration_s=None)

    with VSCAN(addr, emulation=EMU) as board:
        board.set_speed(speed_kbit)
        canable = can.interface.Bus(interface='slcan', channel=CANABLE_PORT,
                                    bitrate=speed_kbit * 1000)

        def one_pass():
            if reverse:
                print(f"=== CANable ({CANABLE_PORT}) -> Плата ({addr}), "
                      f"{speed_kbit} Kbit/s (2 потока, recv_batch={recv_batch}) ===")
                send_msgs = [can.Message(arbitration_id=TEST_CAN_ID,
                                         data=random.randbytes(MSG_DATA_SIZE),
                                         is_extended_id=True) for _ in range(count)]

                def _send():
                    for m in send_msgs:
                        canable.send(m)

                def _recv():
                    return recv_loop(board, count, timeout, recv_batch)

                _, received, send_err, recv_err, dt = run_parallel(_send, _recv)
                if send_err is not None:
                    print(f"<Error> CANable sender: {send_err!r}")
                if recv_err is not None:
                    print(f"<Error> board receiver: {recv_err!r}")
                if received is None:
                    received = []
                print(f"Итог: отправлено {count}, принято {len(received)} за {dt:.3f} с")
                if len(received) == count:
                    print(f"Пакеты успешно переданы: {len(received)} из {count}")
                else:
                    print(f"<Error> Принято {len(received)} из {count}")
                print()
            else:
                print(f"=== Плата ({addr}) -> CANable ({CANABLE_PORT}), "
                      f"{speed_kbit} Kbit/s (2 потока, recv_batch={recv_batch}) ===")
                send_msgs = [VSCAN.form_message(TEST_CAN_ID, random.randbytes(MSG_DATA_SIZE))
                             for _ in range(count)]

                def _send():
                    board.write_mes_s(send_msgs)

                def _recv():
                    received = []
                    t0 = time.perf_counter()
                    while len(received) < count and time.perf_counter() - t0 < timeout:
                        msg = canable.recv(timeout=recv_timeout_canable)
                        if msg is not None:
                            received.append(msg)
                    return received

                _, received, send_err, recv_err, dt = run_parallel(_send, _recv)
                if send_err is not None:
                    print(f"<Error> board sender: {send_err!r}")
                if recv_err is not None:
                    print(f"<Error> canable receiver: {recv_err!r}")
                if received is None:
                    received = []
                print(f"Итог: отправлено {count}, принято {len(received)} за {dt:.3f} с")
                if len(received) == count:
                    print(f"Пакеты успешно переданы: {len(received)} из {count}")
                else:
                    print(f"<Error> Принято {len(received)} из {count}")
                print()

        try:
            if not repeat:
                one_pass()
                return

            print(f"Периодическая отправка каждые {interval_s} с")
            try:
                while True:
                    print(f"--- {time.strftime('%H:%M:%S')} ---")
                    one_pass()
                    time.sleep(interval_s)
            except KeyboardInterrupt:
                print("\nОстановлено (Ctrl+C)")
        finally:
            canable.shutdown()


# ============================================================
#        НАГРУЗОЧНЫЙ ТЕСТ (ПАРАЛЛЕЛЬНО, ЗАЛП И УСТОЙЧИВЫЙ)
# ============================================================
def _load_pass_parallel(bus_send, bus_recv, speed, count, timeout,
                        duration=None, recv_batch=None, test_name="load"):
    """Один прогон нагрузочного теста. Отправка и приём -- ПАРАЛЛЕЛЬНО.
    duration=None -- одна пачка (count), замер до приёма всех.
    duration=<сек> -- гонит пачки duration секунд, прогресс с % и ETA."""
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE

    if duration is None:
        send_msgs = [VSCAN.form_message(TEST_CAN_ID, random.randbytes(MSG_DATA_SIZE))
                     for _ in range(count)]
        print(f"{bus_send.port_com} -> {bus_recv.port_com}  {count} кадров, "
              f"{speed} Kbit/s (2 потока, recv_batch={recv_batch})")

        def _send():
            bus_send.write_mes_s(send_msgs)

        def _recv():
            return recv_loop(bus_recv, count, timeout, recv_batch)

        _, recv_msgs, send_err, recv_err, dt = run_parallel(_send, _recv)
        if recv_msgs is None:
            recv_msgs = []

        received = len(recv_msgs)
        pps = received / dt if dt > 0 else 0.0
        kbps = received * MSG_DATA_SIZE / 1024 / dt if dt > 0 else 0.0
        ok = (send_err is None and recv_err is None
              and received == count and recv_msgs == send_msgs)
    else:
        print(f"{bus_send.port_com} -> {bus_recv.port_com}  устойчивая нагрузка "
              f"{duration:.1f} с, пачками по {count} кадров, "
              f"{speed} Kbit/s (2 потока, recv_batch={recv_batch})")

        total_received = [0]
        ok_flag = [True]
        stop_flag = [False]
        t_start = time.perf_counter()
        last_progress = [t_start]

        def _send():
            t0 = time.perf_counter()
            while (time.perf_counter() - t0) < duration and not stop_flag[0]:
                send_msgs = [VSCAN.form_message(TEST_CAN_ID, random.randbytes(MSG_DATA_SIZE))
                             for _ in range(count)]
                bus_send.write_mes_s(send_msgs)

        def _recv():
            t0 = time.perf_counter()
            while (time.perf_counter() - t0) < duration and not stop_flag[0]:
                chunk = recv_loop(bus_recv, count, timeout, recv_batch, stop_flag)
                total_received[0] += len(chunk)
                if len(chunk) != count:
                    ok_flag[0] = False
                    stop_flag[0] = True
                    print(f"<Error> Пачка потеряна (принято {len(chunk)} из {count}) "
                          f"-- прерываю устойчивый прогон")
                    break

        _, _, send_err, recv_err, dt = run_parallel(_send, _recv)

        received = total_received[0]
        pps = received / dt if dt > 0 else 0.0
        kbps = received * MSG_DATA_SIZE / 1024 / dt if dt > 0 else 0.0
        ok = (send_err is None and recv_err is None and ok_flag[0])

    print(f"Время: {dt:.4f} с")
    print(f"Скорость: {pps:.1f} пакет/с, {kbps:.2f} КБ/с")
    print(f"Доставлено: {received}" + (f" из {count}" if duration is None else " (суммарно)"))
    if ok:
        print("Все кадры дошли и совпадают побайтово -- OK")
    elif received:
        print("<Error> Часть кадров потеряна или данные не совпадают")
    else:
        print("<Error> Ничего не принято")
    print()

    return pps, kbps, received, ok


def test_load(addr1=None, addr2=None, speeds=None, reverse=False, count=100,
              timeout=30, recv_batch=None):
    addr1 = addr1 or NETCAN_ADDR_1
    addr2 = addr2 or NETCAN_ADDR_2
    speeds = speeds or sorted(SPEED_ENUM)
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE

    est_total = (timeout + PAUSE_S) * len(speeds)
    _print_test_header(f"test_load (скорости={speeds})",
                       est_duration_s=est_total)

    print(f"Нагрузочный тест (2 потока), скорости (Кбит/с): {speeds}")
    results = []
    t_start = time.perf_counter()

    for i, speed in enumerate(speeds):
        elapsed = time.perf_counter() - t_start
        _print_progress_line("test_load", elapsed, est_total,
                             extra=f"скорость {i + 1}/{len(speeds)}: {speed} Kbit/s")
        print(f"########## {speed} Kbit/s ##########")
        try:
            with VSCAN(addr1, emulation=EMU) as bus1, VSCAN(addr2, emulation=EMU) as bus2:
                bus1.set_speed(SPEED_ENUM[speed])
                bus2.set_speed(SPEED_ENUM[speed])
                bus_send, bus_recv = (bus2, bus1) if reverse else (bus1, bus2)
                set_so_rcvbuf(bus_recv, SO_RCVBUF_BYTES)
                time.sleep(PAUSE_S)

                pps, kbps, received, ok = _load_pass_parallel(
                    bus_send, bus_recv, speed, count, timeout,
                    duration=None, recv_batch=recv_batch, test_name="test_load")
                results.append((speed, pps, kbps, received, count, ok))

            time.sleep(PAUSE_S)
        except Exception as e:
            print(f"Have Exception {e}")

    print("=" * 60)
    print("ИТОГ (нагрузочный тест, 2 потока)")
    print("=" * 60)
    for speed, pps, kbps, received, count, ok in results:
        status = "OK" if ok else "ОШИБКА"
        print(f"{speed:>5} Kbit/s   {pps:>8.1f} пакет/с   {kbps:>8.2f} КБ/с   "
              f"{received}/{count}   {status}")
    failed = [r for r in results if not r[5]]
    if failed:
        print(f"\nНе прошло: {len(failed)} из {len(results)}")
    else:
        print(f"\nВсе {len(results)} проверок прошли")
    print()


# ============================================================
#          ПОИСК МАКСИМАЛЬНОЙ ПРОПУСКНОЙ СПОСОБНОСТИ
# ============================================================
def test_find_max_throughput(addr1=None, addr2=None, speed=1000, reverse=False,
                             loopback=False, counts=None, timeout=10,
                             sustain_s=None, recv_batch=None):
    addr1 = addr1 or NETCAN_ADDR_1
    addr2 = addr2 or NETCAN_ADDR_2
    counts = counts or [10, 50, 100, 250, 500, 1000, 2000, 5000,
                        10000, 50000, 100000, 500000, 1000000]
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE

    # Оценка: каждый count до timeout, пока не упрёмся в потери.
    # Худший случай -- все counts проходят.
    est_search = sum(min(timeout, max(1.0, c / 3000.0)) for c in counts)
    est_total = est_search + (sustain_s if sustain_s else 0)
    _print_test_header(f"test_find_max_throughput (speed={speed})",
                       est_duration_s=est_total)

    print(f"Поиск максимальной пропускной способности на {speed} Kbit/s"
          + (" (loopback)" if loopback else ""))
    print(f"Пробуем размеры пачки: {counts}")
    results = []
    last_good = None
    t_start = time.perf_counter()

    with ExitStack() as stack:
        if loopback:
            bus1 = stack.enter_context(VSCAN(addr1, mode=VSCAN_MODE_SELF_RECEPTION, emulation=EMU))
            bus1.set_speed(SPEED_ENUM[speed])
            bus_send = bus_recv = bus1
        else:
            bus1 = stack.enter_context(VSCAN(addr1, emulation=EMU))
            bus2 = stack.enter_context(VSCAN(addr2, emulation=EMU))
            bus1.set_speed(SPEED_ENUM[speed])
            bus2.set_speed(SPEED_ENUM[speed])
            bus_send, bus_recv = (bus2, bus1) if reverse else (bus1, bus2)
        time.sleep(PAUSE_S)
        set_so_rcvbuf(bus_recv, SO_RCVBUF_BYTES)

        for i, count in enumerate(counts):
            elapsed = time.perf_counter() - t_start
            _print_progress_line("test_find_max_throughput", elapsed, est_total,
                                 extra=f"count {i + 1}/{len(counts)}: {count}")
            print(f"########## count = {count} ##########")
            pps, kbps, received, ok = _load_pass_parallel(
                bus_send, bus_recv, speed, count, timeout,
                duration=None, recv_batch=recv_batch,
                test_name="test_find_max_throughput")
            results.append((count, pps, kbps, received, ok))

            if ok:
                last_good = count
            else:
                print(f"<Стоп> Потери начались на count={count}, дальше не идём")
                break

            time.sleep(PAUSE_S)

    print("=" * 60)
    print(f"ИТОГ (поиск максимума, {speed} Kbit/s)")
    print("=" * 60)
    for count, pps, kbps, received, ok in results:
        status = "OK" if ok else "ОШИБКА"
        print(f"count={count:>8}   {pps:>8.1f} пакет/с   {kbps:>8.2f} КБ/с   "
              f"{received}/{count}   {status}")

    if last_good is None:
        print("\nДаже наименьшая пачка не прошла без потерь -- проблема раньше, чем в объёме")
    elif last_good == counts[-1]:
        print(f"\nВсе пачки до count={last_good} прошли без потерь -- "
              f"предел ещё не найден, попробуйте увеличить counts")
    else:
        best_pps = next(pps for c, pps, kbps, received, ok in results if c == last_good)
        print(f"\nПрактический максимум без потерь: count={last_good} "
              f"(~{best_pps:.0f} пакет/с на {speed} Kbit/s)")
    print()

    if sustain_s is not None and last_good is not None:
        _print_test_header(f"Устойчивая нагрузка (count={last_good}, {sustain_s} с)",
                           est_duration_s=sustain_s)

        with ExitStack() as stack:
            if loopback:
                bus1 = stack.enter_context(VSCAN(addr1, mode=VSCAN_MODE_SELF_RECEPTION, emulation=EMU))
                bus1.set_speed(SPEED_ENUM[speed])
                bus_send = bus_recv = bus1
            else:
                bus1 = stack.enter_context(VSCAN(addr1, emulation=EMU))
                bus2 = stack.enter_context(VSCAN(addr2, emulation=EMU))
                bus1.set_speed(SPEED_ENUM[speed])
                bus2.set_speed(SPEED_ENUM[speed])
                bus_send, bus_recv = (bus2, bus1) if reverse else (bus1, bus2)
            time.sleep(PAUSE_S)
            set_so_rcvbuf(bus_recv, SO_RCVBUF_BYTES)

            sus_pps, sus_kbps, sus_received, sus_ok = _load_pass_parallel(
                bus_send, bus_recv, speed, last_good, timeout,
                duration=sustain_s, recv_batch=recv_batch,
                test_name="sustained")

        if sus_ok:
            print(f"\nУстойчивая скорость подтверждена: ~{sus_pps:.0f} пакет/с "
                  f"({sus_kbps:.2f} КБ/с) непрерывно в течение {sustain_s:.0f} с "
                  f"на count={last_good}, на {speed} Kbit/s")
        else:
            print(f"\n<Внимание> На устойчивой нагрузке (count={last_good}) потери "
                  f"всё же появились -- практический устойчивый максимум ниже, чем "
                  f"{last_good}. Полученная за это время скорость: "
                  f"~{sus_pps:.0f} пакет/с ({sus_kbps:.2f} КБ/с)")
        print()


# ============================================================
#                 ТЕСТ НЕПРЕРЫВНЫЙ ПОТОК ДАННЫХ (с диагностикой)
# ============================================================
def test_continuous_batches(addr1=None, addr2=None, speed=1000, reverse=False,
                            duration=60, batch_size=300, gap_warn_ms=5.0,
                            drain_idle_s=2.0, recv_batch=None):
    addr1 = addr1 or NETCAN_ADDR_1
    addr2 = addr2 or NETCAN_ADDR_2
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE
    check_xor = 0xA5A5A5A5

    # Общая длительность: duration + drain_idle_s (хвост) + запас на RST.
    est_total = duration + drain_idle_s + 5.0
    _print_test_header(f"test_continuous_batches (speed={speed}, "
                       f"batch={batch_size}, recv_batch={recv_batch})",
                       est_duration_s=est_total)

    def make_data(seq):
        return struct.pack(">II", seq & 0xFFFFFFFF, (seq ^ check_xor) & 0xFFFFFFFF)

    with VSCAN(addr1, emulation=EMU) as bus1, VSCAN(addr2, emulation=EMU) as bus2:
        bus1.set_speed(SPEED_ENUM[speed])
        bus2.set_speed(SPEED_ENUM[speed])
        bus_send, bus_recv = (bus2, bus1) if reverse else (bus1, bus2)

        set_so_rcvbuf(bus_recv, SO_RCVBUF_BYTES)

        print(f"{bus_send.port_com} -> {bus_recv.port_com}  непрерывный поток "
              f"{duration} с, пачками по {batch_size}, {speed} Kbit/s")
        print(f"  recv_batch={recv_batch}, SO_RCVBUF={SO_RCVBUF_BYTES}")
        time.sleep(PAUSE_S)

        st = {
            "sent": 0, "received": 0, "corrupted": 0,
            "seq_breaks": 0, "lost": 0, "out_of_order": 0, "duplicates": 0,
            "next_expected": 0, "gaps_detected": 0, "max_gap_ms": 0.0,
            "t_send_start": None, "t_send_end": None,
            "t_first_rx": None, "t_last_rx": None,
            "sender_error": None, "receiver_error": None,
        }
        sender_done = threading.Event()
        abort = threading.Event()

        def sender():
            seq = 0
            prev_end = None
            st["t_send_start"] = time.perf_counter()
            try:
                while not abort.is_set() and (time.perf_counter() - st["t_send_start"]) < duration:
                    batch = [VSCAN.form_message(TEST_CAN_ID, make_data(seq + i))
                             for i in range(batch_size)]

                    t_before = time.perf_counter()
                    if prev_end is not None:
                        gap_ms = (t_before - prev_end) * 1000.0
                        st["max_gap_ms"] = max(st["max_gap_ms"], gap_ms)
                        if gap_ms > gap_warn_ms:
                            st["gaps_detected"] += 1

                    bus_send.write_mes_s(batch)
                    prev_end = time.perf_counter()
                    seq += batch_size
                    st["sent"] = seq
            except Exception as e:
                st["sender_error"] = e
                print(f"<Error> sender упал: {e!r} (успешно отправлено: {st['sent']})")
            finally:
                st["t_send_end"] = time.perf_counter()
                sender_done.set()

        def receiver():
            last_rx = time.perf_counter()
            try:
                while not abort.is_set():
                    chunk = bus_recv.read_mes_s(recv_batch)
                    now = time.perf_counter()
                    if chunk:
                        last_rx = now
                        if st["t_first_rx"] is None:
                            st["t_first_rx"] = now
                        st["t_last_rx"] = now
                        for msg in chunk:
                            seq, check = struct.unpack(">II", bytes(msg.Data))
                            if (msg.Id != TEST_CAN_ID or msg.Size != MSG_DATA_SIZE
                                    or check != (seq ^ check_xor) & 0xFFFFFFFF):
                                st["corrupted"] += 1
                                if st["corrupted"] <= 10:
                                    print(f"<Error> битый кадр: {msg!r}")
                                continue
                            if seq != st["next_expected"]:
                                st["seq_breaks"] += 1
                                if seq > st["next_expected"]:
                                    st["lost"] += seq - st["next_expected"]
                                    if st["seq_breaks"] <= 10:
                                        print(f"<Error> разрыв: ожидали {st['next_expected']}, пришло {seq}")
                                else:
                                    st["out_of_order"] += 1
                                    st["duplicates"] += 1
                            st["next_expected"] = seq + 1
                            st["received"] += 1
                    else:
                        if sender_done.is_set() and (st["received"] >= st["sent"]
                                                     or now - last_rx > drain_idle_s):
                            break
                        time.sleep(0)
            except Exception as e:
                st["receiver_error"] = e
                print(f"<Error> receiver упал: {e!r} (принято: {st['received']})")
                abort.set()

        t_recv = threading.Thread(target=receiver)
        t_send = threading.Thread(target=sender)
        t_recv.start()
        t_send.start()

        # Прогресс с % и ETA -- пока sender жив.
        t_start = time.perf_counter()
        last_progress = t_start
        try:
            while t_send.is_alive() and not abort.is_set():
                now = time.perf_counter()
                if (now - last_progress) >= 5.0:
                    elapsed = now - t_start
                    _print_progress_line("test_continuous_batches", elapsed, est_total,
                                         extra=f"отправлено {st['sent']}, "
                                               f"принято {st['received']}, "
                                               f"потеряно {st['lost']}, "
                                               f"битых {st['corrupted']}")
                    last_progress = now
                time.sleep(0.5)
        except KeyboardInterrupt:
            print("\nОстановлено (Ctrl+C)")
            abort.set()

        t_send.join()
        t_recv.join()

    send_dt = st["t_send_end"] - st["t_send_start"]
    rx_dt = (st["t_last_rx"] - st["t_first_rx"]) if st["t_first_rx"] is not None else 0.0
    send_pps = st["sent"] / send_dt if send_dt > 0 else 0.0
    rx_pps = st["received"] / rx_dt if rx_dt > 0 else 0.0
    failed = st["sender_error"] is not None or st["receiver_error"] is not None

    print()
    print(f"Отправлено: {st['sent']} за {send_dt:.2f} с  ({send_pps:.1f} пакет/с)")
    print(f"Принято:    {st['received']} за {rx_dt:.2f} с  ({rx_pps:.1f} пакет/с)")
    print(f"Битых кадров: {st['corrupted']}")
    print(f"Разрывов последовательности: {st['seq_breaks']} (пропущено кадров: {st['lost']})")
    print(f"Не по порядку: {st['out_of_order']} (дубликатов: {st['duplicates']})")
    print(f"Простой Python между пачками: макс. {st['max_gap_ms']:.2f} мс, "
          f"превышений порога {gap_warn_ms:.1f} мс: {st['gaps_detected']}")

    if failed:
        print("<Error> тест завершился аварийно")
        return

    if st["received"] == st["sent"] and st["seq_breaks"] == 0 and st["corrupted"] == 0:
        print("OK -- все кадры дошли, по порядку, без искажений")
    else:
        print(f"<Error> недостача {st['sent'] - st['received']} кадров")
        if st["lost"] > 0:
            print(f"  -> {st['lost']} кадров потеряно в сети/STM32 (разрывы seq)")
        if st["corrupted"] > 0:
            print(f"  -> {st['corrupted']} кадров искажено (битые данные)")
        if st["out_of_order"] > 0:
            print(f"  -> {st['out_of_order']} кадров пришло не по порядку")
        if st["lost"] == 0 and st["corrupted"] == 0 and st["received"] < st["sent"]:
            print(f"  -> {st['sent'] - st['received']} кадров не дошли ДО приёмника "
                  f"(vs_can_lib/ПК не успевает разбирать, потеря на ПК)")

    if st["gaps_detected"] == 0:
        print("Python-сторона: простоев выше порога нет")
    else:
        print("Python-сторона: были простои выше порога")


# ============================================================
#      ТЕСТ: ПРИ КАКОМ РАЗМЕРЕ ПАЧКИ ПЛАТА ЗАКРЫВАЕТ ОКНО
# ============================================================
def test_zero_window_series(addr1=None, addr2=None, speed=1000,
                            counts=None, repeats=3, pause_s=2.0, timeout=5,
                            recv_batch=None):
    addr1 = addr1 or NETCAN_ADDR_1
    addr2 = addr2 or NETCAN_ADDR_2
    counts = counts or [50, 100, 150, 200, 210, 220, 250, 300, 500, 1000]
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE

    # Оценка: каждый count повторяется repeats раз, каждый -- до timeout + pause_s.
    est_total = len(counts) * repeats * (timeout + pause_s)
    _print_test_header(f"test_zero_window_series (counts={counts})",
                       est_duration_s=est_total)

    with VSCAN(addr1, emulation=EMU) as bus1, VSCAN(addr2, emulation=EMU) as bus2:
        bus1.set_speed(SPEED_ENUM[speed])
        bus2.set_speed(SPEED_ENUM[speed])
        time.sleep(PAUSE_S)

        t0 = time.perf_counter()
        total_steps = len(counts) * repeats
        step = 0
        print(f"Серия пачек с паузой {pause_s} с, каждый размер x{repeats} "
              f"(2 потока, recv_batch={recv_batch})")
        for count in counts:
            for r in range(repeats):
                elapsed = time.perf_counter() - t0
                step += 1
                _print_progress_line("test_zero_window_series", elapsed, est_total,
                                     extra=f"шаг {step}/{total_steps}, "
                                           f"count={count}, повтор {r + 1}/{repeats}")
                print(f"--- t={elapsed:8.3f} с  count={count:5d} ({count * 27} байт)  "
                      f"повтор {r + 1}/{repeats}")
                send_and_check_parallel(bus1, bus2, count=count, timeout=timeout,
                                        recv_batch=recv_batch)
                time.sleep(pause_s)


# ============================================================
#      ТЕСТ: РОВНЫЙ ПОТОК 100 КАДРОВ/С (по мотивам
#            test_continuous_batches)
# ============================================================
def test_steady_100fps(addr1=None, addr2=None, speed=1000, reverse=False,
                       duration=60, target_fps=100,
                       gap_warn_ms=5.0, drain_idle_s=2.0,
                       recv_batch=None):
    """Создаёт РОВНЫЙ поток target_fps кадров/с (по умолчанию 100).

    Отличие от test_continuous_batches:
      - sender не гонит пачки «как можно быстрее», а выдаёт ОДИН кадр
        каждые 1/target_fps секунд (100 fps -> каждые 10 мс);
      - расписание компенсирует дрейф: следующий дедлайн считается от
        t_start, а не от «сейчас + период», поэтому суммарная частота
        не уплывает из-за планировщика/GC/сетевых задержек;
      - если Python проснулся позже дедлайна на несколько периодов,
        пропущенные слоты НЕ досылаются залпом (это исказило бы поток),
        а фиксируются в st['skipped_slots'] -- честная диагностика;
      - seq при этом сквозной: разрывы seq будут означать пропущенные
        слоты или потери в сети, что видно в отчёте.

    Полезно для проверки:
      - стабильности доставки при низкой/средней нагрузке;
      - отсутствия "залипаний" и пачек в сети;
      - джиттера задержки на стороне получателя;
      - реакции STM32/lwIP на медленный, но непрерывный поток
        (противоположность залповому test_load).
    """
    addr1 = addr1 or NETCAN_ADDR_1
    addr2 = addr2 or NETCAN_ADDR_2
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE

    period = 1.0 / float(target_fps)  # 10 мс для 100 fps
    expected_total = int(round(duration * target_fps))
    est_total = duration + drain_idle_s + 5.0
    check_xor = 0xA5A5A5A5

    _print_test_header(
        f"test_steady_100fps (speed={speed}, fps={target_fps}, "
        f"duration={duration}s, recv_batch={recv_batch})",
        est_duration_s=est_total)

    def make_data(seq):
        return struct.pack(">II",
                           seq & 0xFFFFFFFF,
                           (seq ^ check_xor) & 0xFFFFFFFF)

    with VSCAN(addr1, emulation=EMU) as bus1, \
            VSCAN(addr2, emulation=EMU) as bus2:
        bus1.set_speed(SPEED_ENUM[speed])
        bus2.set_speed(SPEED_ENUM[speed])
        bus_send, bus_recv = (bus2, bus1) if reverse else (bus1, bus2)

        set_so_rcvbuf(bus_recv, SO_RCVBUF_BYTES)

        print(f"{bus_send.port_com} -> {bus_recv.port_com}  ровный поток "
              f"{target_fps} кадр/с, {duration} с, {speed} Kbit/s")
        print(f"  период={period * 1000:.3f} мс, ожидается {expected_total} кадров, "
              f"recv_batch={recv_batch}, SO_RCVBUF={SO_RCVBUF_BYTES}")
        time.sleep(PAUSE_S)

        st = {
            "sent": 0, "received": 0, "corrupted": 0,
            "seq_breaks": 0, "lost": 0, "out_of_order": 0, "duplicates": 0,
            "next_expected": 0,
            "late_slots": 0,  # дедлайн пропущен на >1 периода
            "skipped_slots": 0,  # сколько слотов пропущено
            "max_late_ms": 0.0,  # максимальное опоздание отправки
            "t_send_start": None, "t_send_end": None,
            "t_first_rx": None, "t_last_rx": None,
            "sender_error": None, "receiver_error": None,
        }
        sender_done = threading.Event()
        abort = threading.Event()

        def sender():
            st["t_send_start"] = time.perf_counter()
            t0 = st["t_send_start"]
            seq = 0
            slot = 0
            try:
                # Сколько слотов должно быть отправлено за duration
                while not abort.is_set():
                    # Абсолютный дедлайн слота -- компенсация дрейфа
                    deadline = t0 + slot * period
                    if (deadline - t0) >= duration:
                        break

                    now = time.perf_counter()
                    if now < deadline:
                        # Спим до дедлайна
                        time.sleep(deadline - now)
                        now = time.perf_counter()

                    late_s = now - deadline
                    late_ms = late_s * 1000.0
                    if late_ms > st["max_late_ms"]:
                        st["max_late_ms"] = late_ms

                    # Если опоздали больше чем на период -- пропускаем
                    # слоты, чтобы не выстреливать залпом
                    if late_s > period:
                        skip = int(late_s / period)
                        # оставляем текущий слот, пропускаем skip штук
                        st["late_slots"] += 1
                        st["skipped_slots"] += skip
                        slot += skip
                        # пересчитать дедлайн (без отправки)
                        continue

                    try:
                        msg = VSCAN.form_message(
                            TEST_CAN_ID, make_data(seq))
                        bus_send.write_mes_s([msg])
                    except Exception as e:
                        st["sender_error"] = e
                        print(f"<Error> sender: {e!r} "
                              f"(отправлено: {st['sent']})")
                        break

                    seq += 1
                    slot += 1
                    st["sent"] = seq
            finally:
                st["t_send_end"] = time.perf_counter()
                sender_done.set()

        def receiver():
            last_rx = time.perf_counter()
            try:
                while not abort.is_set():
                    chunk = bus_recv.read_mes_s(recv_batch)
                    now = time.perf_counter()
                    if chunk:
                        last_rx = now
                        if st["t_first_rx"] is None:
                            st["t_first_rx"] = now
                        st["t_last_rx"] = now
                        for msg in chunk:
                            seq, check = struct.unpack(">II",
                                                       bytes(msg.Data))
                            if (msg.Id != TEST_CAN_ID
                                    or msg.Size != MSG_DATA_SIZE
                                    or check != (seq ^ check_xor) & 0xFFFFFFFF):
                                st["corrupted"] += 1
                                if st["corrupted"] <= 10:
                                    print(f"<Error> битый кадр: {msg!r}")
                                continue
                            if seq != st["next_expected"]:
                                st["seq_breaks"] += 1
                                if seq > st["next_expected"]:
                                    st["lost"] += seq - st["next_expected"]
                                    if st["seq_breaks"] <= 10:
                                        print(f"<Error> разрыв: ожидали "
                                              f"{st['next_expected']}, "
                                              f"пришло {seq}")
                                else:
                                    st["out_of_order"] += 1
                                    st["duplicates"] += 1
                            st["next_expected"] = seq + 1
                            st["received"] += 1
                    else:
                        # Условие выхода: sender закончил, и либо всё
                        # принято, либо тишина дольше drain_idle_s
                        if sender_done.is_set() and (
                                st["received"] >= st["sent"]
                                or now - last_rx > drain_idle_s):
                            break
                        time.sleep(0)
            except Exception as e:
                st["receiver_error"] = e
                print(f"<Error> receiver: {e!r} "
                      f"(принято: {st['received']})")
                abort.set()

        t_recv = threading.Thread(target=receiver)
        t_send = threading.Thread(target=sender)
        t_recv.start()
        t_send.start()

        # Прогресс с % и ETA
        t_start = time.perf_counter()
        last_progress = t_start
        try:
            while t_send.is_alive() and not abort.is_set():
                now = time.perf_counter()
                if (now - last_progress) >= 5.0:
                    elapsed = now - t_start
                    _print_progress_line(
                        "test_steady_100fps", elapsed, est_total,
                        extra=f"отправлено {st['sent']} "
                              f"(пропущено слотов {st['skipped_slots']}), "
                              f"принято {st['received']}, "
                              f"потеряно {st['lost']}")
                    last_progress = now
                time.sleep(0.2)
        except KeyboardInterrupt:
            print("\nОстановлено (Ctrl+C)")
            abort.set()

        t_send.join()
        t_recv.join()

    # ============================================================
    #                       ОТЧЁТ
    # ============================================================
    send_dt = st["t_send_end"] - st["t_send_start"]
    rx_dt = (st["t_last_rx"] - st["t_first_rx"]) \
        if st["t_first_rx"] is not None else 0.0
    send_pps = st["sent"] / send_dt if send_dt > 0 else 0.0
    rx_pps = st["received"] / rx_dt if rx_dt > 0 else 0.0
    failed = (st["sender_error"] is not None
              or st["receiver_error"] is not None)

    print()
    print(f"Отправлено: {st['sent']} за {send_dt:.2f} с "
          f"({send_pps:.2f} кадр/с)")
    print(f"Принято:    {st['received']} за {rx_dt:.2f} с "
          f"({rx_pps:.2f} кадр/с)")
    print(f"Битых кадров: {st['corrupted']}")
    print(f"Разрывов последовательности: {st['seq_breaks']} "
          f"(пропущено кадров: {st['lost']})")
    print(f"Не по порядку: {st['out_of_order']} "
          f"(дубликатов: {st['duplicates']})")
    print(f"Опозданий слота (>1 периода): {st['late_slots']} "
          f"(всего пропущено слотов: {st['skipped_slots']}, "
          f"макс. опоздание: {st['max_late_ms']:.2f} мс)")

    if failed:
        print("<Error> тест завершился аварийно")
        return

    # Проверки
    stream_ok = (st["late_slots"] == 0)
    delivery_ok = (st["received"] == st["sent"]
                   and st["seq_breaks"] == 0
                   and st["corrupted"] == 0)
    if stream_ok and delivery_ok:
        print("OK -- поток ровный, все кадры дошли по порядку и без искажений")
    else:
        if not stream_ok:
            print(f"<Внимание> Python-планировщик опоздал на "
                  f"{st['skipped_slots']} слотов -- поток был не идеально ровным")
        if st["lost"] > 0:
            print(f"  -> {st['lost']} кадров потеряно в сети/STM32 "
                  f"(разрывы seq)")
        if st["corrupted"] > 0:
            print(f"  -> {st['corrupted']} кадров искажено")
        if st["out_of_order"] > 0:
            print(f"  -> {st['out_of_order']} кадров пришло не по порядку")
        if st["lost"] == 0 and st["corrupted"] == 0 \
                and st["received"] < st["sent"]:
            print(f"  -> {st['sent'] - st['received']} кадров не дошли "
                  f"ДО приёмника (vs_can_lib/ПК не успевает)")


def test_send_one(addr=NETCAN_ADDR_1, speed=1000, can_id=TEST_CAN_ID,
                  data=None, extended=True, pause_after=0.5):
    """Посылает РОВНО ОДИН кадр из addr в CAN-шину.

    addr       -- адрес устройства (по умолчанию NETCAN_ADDR_1)
    speed      -- кбит/с (1000, 500, 250, 125)
    can_id     -- идентификатор кадра (по умолчанию TEST_CAN_ID = 0x10203040)
    data       -- bytes (по умолчанию random 8 байт)
    extended   -- True: 29-бит ID; False: 11-бит ID
    pause_after -- пауза после отправки, чтобы кадр успел уйти в шину
    """
    _print_test_header(f"test_send_one ({addr}, id=0x{can_id:08X})",
                       est_duration_s=pause_after + 0.5)

    if data is None:
        data = random.randbytes(MSG_DATA_SIZE)
    if len(data) > 8:
        raise ValueError("CAN-кадр не может быть длиннее 8 байт")

    # Проверка длины ID
    if extended and can_id > 0x1FFFFFFF:
        raise ValueError(f"ID 0x{can_id:X} не влезает в 29 бит")
    if not extended and can_id > 0x7FF:
        raise ValueError(f"ID 0x{can_id:X} не влезает в 11 бит "
                         f"(нужен extended=True)")

    # Формируем кадр. VSCAN.form_message принимает (id, data) -- как в
    # test_continuous_batches. extended-флаг VSCAN определяет по величине ID:
    # если ID > 0x7FF -- шлёт как extended. Если хочется принудительно --
    # смотрите API vs_can_lib (может быть form_message_ext / form_message_std).
    msg = VSCAN.form_message(can_id, data)

    print(f"Открываю {addr}...")
    with VSCAN(addr, emulation=EMU) as bus:
        bus.set_speed(SPEED_ENUM[speed])
        print(f"  канал {bus.port_com}, скорость {speed} кбит/с")

        data_hex = " ".join(f"{b:02X}" for b in data)
        print(f"Отправляю: id=0x{can_id:08X} dlc={len(data)} data=[{data_hex}]")

        t0 = time.perf_counter()
        bus.write_mes_s([msg])
        dt = time.perf_counter() - t0

        print(f"  write_mes_s вернул за {dt * 1000:.2f} мс")

        # Пауза, чтобы кадр физически ушёл в шину до закрытия сокета
        time.sleep(pause_after)
        print(f"  пауза {pause_after} с -- кадр должен уйти в шину")

    print("Канал закрыт.")
    print("OK -- кадр отправлен.")
    print()


# ============================================================
#                   ТЕСТ С CANABLE
# ============================================================
def test_canable_python_can(speed_kbit=1000, sender_ch="socket://" + NETCAN_ADDR_1, reciever_ch=CANABLE_PORT,
                            count=MSG_COUNT, timeout=5,
                            addr=None, port=None, repeat=False, interval_s=None,
                            recv_batch=None, recv_timeout_canable=0.2):
    if interval_s is None:
        interval_s = REPEAT_INTERVAL_S
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE

    if not repeat:
        _print_test_header("test_canable_python_can", est_duration_s=timeout)
    else:
        _print_test_header(f"test_canable_python_can (repeat, interval={interval_s}s)",
                           est_duration_s=None)

    sender = can.interface.Bus(interface='slcan', channel=sender_ch,
                               bitrate=speed_kbit * 1000)
    reciever = can.interface.Bus(interface='slcan', channel=reciever_ch,
                                 bitrate=speed_kbit * 1000)

    sender.LINE_TERMINATOR = b'\r'
    reciever.LINE_TERMINATOR = b'\r'

    need_sleep = False
    sleep_send_time = 0
    # Если отправитель Canable нужны паузы в отправке, иначе буфер его захлебнется
    # и по факту в шину кадры не уйдут... STM же сам чутка притормаживает клиентские запросы,
    # ему задержки не нужны
    # Вот штука для расчета задержки исходя из битрейта
    if sender_ch == CANABLE_PORT:   # TODO придумать что-то изящнее
        need_sleep = True
        sleep_send_time = max(0.002, 130.0 / (speed_kbit * 1000 * 0.8))

    def one_pass(sender, reciever):
        def _send():
            for m in send_msgs:
                sender.send(m)
                if need_sleep:
                    time.sleep(sleep_send_time)

        def _recv():
            received = []
            t0 = time.perf_counter()
            while len(received) < count and time.perf_counter() - t0 < timeout:
                msg = reciever.recv(timeout=recv_timeout_canable)
                if msg is not None:
                    received.append(msg)
            return received

        data = b'\x01\x02\x03\x04\x05\x06\x07\x08'
        send_msgs = [can.Message(arbitration_id=TEST_CAN_ID,
                                 # data=random.randbytes(MSG_DATA_SIZE),
                                 data=data,
                                 is_extended_id=True) for _ in range(count)]

        _, received, send_err, recv_err, dt = run_parallel(_send, _recv)
        if send_err is not None:
            print(f"<Error> sender: {send_err!r}")
        if recv_err is not None:
            print(f"<Error> receiver: {recv_err!r}")
        if received is None:
            received = []
        print(f"Итог: отправлено {count}, принято {len(received)} за {dt:.3f} с")


        if len(received) == count:
            print(f"{GREEN}Пакеты успешно переданы: {len(received)} из {count}{RESET}")
        else:
            print(f"{RED}<Error> Принято {len(received)} из {count}{RESET}")
        # if len(received) == count:
        #     print(f"Пакеты успешно переданы: {len(received)} из {count}")
        # else:
        #     print(f"<Error> Принято {len(received)} из {count}")
        print()

    try:
        print(f"=== ({sender_ch}) -> ({reciever_ch}), "
              f"{speed_kbit} Kbit/s (2 потока, recv_batch={recv_batch}) ===")
        if not repeat:
            one_pass(sender=sender, reciever=reciever)
            return

        print(f"Периодическая отправка каждые {interval_s} с")
        try:
            while True:
                print(f"--- {time.strftime('%H:%M:%S')} ---")
                one_pass(sender=sender, reciever=reciever)
                time.sleep(interval_s)
        except KeyboardInterrupt:
            print("\nОстановлено (Ctrl+C)")
    finally:
        sender.shutdown()
        reciever.shutdown()
        stat_query.get_errors(1)


# ============================================================
#                           MAIN
# ============================================================
if __name__ == "__main__":
    print("=" * 70, flush=True)
    print(f"ЗАПУСК ТЕСТА: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
    print("=" * 70, flush=True)

    # test_open_only_com()
    # --- ВАРИАНТ 1: непрерывный поток с диагностикой ---
    # Лучший тест для поиска потерь: покажет lost / corrupted / out_of_order.
    test_continuous_batches(
        speed=1000,
        reverse=False,
        duration=120,
        batch_size=1000,
        recv_batch=10,
        gap_warn_ms=5.0,
        drain_idle_s=2.0,
    )

    # --- ВАРИАНТ 2: нагрузочный тест (2 потока) ---
    # test_load(speeds=[1000], reverse=False, count=1000000, timeout=150, recv_batch=10)

    # --- ВАРИАНТ 3: поиск максимума пропускной способности ---
    # test_find_max_throughput(speed=1000, reverse=False,
    #                          counts=[10, 50, 100, 250, 500, 1000, 2000, 5000,
    #                                  10000, 50000, 100000, 500000, 1000000],
    #                          timeout=60, recv_batch=200)

    # --- ВАРИАНТ 4: одна пачка в одну сторону (2 потока) ---
    # test_one_direction(speed=500, reverse=False, count=1, timeout=1,
    #                    recv_batch=10, repeat=True, loopback=True, verbose=True)
    # test_one_direction(speed=500, reverse=False, count=1, timeout=1,
    #                    recv_batch=10, repeat=True, loopback=False, verbose=True)

    # --- ВАРИАНТ 5: все скорости, обе стороны (2 потока) ---
    # test_all_speeds(both_directions=True, count=5000, timeout=10, recv_batch=10)

    # --- ВАРИАНТ 6: с CANable (2 потока) ---
    # set_speed = 100
    # message_count = 100
    # timeout_s = 1
    # test_canable(speed_kbit=set_speed, reverse=False, count=message_count, timeout=timeout_s,
    #              recv_batch=10)
    # test_canable(speed_kbit=set_speed, reverse=True, count=message_count, timeout=timeout_s,
    #              recv_batch=10)

    # test_canable_python_can(speed_kbit=set_speed, reverse=False, count=message_count, timeout=timeout_s,
    #                         recv_batch=10)
    # test_canable_python_can(speed_kbit=set_speed, reverse=True, count=message_count, timeout=timeout_s,
    #                         recv_batch=10)

    # test_canable_python_can(speed_kbit=set_speed, reverse=False, count=message_count, timeout=timeout_s,
    #                         recv_batch=10, repeat=True, interval_s=1)
    # test_canable_python_can(speed_kbit=set_speed, reverse=True, count=message_count, timeout=timeout_s,
    #                         recv_batch=10, repeat=True, interval_s=1)

    # device_1 = "socket://" + NETCAN_ADDR_1
    # device_2 = "socket://" + NETCAN_ADDR_2
    # device_3 = CANABLE_PORT
    # all_devices = [device_1, device_2, device_3]

    # Пробуем отключить от шины все выше перечисленные устройства
    # TODO проверить эту часть, тут смысл отключить приемо-передатчик от шины, какую команду по slcan надо слать?
    # for _device in all_devices:
    #     try:
    #         device_bus = can.interface.Bus(interface='slcan', channel=_device,
    #                                        bitrate=100 * 1000)
    #         device_bus.LINE_TERMINATOR = b'\r'
    #         device_bus.shutdown()
    #     except Exception as e:
    #         print(e)

    # Теперь берем 2 устройства какие хотим тестировать
    # test_device1 = device_1
    # test_device2 = device_2
    # # speed_can = 500
    # for speed_can in list(SPEED_ENUM.keys()):
    #     test_canable_python_can(speed_kbit=speed_can, sender_ch=test_device1, reciever_ch=test_device2,
    #                             count=message_count, timeout=timeout_s,
    #                             recv_batch=10)
    #     test_canable_python_can(speed_kbit=speed_can, sender_ch=test_device2, reciever_ch=test_device1,
    #                             count=message_count, timeout=timeout_s,
    #                             recv_batch=10)

    # --- ВАРИАНТ 7: серия пачек разного размера (zero-window) ---
    # test_zero_window_series(speed=1000, counts=[50, 100, 200, 300, 500, 1000],
    #                         repeats=3, pause_s=2.0, timeout=10, recv_batch=200)

    # --- ВАРИАНТ 8: только открыть/закрыть (без отправки) ---
    # test_open_only(speed=1000)

    # test_steady_100fps(
    #     speed=1000,
    #     reverse=False,
    #     duration=60,          # 60 секунд -> 6000 кадров при 100 fps
    #     target_fps=100,
    #     gap_warn_ms=5.0,
    #     drain_idle_s=2.0,
    #     recv_batch=10,
    # )

    # --- ВАРИАНТ 9: послать ОДИН кадр в шину ---
    # test_send_one(
    #     addr=NETCAN_ADDR_1,
    #     speed=500,
    #     can_id=0x10203040,
    #     data=b"\xDE\xAD\xBE\xEF\x01\x02\x03\x04",
    #     extended=True,
    #     pause_after=0.5,
    # )
