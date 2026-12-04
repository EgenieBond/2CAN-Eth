"""Тест производительности передачи данных между двумя устройствами NetCAN.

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
from vs_can_lib import VSCAN, VSCAN_SPEED_1M, VSCAN_SPEED_125K, VSCAN_SPEED_250K, \
    VSCAN_SPEED_500K, VSCAN_MODE_SELF_RECEPTION

# ============================================================
#                        НАСТРОЙКИ
# ============================================================
NETCAN_ADDR_1 = "192.168.0.18:2001"
NETCAN_ADDR_2 = "192.168.0.18:2002"
CANABLE_PORT = "COM18"

MSG_DATA_SIZE = 8
TEST_CAN_ID = 0x10203040
MSG_COUNT = 5000

REPEAT_INTERVAL_S = 1.0
PAUSE_S = 0.2

# Увеличенный SO_RCVBUF (если VSCAN даёт доступ к сокету). 0 -- не трогать.
SO_RCVBUF_BYTES = 16 * 1024 * 1024   # 16 МБ

# Размер пачки для read_mes_s в приёмнике. Меньше = чаще возврат из
# read_mes_s, быстрее разбор. 200 -- рекомендуем для диагностики потерь.
RECV_BATCH_SIZE = 200

_speeds = {
    125: VSCAN_SPEED_125K,
    250: VSCAN_SPEED_250K,
    500: VSCAN_SPEED_500K,
    1000: VSCAN_SPEED_1M,
}
SPEED_ENUM = MappingProxyType(_speeds)
EMU = 0
random.seed(2026)


# ============================================================
#                  ОБЩИЙ КАРКАС ПАРАЛЛЕЛЬНОГО ЗАПУСКА
# ============================================================
def run_parallel(send_fn, recv_fn):
    """Запускает send_fn и recv_fn в двух потоках ОДНОВРЕМЕННО.

    Возвращает (send_result, recv_result, send_error, recv_error, dt).
    dt -- время от старта до завершения ОБОИХ потоков.
    """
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
    t_send.join()
    t_recv.join()
    t1 = time.perf_counter()

    return send_result[0], recv_result[0], send_error[0], recv_error[0], t1 - t0


def recv_loop(bus, count, timeout, recv_batch, stop_flag=None):
    """Читает из bus порциями по recv_batch, пока не наберёт count кадров
    или не истечёт timeout секунд (или пока stop_flag[0] не станет True).

    Возвращает список принятых сообщений (может быть меньше count).
    """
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
    """Открывает канал и сразу закрывает его. Только для проверки связи,
    отправки/приёма нет."""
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
    """ОПИСАНИЕ:
    Отправляет count кадров через bus_send в ОДНОМ потоке и ОДНОВРЕМЕННО
    читает через bus_recv в ДРУГОМ потоке. Приём читается порциями по
    recv_batch. Возвращает True, если все кадры дошли и совпали побайтово.

    Это базовая функция для всех тестов, где нужна проверка "все ли кадры
    дошли". Она не создаёт искусственного "залп -> ожидание эха": приёмник
    уже читает, пока отправитель ещё пишет.

    ПАРАМЕТРЫ:
      bus_send    -- откуда отправляем
      bus_recv    -- куда должно прийти
      count       -- сколько кадров отправить (по умолчанию MSG_COUNT)
      timeout     -- сколько секунд ждать приёма
      verbose     -- печатать каждый отправленный/принятый кадр
      recv_batch  -- размер порции для read_mes_s (по умолчанию RECV_BATCH_SIZE)
    """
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
    """ОПИСАНИЕ:
    Просто открывает оба NetCAN (или один в loopback) и закрывает.
    Ничего не отправляет и не принимает. Нужен для проверки, что
    каналы открываются, битрейт ставится, и связь с платой есть.

    ПАРАМЕТРЫ:
      speed -- битрейт, Кбит/с (125/250/500/1000)
    """
    with VSCAN(NETCAN_ADDR_1, emulation=EMU) as bus1, VSCAN(NETCAN_ADDR_2, emulation=EMU) as bus2:
        bus1.set_speed(SPEED_ENUM[speed])
        bus2.set_speed(SPEED_ENUM[speed])
        print(f"Открыты каналы: {bus1.port_com}, {bus2.port_com}  ({speed} Kbit/s)")


def test_one_direction(speed=1000, reverse=False, loopback=False, count=None,
                       repeat=False, interval_s=None,
                       verbose=False, timeout=1, recv_batch=None,
                       addr1=None, addr2=None):
    """ОПИСАНИЕ:
    Отправка кадров в одну сторону. Отправка и приём -- ПАРАЛЛЕЛЬНО
    в двух потоках, приём читается порциями по recv_batch.

    Два режима подключения:
      loopback=False (по умолчанию) -- между двумя устройствами (addr1 <-> addr2)
      loopback=True -- одно устройство (addr1) в режиме self-reception
                       (шлёт само себе и сам же принимает)

    ПАРАМЕТРЫ:
      speed      -- битрейт, Кбит/с (125/250/500/1000)
      reverse    -- False: addr1 -> addr2; True: addr2 -> addr1
      loopback   -- True: одно устройство само на себя
      count      -- сколько кадров отправить за проход (по умолчанию MSG_COUNT)
      repeat     -- False: один проход; True: повторять раз в interval_s секунд
      interval_s -- пауза между проходами при repeat=True
      verbose    -- печатать каждый отправленный/принятый кадр
      timeout    -- сколько секунд ждать приёма
      recv_batch -- размер порции для read_mes_s
      addr1/addr2 -- адреса устройств (по умолчанию NETCAN_ADDR_1/2)
    """
    if interval_s is None:
        interval_s = REPEAT_INTERVAL_S
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE
    addr1 = addr1 or NETCAN_ADDR_1
    addr2 = addr2 or NETCAN_ADDR_2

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
    """ОПИСАНИЕ:
    Проходит по всем (или заданным) скоростям и для каждой проверяет
    передачу между двумя устройствами. Отправка и приём -- ПАРАЛЛЕЛЬНО
    в двух потоках, приём читается порциями по recv_batch.

    Для каждой скорости каналы открываются заново.

    ПАРАМЕТРЫ:
      addr1/addr2    -- адреса устройств
      both_directions -- True: проверять 1->2 и 2->1; False: только 1->2
      count          -- сколько кадров на каждую скорость (по умолчанию MSG_COUNT)
      timeout        -- сколько секунд ждать приёма
      speeds         -- список скоростей, Кбит/с (по умолчанию все из SPEED_ENUM)
      verbose        -- печатать каждый кадр
      recv_batch     -- размер порции для read_mes_s
    """
    addr1 = addr1 or NETCAN_ADDR_1
    addr2 = addr2 or NETCAN_ADDR_2
    speeds = speeds or sorted(SPEED_ENUM)
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE

    print(f"Проверяем скорости (Кбит/с): {speeds}")
    results = []

    for speed in speeds:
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
    """ОПИСАНИЕ:
    Обмен между платой (или NetCAN) и адаптером CANable (python-can, slcan).
    Отправка и приём -- ПАРАЛЛЕЛЬНО в двух потоках. Приём:
      - если плата принимает: recv_loop по recv_batch;
      - если CANable принимает: цикл recv с таймаутом recv_timeout_canable
        (python-can recv блокирующий, поэтому порция = 1 сообщение).

    ПАРАМЕТРЫ:
      speed_kbit  -- битрейт, Кбит/с
      reverse     -- False: плата шлёт -> CANable принимает
                     True:  CANable шлёт -> плата принимает
      count       -- сколько кадров за проход
      timeout     -- сколько секунд ждать приёма
      addr        -- адрес платы (по умолчанию host:port из NETCAN_ADDR_1)
      port        -- TCP-порт платы, если нужен другой
      repeat      -- True: повторять раз в interval_s секунд
      interval_s  -- пауза между проходами при repeat=True
      recv_batch  -- размер порции для read_mes_s, когда принимает плата
      recv_timeout_canable -- таймаут recv() CANable, секунды
    """
    if interval_s is None:
        interval_s = REPEAT_INTERVAL_S
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE

    if port is None:
        port = NETCAN_ADDR_1.split(':')[1]
    addr = addr or f"{NETCAN_ADDR_1.split(':')[0]}:{port}"

    with VSCAN(addr, emulation=EMU) as board:
        board.set_speed(SPEED_ENUM[speed_kbit])
        canable = can.interface.Bus(interface='slcan', channel=CANABLE_PORT,
                                    bitrate=speed_kbit * 1000)

        def one_pass():
            if reverse:
                # CANable шлёт -> плата принимает (параллельно)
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
                # Плата шлёт -> CANable принимает (параллельно)
                print(f"=== Плата ({addr}) -> CANable ({CANABLE_PORT}), "
                      f"{speed_kbit} Kbit/s (2 потока, recv_batch={recv_batch}) ===")
                send_msgs = [VSCAN.form_message(TEST_CAN_ID, random.randbytes(MSG_DATA_SIZE))
                             for _ in range(count)]

                def _send():
                    board.write_mes_s(send_msgs)

                def _recv():
                    # CANable: recv() блокирующий, порция = 1 сообщение,
                    # но собираем до count или timeout.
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
                        duration=None, recv_batch=None):
    """ОПИСАНИЕ (внутренняя):
    Один прогон нагрузочного теста. Отправка и приём -- ПАРАЛЛЕЛЬНО,
    приём читается порциями по recv_batch.

    duration=None -- одна пачка из count кадров, замер времени до
                     приёма всех (или timeout).
    duration=<сек> -- гонит пачки по count кадров подряд, пока не наберётся
                     duration секунд, считает pps/kbps по всему времени.

    Возвращает (pps, kbps, received, ok).
    """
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

        def _send():
            t_start = time.perf_counter()
            while (time.perf_counter() - t_start) < duration and not stop_flag[0]:
                send_msgs = [VSCAN.form_message(TEST_CAN_ID, random.randbytes(MSG_DATA_SIZE))
                             for _ in range(count)]
                bus_send.write_mes_s(send_msgs)

        def _recv():
            t_start = time.perf_counter()
            while (time.perf_counter() - t_start) < duration and not stop_flag[0]:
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
    """ОПИСАНИЕ:
    Нагрузочный тест: поочерёдно проходит по всем (или заданным) скоростям,
    на каждой отправляет count кадров и меряет скорость (пакетов/с, КБ/с).
    Отправка и приём -- ПАРАЛЛЕЛЬНО, приём читается порциями по recv_batch.
    В конце -- сводная таблица.

    ПАРАМЕТРЫ:
      addr1/addr2 -- адреса двух устройств
      speeds      -- список скоростей, Кбит/с (по умолчанию все из SPEED_ENUM)
      reverse     -- False: addr1 -> addr2; True: addr2 -> addr1
      count       -- сколько кадров на каждой скорости
      timeout     -- сколько секунд ждать приёма
      recv_batch  -- размер порции для read_mes_s
    """
    addr1 = addr1 or NETCAN_ADDR_1
    addr2 = addr2 or NETCAN_ADDR_2
    speeds = speeds or sorted(SPEED_ENUM)
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE

    print(f"Нагрузочный тест (2 потока), скорости (Кбит/с): {speeds}")
    results = []

    for speed in speeds:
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
                    duration=None, recv_batch=recv_batch)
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
    """ОПИСАНИЕ:
    Находит практический предел: на заданной скорости шины (speed)
    постепенно увеличивает размер пачки (count) и смотрит, на каком объёме
    начинаются потери. Останавливается на первой неудаче.

    Отправка и приём -- ПАРАЛЛЕЛЬНО, приём читается порциями по recv_batch.

    ПАРАМЕТРЫ:
      addr1/addr2 -- адреса устройств (при loopback=True используется только addr1)
      speed       -- битрейт шины, Кбит/с
      reverse     -- False: addr1 -> addr2; True: addr2 -> addr1 (только loopback=False)
      loopback    -- True: одно устройство само на себя
      counts      -- список размеров пачки (по умолчанию большой набор)
      timeout     -- сколько секунд ждать приёма каждой пачки
      sustain_s   -- если задано: после поиска last_good прогнать его
                     в режиме устойчивой нагрузки в течение sustain_s секунд
      recv_batch  -- размер порции для read_mes_s
    """
    addr1 = addr1 or NETCAN_ADDR_1
    addr2 = addr2 or NETCAN_ADDR_2
    counts = counts or [10, 50, 100, 250, 500, 1000, 2000, 5000,
                        10000, 50000, 100000, 500000, 1000000]
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE

    print(f"Поиск максимальной пропускной способности на {speed} Kbit/s"
          + (" (loopback)" if loopback else ""))
    print(f"Пробуем размеры пачки: {counts}")
    results = []
    last_good = None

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

        for count in counts:
            print(f"########## count = {count} ##########")
            pps, kbps, received, ok = _load_pass_parallel(
                bus_send, bus_recv, speed, count, timeout,
                duration=None, recv_batch=recv_batch)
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
        print("=" * 60)
        print(f"ПРОВЕРКА УСТОЙЧИВОЙ НАГРУЗКИ (count={last_good}, {sustain_s:.0f} с)")
        print("=" * 60)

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
                duration=sustain_s, recv_batch=recv_batch)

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
    """ОПИСАНИЕ:
    Непрерывная отправка пачками без ожидания эха: sender и receiver
    работают в отдельных потоках ПАРАЛЛЕЛЬНО. Приём читается порциями
    по recv_batch.

    Каждый кадр несёт в Data: байты 0-3 -- seq (big-endian),
    байты 4-7 -- seq ^ 0xA5A5A5A5 (контроль целостности).

    ДИАГНОСТИКА:
      corrupted    -- битые кадры (не сошлась XOR-проверка)
      seq_breaks   -- разрывы последовательности
      lost         -- сколько кадров пропущено (по разрывам seq)
      out_of_order -- кадры, пришедшие не по порядку
      duplicates   -- дубликаты

    Если lost ~= 0, а received < sent -- потери на ПК (vs_can_lib не
    успевает разбирать, внутренний буфер переполняется).
    Если lost > 0 -- потери в сети/STM32 (retransmission в Wireshark).
    Если corrupted > 0 -- искажения данных (битые кадры).

    ПАРАМЕТРЫ:
      duration     -- сколько секунд непрерывно слать
      batch_size   -- размер одной пачки отправки
      gap_warn_ms  -- порог простоя Python между пачками (мс), после
                      которого печатается предупреждение
      drain_idle_s -- после остановки sender'а: сколько секунд без новых
                      кадров ждать, прежде чем считать приём законченным
      recv_batch   -- размер порции для read_mes_s в приёмнике
    """
    addr1 = addr1 or NETCAN_ADDR_1
    addr2 = addr2 or NETCAN_ADDR_2
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE
    check_xor = 0xA5A5A5A5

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
    """ОПИСАНИЕ:
    Отправляет пачки разного размера с паузами между ними, чтобы в
    Wireshark было видно, при каком размере пачки плата объявляет окно 0.
    Отправка и приём -- ПАРАЛЛЕЛЬНО, приём читается порциями по recv_batch.

    Ожидание: окно платы 5840 байт = ~216 кадров по 27 байт. Пачки меньше
    этого целиком влезают в окно -- нулевого окна быть не должно. Пачки
    больше -- ПК упирается в окно в каждой пачке.

    ПАРАМЕТРЫ:
      counts     -- размеры пачек по порядку
      repeats    -- сколько раз повторить каждый размер
      pause_s    -- пауза между пачками (секунды)
      timeout    -- сколько секунд ждать приёма каждой пачки
      recv_batch -- размер порции для read_mes_s
    """
    addr1 = addr1 or NETCAN_ADDR_1
    addr2 = addr2 or NETCAN_ADDR_2
    counts = counts or [50, 100, 150, 200, 210, 220, 250, 300, 500, 1000]
    if recv_batch is None:
        recv_batch = RECV_BATCH_SIZE

    with VSCAN(addr1, emulation=EMU) as bus1, VSCAN(addr2, emulation=EMU) as bus2:
        bus1.set_speed(SPEED_ENUM[speed])
        bus2.set_speed(SPEED_ENUM[speed])
        time.sleep(PAUSE_S)

        t0 = time.perf_counter()
        print(f"Серия пачек с паузой {pause_s} с, каждый размер x{repeats} "
              f"(2 потока, recv_batch={recv_batch})")
        for count in counts:
            for r in range(repeats):
                t = time.perf_counter() - t0
                print(f"--- t={t:8.3f} с  count={count:5d} ({count * 27} байт)  "
                      f"повтор {r + 1}/{repeats}")
                send_and_check_parallel(bus1, bus2, count=count, timeout=timeout,
                                        recv_batch=recv_batch)
                time.sleep(pause_s)


# ============================================================
#                           MAIN
# ============================================================
if __name__ == "__main__":
    # --- ВАРИАНТ 1: непрерывный поток с диагностикой ---
    # Лучший тест для поиска потерь: покажет lost / corrupted / out_of_order.
    test_continuous_batches(
        speed=1000,
        reverse=False,
        duration=150,
        batch_size=1000000,
        recv_batch=10,
        gap_warn_ms=5.0,
        drain_idle_s=2.0,
    )

    # --- ВАРИАНТ 2: нагрузочный тест (2 потока) ---
    test_load(speeds=[1000], reverse=False, count=1000000, timeout=60, recv_batch=200)

    # --- ВАРИАНТ 3: поиск максимума пропускной способности ---
    # test_find_max_throughput(speed=1000, reverse=False,
    #                          counts=[10, 50, 100, 250, 500, 1000, 2000, 5000,
    #                                  10000, 50000, 100000, 500000, 1000000],
    #                          timeout=60, recv_batch=200)

    # --- ВАРИАНТ 4: одна пачка в одну сторону (2 потока) ---
    # test_one_direction(speed=1000, reverse=False, count=10000, timeout=30,
    #                    recv_batch=200)

    # --- ВАРИАНТ 5: все скорости, обе стороны (2 потока) ---
    # test_all_speeds(both_directions=True, count=5000, timeout=10, recv_batch=200)

    # --- ВАРИАНТ 6: с CANable (2 потока) ---
    # test_canable(speed_kbit=1000, reverse=False, count=5000, timeout=30,
    #              recv_batch=200)
    # test_canable(speed_kbit=1000, reverse=True, count=5000, timeout=30,
    #              recv_batch=200)

    # --- ВАРИАНТ 7: серия пачек разного размера (zero-window) ---
    # test_zero_window_series(speed=1000, counts=[50, 100, 200, 300, 500, 1000],
    #                         repeats=3, pause_s=2.0, timeout=10, recv_batch=200)

    # --- ВАРИАНТ 8: только открыть/закрыть (без отправки) ---
    # test_open_only(speed=1000)