"""
stat_query.py -- запрос счётчиков CAN у платы через сервер на порту 2003.

Не нужен CANable: скрипт только подключается к плате по TCP, шлёт '?'
и печатает ответ до строки END. Запуск:
    python stat_query.py            (один запрос)
    python stat_query.py 5          (5 запросов подряд, с паузой 10 с)
"""

import socket
import sys
import time

PLATE_HOST = "192.168.0.18"
STAT_PORT = 2003
TIMEOUT_S = 3.0
REPEAT_PAUSE_S = 10.0


def query_once(sock):
    """Шлёт '?' и читает ответ до строки END\\r\\n."""
    sock.sendall(b"?")
    buf = b""
    while not buf.endswith(b"END\r\n"):
        chunk = sock.recv(1024)
        if not chunk:
            raise ConnectionError("плата закрыла соединение до END")
        buf += chunk
    return buf.decode("ascii", errors="replace")


def main():
    repeats = int(sys.argv[1]) if len(sys.argv) > 1 else 10**9

    sock = socket.create_connection((PLATE_HOST, STAT_PORT), timeout=TIMEOUT_S)
    try:
        for i in range(repeats):
            if i > 0:
                time.sleep(REPEAT_PAUSE_S)
            print(f"--- запрос {i + 1} ({time.strftime('%H:%M:%S')}) ---")
            print(query_once(sock), end="")
    finally:
        sock.close()


if __name__ == "__main__":
    main()
