/*
 * stat_server.h
 *      Author: Egenie
 *
 * Второй TCP-сервер платы для диагностики: порт STAT_PORT (2003).
 * Клиент шлёт символ '?' -- сервер отвечает строкой счётчиков по каждому
 * CAN-каналу, потом строкой "END\r\n". Работает параллельно с основным
 * сервером (порты 2001/2002) и не трогает SLCAN-поток.
 */

#ifndef STAT_SERVER_H
#define STAT_SERVER_H

#ifdef __cplusplus
extern "C" {
#endif

/* Вызывать ПОСЛЕ MX_LWIP_Init() и после RawTcpServer_Init().
 * Сам сервер создаётся в tcpip-потоке через tcpip_callback(). */
void RawStatServer_Init(void);

#ifdef __cplusplus
}
#endif

#endif /* STAT_SERVER_H */
