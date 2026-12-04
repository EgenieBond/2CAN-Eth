"""Поиск максимального размера пачки, которую переваривает vs_can_lib.

Идея: vs_can_lib внутри имеет буфер. Если за один раз приходит больше
кадров, чем буфер вмещает, лишние теряются. CAN физически даёт ~7000
кадров/с, поэтому пачка из N кадров доставляется за N/7000 секунд.
Если vs_can_lib не успевает разбирать — буфер переполняется, потери.

Тест:
  1. Открывает ОДИН канал (2001 -> 2002), без переоткрытий.
  2. Для каждого размера пачки (из списка, по возрастанию):
       - шлёт ОДНУ пачку,
       - ЖДЁТ приёма ВСЕХ кадров (или timeout),
       - делает ПАУЗУ, чтобы vs_can_lib разобрала остатки,
       - печатает: отправлено, принято, потеряно, время, скорость.
  3. Останавливается на первом размере, где есть потери.

Опционально: бинарный поиск (bsearch=True) — быстрее находит границу.

ПАРАМЕТРЫ:
  counts       -- список размеров пачки (по возрастанию), либо (lo, hi) для
                  бинарного поиска.
  timeout      -- сколько секунд ждать приёма одной пачки.
  pause_s      -- пауза между пачками (дать vs_can_lib разобрать остатки).
  recv_batch   -- размер пачки для read_mes_s в приёмнике (меньше = чаще
                  возврат, но выше накладные расходы; 200-500 -- разумно).
  bsearch      -- если True, counts должен быть (lo, hi), и тест делает
                  бинарный поиск максимального размера без потерь.
"""
import random
import time
import threading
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

MSG_DATA_SIZE = 8
TEST_CAN_ID = 0x10203040

# Увеличенный SO_RCVBUF (если VSCAN даёт доступ к сокету). 0 -- не трогать.
SO_RCVBUF_BYTES = 16 * 1024 * 1024   # 16 МБ

# Размер пачки для read_mes_s в приёмнике.
RECV_BATCH_SIZE = 500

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


# ============================================================
#        ОДНА ПАЧКА: ОТПРАВКА ПАРАЛЛЕЛЬНО С ПРИЁМОМ
# ============================================================
def run_one_batch(bus_send, bus_recv, count, timeout, recv_batch, verbose=False):
    """Отправляет ОДНУ пачку из count кадров через bus_send,
    ОДНОВРЕМЕННО читает через bus_recv в другом потоке.

    Возвращает (received, sent, dt, ok), где:
      received -- сколько принято,
      sent     -- сколько отправлено,
      dt       -- время от старта до завершения приёма (или timeout),
      ok       -- True если received == sent и все кадры совпали.
    """
    send_msgs = [VSCAN.form_message(TEST_CAN_ID, random.randbytes(MSG_DATA_SIZE))
                 for _ in range(count)]

    recv_msgs = []
    send_err = [None]
    recv_err = [None]
    t0 = time.perf_counter()
    t1 = [None]

    def _send():
        try:
            bus_send.write_mes_s(send_msgs)
        except Exception as e:
            send_err[0] = e

    def _recv():
        try:
            start = time.perf_counter()
            while len(recv_msgs) < count and (time.perf_counter() - start) < timeout:
                chunk = bus_recv.read_mes_s(recv_batch)
                if chunk:
                    recv_msgs.extend(chunk)
            t1[0] = time.perf_counter()
        except Exception as e:
            recv_err[0] = e

    t_send = threading.Thread(target=_send)
    t_recv = threading.Thread(target=_recv)

    t_recv.start()
    t_send.start()
    t_send.join()
    t_recv.join()
    if t1[0] is None:
        t1[0] = time.perf_counter()

    dt = t1[0] - t0
    if send_err[0] is not None:
        print(f"  <Error> sender: {send_err[0]!r}")
    if recv_err[0] is not None:
        print(f"  <Error> receiver: {recv_err[0]!r}")

    received = len(recv_msgs)
    # Побайтовое сравнение -- только если размеры совпали.
    # (Если received < sent, сравнивать нечего -- уже потеря.)
    ok = (send_err[0] is None and recv_err[0] is None
          and received == count and recv_msgs == send_msgs)

    if verbose and received > 0:
        for i in range(min(3, len(recv_msgs))):
            print(f"    recv[{i}] = {recv_msgs[i]!r}")
        if len(recv_msgs) > 6:
            print(f"    ... всего {len(recv_msgs)}")

    return received, count, dt, ok


# ============================================================
#        ПОИСК МАКСИМАЛЬНОЙ ПАЧКИ (ЛИНЕЙНЫЙ)
# ============================================================
def find_max_batch_linear(addr1, addr2, speed, counts, timeout, pause_s,
                          recv_batch, verbose=False):
    """Линейный поиск: идёт по counts по возрастанию, для каждого размера
    шлёт ОДНУ пачку, ждёт приёма, печатает результат. Останавливается на
    первом размере, где есть потери.

    Возвращает last_good -- максимальный размер пачки без потерь.
    """
    last_good = None
    results = []

    with VSCAN(addr1, emulation=EMU) as bus1, VSCAN(addr2, emulation=EMU) as bus2:
        bus1.set_speed(SPEED_ENUM[speed])
        bus2.set_speed(SPEED_ENUM[speed])
        time.sleep(pause_s)
        set_so_rcvbuf(bus2, SO_RCVBUF_BYTES)

        print(f"Линейный поиск: counts={counts}")
        print(f"  timeout={timeout} с, pause_s={pause_s} с, recv_batch={recv_batch}")
        print()

        for count in counts:
            print(f"########## count = {count} ##########")
            received, sent, dt, ok = run_one_batch(
                bus1, bus2, count, timeout, recv_batch, verbose=verbose)
            lost = sent - received
            pps = received / dt if dt > 0 else 0.0
            print(f"  отправлено: {sent}, принято: {received}, потеряно: {lost}")
            print(f"  время: {dt:.4f} с, скорость: {pps:.1f} пакет/с")
            print(f"  {'OK' if ok else 'ОШИБКА'}")
            print()

            results.append((count, received, lost, dt, pps, ok))

            if ok:
                last_good = count
            else:
                print(f"<Стоп> Потери начались на count={count}, дальше не идём")
                break

            # Пауза, чтобы vs_can_lib разобрала остатки (важно!)
            time.sleep(pause_s)

    # Итоговая таблица
    print("=" * 70)
    print("ИТОГ (линейный поиск)")
    print("=" * 70)
    print(f"{'count':>10} {'принято':>10} {'потеряно':>10} "
          f"{'время, с':>10} {'пакет/с':>10} {'статус':>8}")
    for count, received, lost, dt, pps, ok in results:
        print(f"{count:>10} {received:>10} {lost:>10} "
              f"{dt:>10.4f} {pps:>10.1f} {'OK' if ok else 'ОШИБКА':>8}")
    print()
    if last_good is None:
        print("Даже наименьшая пачка не прошла -- проблема раньше, чем в объёме")
    else:
        print(f"Максимальная пачка без потерь: count={last_good}")
    print()
    return last_good


# ============================================================
#        ПОИСК МАКСИМАЛЬНОЙ ПАЧКИ (БИНАРНЫЙ)
# ============================================================
def find_max_batch_bsearch(addr1, addr2, speed, lo, hi, timeout, pause_s,
                           recv_batch, verbose=False):
    """Бинарный поиск максимального размера пачки без потерь.

    lo -- заведомо проходной размер (например, 100).
    hi -- заведомо провальный размер (например, 1_000_000).
    Ищет границу между "всё проходит" и "есть потери".
    """
    print(f"Бинарный поиск: lo={lo}, hi={hi}")
    print(f"  timeout={timeout} с, pause_s={pause_s} с, recv_batch={recv_batch}")
    print()

    results = []

    with VSCAN(addr1, emulation=EMU) as bus1, VSCAN(addr2, emulation=EMU) as bus2:
        bus1.set_speed(SPEED_ENUM[speed])
        bus2.set_speed(SPEED_ENUM[speed])
        time.sleep(pause_s)
        set_so_rcvbuf(bus2, SO_RCVBUF_BYTES)

        while (hi - lo) > max(1, lo // 20):  # точность ~5%
            mid = (lo + hi) // 2
            print(f"########## mid = {mid} (lo={lo}, hi={hi}) ##########")
            received, sent, dt, ok = run_one_batch(
                bus1, bus2, mid, timeout, recv_batch, verbose=verbose)
            lost = sent - received
            pps = received / dt if dt > 0 else 0.0
            print(f"  отправлено: {sent}, принято: {received}, потеряно: {lost}")
            print(f"  время: {dt:.4f} с, скорость: {pps:.1f} пакет/с")
            print(f"  {'OK' if ok else 'ОШИБКА'}")
            print()

            results.append((mid, received, lost, dt, pps, ok))

            if ok:
                lo = mid
            else:
                hi = mid

            time.sleep(pause_s)

    # Итоговая таблица
    print("=" * 70)
    print("ИТОГ (бинарный поиск)")
    print("=" * 70)
    print(f"{'mid':>10} {'принято':>10} {'потеряно':>10} "
          f"{'время, с':>10} {'пакет/с':>10} {'статус':>8}")
    for mid, received, lost, dt, pps, ok in results:
        print(f"{mid:>10} {received:>10} {lost:>10} "
              f"{dt:>10.4f} {pps:>10.1f} {'OK' if ok else 'ОШИБКА':>8}")
    print()
    print(f"Максимальная пачка без потерь: ~{lo} (hi={hi} уже с потерями)")
    print()
    return lo


# ============================================================
#        ТЕСТ: ПАЧКИ С ПАУЗОЙ (ДИАГНОСТИКА vs_can_lib)
# ============================================================
def test_pause_effect(addr1, addr2, speed, count, timeout,
                      pauses=(0.0, 0.05, 0.1, 0.5, 1.0, 2.0), recv_batch=RECV_BATCH_SIZE):
    """Проверяет, как ПАУЗА перед отправкой влияет на потери.

    Если при больших паузах потери исчезают -- значит, vs_can_lib
    переполняется именно из-за того, что предыдущая пачка ещё не
    разобрана. Это подтверждает гипотезу "vs_can_lib -- узкое место".
    """
    print(f"Тест влияния паузы на потери (count={count}, {count / 7000:.2f} с данных)")
    print(f"  {'пауза, с':>10} {'принято':>10} {'потеряно':>10} {'статус':>8}")
    print()

    with VSCAN(addr1, emulation=EMU) as bus1, VSCAN(addr2, emulation=EMU) as bus2:
        bus1.set_speed(SPEED_ENUM[speed])
        bus2.set_speed(SPEED_ENUM[speed])
        time.sleep(0.5)
        set_so_rcvbuf(bus2, SO_RCVBUF_BYTES)

        for pause in pauses:
            time.sleep(pause)  # пауза ПЕРЕД отправкой
            received, sent, dt, ok = run_one_batch(
                bus1, bus2, count, timeout, recv_batch)
            lost = sent - received
            print(f"  {pause:>10.2f} {received:>10} {lost:>10} "
                  f"{'OK' if ok else 'ОШИБКА':>8}")
            time.sleep(0.5)  # дать разобрать остатки


# ============================================================
#                           MAIN
# ============================================================
if __name__ == "__main__":
    # --- ВАРИАНТ 1: линейный поиск (по списку) ---
    # Хорошо, если вы примерно знаете, где граница (10k-100k).
    # find_max_batch_linear(
    #     addr1=NETCAN_ADDR_1,
    #     addr2=NETCAN_ADDR_2,
    #     speed=1000,
    #     counts=[10000, 20000, 30000, 40000, 50000, 60000, 70000, 80000, 90000, 100000],
    #     timeout=60.0,       # на 100k кадров при 7000/с нужно ~15 с, с запасом 60
    #     pause_s=2.0,        # пауза между пачками -- дать vs_can_lib разобрать
    #     recv_batch=500,     # 500 -- разумный компромисс
    #     verbose=False,
    # )

    # --- ВАРИАНТ 2: бинарный поиск (быстрее) ---
    find_max_batch_bsearch(
        addr1=NETCAN_ADDR_1,
        addr2=NETCAN_ADDR_2,
        speed=1000,
        lo=10000,           # заведомо проходной (из вашего лога)
        hi=10000000,        # заведомо провальный (100k уже провалился)
        timeout=600.0,
        pause_s=0.5,
        recv_batch=500,
    )

    # --- ВАРИАНТ 3: влияние паузы (диагностика vs_can_lib) ---
    # Если при паузах потери исчезают -- vs_can_lib не успевает разбирать.
    # test_pause_effect(
    #     addr1=NETCAN_ADDR_1,
    #     addr2=NETCAN_ADDR_2,
    #     speed=1000,
    #     count=100000,   # размер, на котором были потери
    #     timeout=60.0,
    #     pauses=(0.0, 0.1, 0.5, 1.0, 2.0, 5.0),
    # )