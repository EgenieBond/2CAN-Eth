/*
 * can_task.c
 *      Author: Egenie
 *
 *  Версия со счётчиками
 *  ОДНА таблица прерываний FDCAN, все на LINE0
 */

#include "can_task.h"
#include "cmsis_os.h"
#include "app_queues.h"
#include "debug_uart.h"
#include "event_log.h"
#include "can_types.h"
#include "main.h"
#include "client_handler.h"   /* ClientHandler_AddRecvCredit -- кредит от CanTask */

#include <stdio.h>
#include <string.h>
#include <stdint.h>

extern FDCAN_HandleTypeDef hfdcan1;
extern FDCAN_HandleTypeDef hfdcan2;

typedef struct
{
    uint32_t prescaler;
    uint32_t sjw;
    uint32_t tseg1;
    uint32_t tseg2;
} can_bittiming_t;

/* ------------------------------------------------------------------------ */
/* Статистика канала. Выводится в сетевой ответ на "?" (CanTask_FormatStats).
 * Каждое поле описано в counters_description.md (что считает, когда
 * вызывается, пример ошибки). Здесь -- краткие пометки:
 *   ISR приёма   : rx_irq, rx_fifo_residual, rx_ok, rx_queue_drop,
 *                  rx_fifo0_lost, rx_fifo1_lost (всегда 0: FIFO1 не используется)
 *   ISR ошибок   : pea, ped, err_stuff..err_crc, elo, wdi, ara, last_lec,
 *                  bus_off_count, err_passive_count, warn_count
 *   Задача CAN   : tx_ok, tx_drop, tx_full, tec, rec, tec_max, rec_max,
 *                  err_frames, fifo_fill_max, bus_off, error_passive,
 *                  warning_status
 * ------------------------------------------------------------------------ */
typedef struct
{
    /* --- состояние узла (задача CanTask) --- */
    volatile uint32_t tec;              /* TEC: счётчик ошибок передачи, текущий */
    volatile uint32_t rec;              /* REC: счётчик ошибок приёма, текущий */
    volatile uint32_t tec_max;          /* максимум TEC за время работы канала */
    volatile uint32_t rec_max;          /* максимум REC за время работы канала */
    volatile uint32_t err_frames;       /* сумма CEL: все ошибочные кадры на шине */
    volatile uint32_t fifo_fill_max;    /* максимум заполнения RX FIFO0 (поле F0FL, 0..размер FIFO0 из Init) */
    volatile uint32_t bus_off;          /* PSR.BO сейчас (0/1) */
    volatile uint32_t error_passive;    /* PSR.EP сейчас (0/1) */
    volatile uint32_t warning_status;   /* PSR.EW сейчас (0/1) */

    /* --- приём (ISR HAL_FDCAN_RxFifo0Callback) --- */
    volatile uint32_t rx_irq;           /* сколько раз пришло прерывание "новый кадр" */
    volatile uint32_t rx_fifo_residual; /* сколько раз в момент прерывания в FIFO было >1 кадра */
    volatile uint32_t rx_ok;            /* кадр снят из RX FIFO0 и положен в очередь ОС */
    volatile uint32_t rx_queue_drop;    /* кадр снят, но очередь ОС полна -- потерян */
    volatile uint32_t rx_fifo0_lost;    /* IR.RF0L: аппаратно потерян кадр (FIFO0 был полон) */
    volatile uint32_t rx_fifo1_lost;    /* IR.RF1L: FIFO1 не используется -> всегда 0 */

    /* --- передача --- */
    volatile uint32_t tx_ok;            /* кадр положен в TX FIFO (HAL_OK), ещё НЕ обязательно в линии */
    volatile uint32_t tx_drop;          /* HAL_FDCAN_AddMessageToTxFifoQ вернул ошибку -- кадр потерян */
    volatile uint32_t tx_full;          /* сколько раз задача увидела TX FIFO полным */
    volatile uint32_t tx_event_lost;    /* IR.TEFL: потеряно событие TX Event FIFO (сейчас TX events выключены -> 0) */

    /* --- ошибки протокола (ISR HAL_FDCAN_ErrorCallback) --- */
    volatile uint32_t last_lec;         /* последний код ошибки PSR.LEC (0..7, 7 = нет изменений) */
    volatile uint32_t pea;              /* IR.PEA: ошибка протокола в арбитраже (в Classic CAN -- любая ошибка кадра) */
    volatile uint32_t ped;              /* IR.PED: ошибка протокола в фазе данных (CAN FD, у нас 0) */
    volatile uint32_t err_stuff;        /* LEC=1: ошибка бит-стаффинга */
    volatile uint32_t err_form;         /* LEC=2: ошибка формы кадра */
    volatile uint32_t err_ack;          /* LEC=3: нет подтверждения ACK */
    volatile uint32_t err_bit1;         /* LEC=4: передали рецессивный, на шине доминантный */
    volatile uint32_t err_bit0;         /* LEC=5: передали доминантный, на шине рецессивный */
    volatile uint32_t err_crc;          /* LEC=6: ошибка CRC */
    volatile uint32_t elo;              /* IR.ELO: счётчик CEL переполнился (255) */
    volatile uint32_t wdi;              /* IR.WDI: сторожевой таймер RAM сообщений (в норме 0) */
    volatile uint32_t ara;              /* IR.ARA: обращение к зарезервированному адресу RAM (в норме 0) */

    /* --- смена состояния (ISR HAL_FDCAN_ErrorStatusCallback) --- */
    volatile uint32_t warn_count;       /* IR.EW: вошли в WARNING (TEC или REC >= 96) */
    volatile uint32_t err_passive_count;/* IR.EP: вошли в ERROR PASSIVE */
    volatile uint32_t bus_off_count;    /* IR.BO: вошли в BUS-OFF */
} FDCAN_DiagStats_t;

volatile FDCAN_DiagStats_t can_stats[NUM_CHANNELS] = {
    { 0 },
    { 0 },
};

/* Прерывания FDCAN, которые включаем. Все на одной линии LINE0. */
#define CAN_IT_ALL_ENABLED  (FDCAN_IT_RX_FIFO0_NEW_MESSAGE   | \
                             FDCAN_IT_RX_FIFO0_MESSAGE_LOST  | \
                             FDCAN_IT_TX_EVT_FIFO_ELT_LOST   | \
                             FDCAN_IT_ERROR_PASSIVE          | \
                             FDCAN_IT_ERROR_WARNING          | \
                             FDCAN_IT_BUS_OFF                | \
                             FDCAN_IT_ARB_PROTOCOL_ERROR     | \
                             FDCAN_IT_DATA_PROTOCOL_ERROR    | \
                             FDCAN_IT_ERROR_LOGGING_OVERFLOW | \
                             FDCAN_IT_RAM_WATCHDOG           | \
                             FDCAN_IT_RESERVED_ADDRESS_ACCESS)

/* Период опроса регистров состояния (PSR, RXF0S), мс. ECR читаем каждую итерацию. */
#define HWSTAT_SAMPLE_PERIOD_MS   100U

typedef struct
{
    FDCAN_HandleTypeDef *hfdcan;
    osThreadId_t          task_handle;
    uint8_t               started;
    volatile uint32_t     tx_credit_granted_bytes;
    volatile uint32_t     tx_credit_granted_frames;
} can_channel_ctx_t;

static can_channel_ctx_t g_channels[NUM_CHANNELS] =
{
    { NULL, NULL, 0, 0, 0 },
    { NULL, NULL, 0, 0, 0 },
};

#define CLK_FDCAN	50000000U

static int CanTask_BuildTxHeader(const can_frame_t *frame, FDCAN_TxHeaderTypeDef *hdr);
static int CanTask_GetBitTiming(uint32_t bitrate_bps, can_bittiming_t *bt);
static int CanTask_FdcanRxToCanFrame(const FDCAN_RxHeaderTypeDef *rx_hdr,
                                     const uint8_t *rx_data,
                                     can_frame_t *out_frame);
static void CanTask(void *argument);

static FDCAN_HandleTypeDef *ChannelHandle(uint8_t channel_id)
{
    if (channel_id >= NUM_CHANNELS) { return NULL; }
    return g_channels[channel_id].hfdcan;
}

static int8_t ChannelIdFromHandle(const FDCAN_HandleTypeDef *hfdcan)
{
    for (uint8_t i = 0; i < NUM_CHANNELS; i++)
    {
        if (g_channels[i].hfdcan == hfdcan) { return (int8_t)i; }
    }
    return -1;
}

/* Сброс всех счётчиков канала. Вызывается при открытии канала. */
void CanTask_ResetStats(uint8_t channel_id)
{
    if (channel_id >= NUM_CHANNELS) { return; }

    uint32_t primask = __get_PRIMASK();
    __disable_irq();

    memset((void *)&can_stats[channel_id], 0, sizeof(can_stats[channel_id]));
    can_stats[channel_id].last_lec = 7U;   /* 7 = NO_CHANGE (нет ошибки) */

    if (primask == 0U) {
        __enable_irq();
    }
}

static int CanTask_BuildTxHeader(const can_frame_t *frame, FDCAN_TxHeaderTypeDef *hdr)
{
    if ((frame == NULL) || (hdr == NULL)) { return -1; }
    if (frame->Size > 8U) { return -1; }

    memset(hdr, 0, sizeof(*hdr));
    hdr->Identifier = frame->Id;

    if ((frame->Flags & CAN_FLAG_EXTENDED) != 0U)
    {
        hdr->IdType = FDCAN_EXTENDED_ID;
    }
    else
    {
        if (frame->Id > 0x7FFU) { return -1; }
        hdr->IdType = FDCAN_STANDARD_ID;
    }

    hdr->TxFrameType = FDCAN_DATA_FRAME;

    switch (frame->Size)
    {
        case 0: hdr->DataLength = FDCAN_DLC_BYTES_0; break;
        case 1: hdr->DataLength = FDCAN_DLC_BYTES_1; break;
        case 2: hdr->DataLength = FDCAN_DLC_BYTES_2; break;
        case 3: hdr->DataLength = FDCAN_DLC_BYTES_3; break;
        case 4: hdr->DataLength = FDCAN_DLC_BYTES_4; break;
        case 5: hdr->DataLength = FDCAN_DLC_BYTES_5; break;
        case 6: hdr->DataLength = FDCAN_DLC_BYTES_6; break;
        case 7: hdr->DataLength = FDCAN_DLC_BYTES_7; break;
        case 8: hdr->DataLength = FDCAN_DLC_BYTES_8; break;
        default: return -1;
    }

    hdr->ErrorStateIndicator = FDCAN_ESI_PASSIVE;
    hdr->BitRateSwitch = FDCAN_BRS_OFF;
    hdr->FDFormat = FDCAN_CLASSIC_CAN;
    hdr->TxEventFifoControl = FDCAN_NO_TX_EVENTS;
    hdr->MessageMarker = 0xDD;

    return 0;
}

/**
 * @brief Расчёт таймингов FDCAN по битрейту (перебор TQ 25..10, SP 87.5 %)
 * @return 0 если подобрано, -1 если нет
 */
int CanTask_GetBitTiming(uint32_t bitrate_bps, can_bittiming_t *bt)
{
    uint32_t fdcan_clk_hz = CLK_FDCAN;
    uint32_t target_bitrate = bitrate_bps;

    uint32_t best_prescaler = 0;
    uint32_t best_seg1 = 0;
    uint32_t best_seg2 = 0;
    uint32_t best_br_err = UINT32_MAX;
    uint32_t best_sp_err = UINT32_MAX;

    for (uint32_t tq = 25; tq >= 10; tq--)
    {
        uint32_t prescaler = (fdcan_clk_hz + (target_bitrate * tq) / 2) / (target_bitrate * tq);

        if (prescaler < 1 || prescaler > 512) {
            continue;
        }

        uint32_t actual_bitrate = fdcan_clk_hz / (prescaler * tq);
        uint32_t br_err = (actual_bitrate > target_bitrate)
                          ? (actual_bitrate - target_bitrate)
                          : (target_bitrate - actual_bitrate);

        if (br_err * 100 > target_bitrate) {
            continue;
        }

        uint32_t seg1 = ((tq * 875 + 500) / 1000) - 1;
        uint32_t seg2 = tq - 1 - seg1;

        if (seg1 < 1 || seg1 > 256 || seg2 < 1 || seg2 > 128) {
            continue;
        }

        uint32_t actual_sp = ((1 + seg1) * 1000) / tq;
        uint32_t sp_err = (actual_sp > 875) ? (actual_sp - 875) : (875 - actual_sp);

        if (br_err < best_br_err || (br_err == best_br_err && sp_err < best_sp_err))
        {
            best_br_err = br_err;
            best_sp_err = sp_err;
            best_prescaler = prescaler;
            best_seg1 = seg1;
            best_seg2 = seg2;

            if (best_br_err == 0 && best_sp_err == 0) {
                break;
            }
        }
    }

    if (best_prescaler == 0) {
        return -1;
    }

    bt->prescaler = best_prescaler;
    bt->sjw = best_seg2;
    bt->tseg1 = best_seg1;
    bt->tseg2 = best_seg2;
    LOG_ERR("[CAN] bitrate_bps=%d, bt->prescaler=%d, bt->sjw=%d, bt->tseg1=%d, bt->tseg2=%d\r\n",
    		bitrate_bps, bt->prescaler, bt->sjw, bt->tseg1, bt->tseg2);
    return 0;
}

int CanTask_Open(uint8_t channel_id, core_can_mode_t mode, uint32_t bitrate_bps)
{
    FDCAN_FilterTypeDef sFilterConfig;
    can_bittiming_t bt;
    FDCAN_HandleTypeDef *hfdcan = ChannelHandle(channel_id);

    if (hfdcan == NULL)
    {
        LOG_ERR("[CAN] id=%u ERROR: invalid channel_id\r\n", (unsigned)channel_id);
        return -1;
    }

    if (g_channels[channel_id].started)
    {
        if (HAL_FDCAN_Stop(hfdcan) != HAL_OK)
        {
            LOG_ERR("[CAN] ch%u ERROR: HAL_FDCAN_Stop failed before reopen\r\n",
                            (unsigned)channel_id);
            return -1;
        }
        g_channels[channel_id].started = 0;
        LOG_INFO("[CAN] ch%u controller stopped before reopen\r\n", (unsigned)channel_id);
    }

    /* Счётчики обнуляем ДО включения прерываний, чтобы не потерять события. */
    CanTask_ResetStats(channel_id);

    if (CanTask_GetBitTiming(bitrate_bps, &bt) != 0)
    {
        LOG_ERR("[CAN] ch%u ERROR: unsupported bitrate %lu bit/s\r\n",
                        (unsigned)channel_id, (unsigned long)bitrate_bps);
        return -1;
    }

    hfdcan->Init.NominalPrescaler     = bt.prescaler;
    hfdcan->Init.NominalSyncJumpWidth = bt.sjw;
    hfdcan->Init.NominalTimeSeg1      = bt.tseg1;
    hfdcan->Init.NominalTimeSeg2      = bt.tseg2;

    if (bitrate_bps == 500000U)
    {
        hfdcan->Init.DataPrescaler = 25;
        hfdcan->Init.DataSyncJumpWidth = 1;
        hfdcan->Init.DataTimeSeg1 = 2;
        hfdcan->Init.DataTimeSeg2 = 1;
    }
    else
    {
        hfdcan->Init.DataPrescaler = 13;
        hfdcan->Init.DataSyncJumpWidth = 1;
        hfdcan->Init.DataTimeSeg1 = 2;
        hfdcan->Init.DataTimeSeg2 = 1;
    }

    switch (mode)
    {
        case CORE_CAN_MODE_NORMAL:         hfdcan->Init.Mode = FDCAN_MODE_NORMAL; break;
        case CORE_CAN_MODE_LISTEN_ONLY:    hfdcan->Init.Mode = FDCAN_MODE_BUS_MONITORING; break;
        case CORE_CAN_MODE_SELF_RECEPTION: hfdcan->Init.Mode = FDCAN_MODE_EXTERNAL_LOOPBACK; break;

        default:
            LOG_ERR("[CAN] ch%u ERROR: invalid mode in CanTask_Open\r\n", (unsigned)channel_id);
            return -1;
    }

    if (HAL_FDCAN_Init(hfdcan) != HAL_OK)
    {
        LOG_ERR("[CAN] ch%u ERROR: HAL_FDCAN_Init failed\r\n", (unsigned)channel_id);
        return -1;
    }

    LOG_INFO("[CAN] ch%u NBTP=0x%08lX (prescaler=%lu sjw=%lu tseg1=%lu tseg2=%lu)\r\n",
                    (unsigned)channel_id,
                    (unsigned long)hfdcan->Instance->NBTP,
                    (unsigned long)bt.prescaler,
                    (unsigned long)bt.sjw,
                    (unsigned long)bt.tseg1,
                    (unsigned long)bt.tseg2);

    memset(&sFilterConfig, 0, sizeof(sFilterConfig));
    sFilterConfig.IdType = FDCAN_STANDARD_ID;
    sFilterConfig.FilterIndex = 0;
    sFilterConfig.FilterType = FDCAN_FILTER_MASK;
    sFilterConfig.FilterConfig = FDCAN_FILTER_TO_RXFIFO0;
    sFilterConfig.FilterID1 = 0x000;
    sFilterConfig.FilterID2 = 0x000;
    if (HAL_FDCAN_ConfigFilter(hfdcan, &sFilterConfig) != HAL_OK)
    {
        LOG_ERR("[CAN] ch%u ERROR: ConfigFilter (std) failed\r\n", (unsigned)channel_id);
        return -1;
    }

    sFilterConfig.IdType = FDCAN_EXTENDED_ID;
    sFilterConfig.FilterID1 = 0x00000000;
    sFilterConfig.FilterID2 = 0x00000000;
    if (HAL_FDCAN_ConfigFilter(hfdcan, &sFilterConfig) != HAL_OK)
    {
        LOG_ERR("[CAN] ch%u ERROR: ConfigFilter (ext) failed\r\n", (unsigned)channel_id);
        return -1;
    }

    if (HAL_FDCAN_ConfigGlobalFilter(hfdcan,
                                     FDCAN_ACCEPT_IN_RX_FIFO0,
                                     FDCAN_ACCEPT_IN_RX_FIFO0,
                                     FDCAN_REJECT_REMOTE,
                                     FDCAN_REJECT_REMOTE) != HAL_OK)
    {
        LOG_ERR("[CAN] ch%u ERROR: ConfigGlobalFilter failed\r\n", (unsigned)channel_id);
        return -1;
    }

    /* ЕДИНСТВЕННАЯ настройка прерываний: все на LINE0 (у неё есть NVIC). */
    if (HAL_FDCAN_ConfigInterruptLines(hfdcan, CAN_IT_ALL_ENABLED,
                                       FDCAN_INTERRUPT_LINE0) != HAL_OK)
    {
        LOG_ERR("[CAN] ch%u ERROR: ConfigInterruptLines failed\r\n", (unsigned)channel_id);
        return -1;
    }

    /* Последний аргумент -- маска буферов для TC. TC не включён, поэтому 0. */
    if (HAL_FDCAN_ActivateNotification(hfdcan, CAN_IT_ALL_ENABLED, 0U) != HAL_OK)
    {
        LOG_ERR("[CAN] ch%u ERROR: ActivateNotification failed\r\n", (unsigned)channel_id);
        return -1;
    }

    if (HAL_FDCAN_Start(hfdcan) != HAL_OK)
    {
        LOG_ERR("[CAN] ch%u ERROR: HAL_FDCAN_Start failed\r\n", (unsigned)channel_id);
        return -1;
    }

    g_channels[channel_id].tx_credit_granted_bytes = 0;
    g_channels[channel_id].tx_credit_granted_frames = 0;
    g_channels[channel_id].started = 1;

    LOG_INFO("[CAN] ch%u RX/TX/error interrupts active (LINE0)\r\n", (unsigned)channel_id);
    LOG_INFO("[CAN] ch%u channel opened, mode=%lu bitrate=%lu bit/s\r\n",
                    (unsigned)channel_id,
                    (unsigned long)hfdcan->Init.Mode,
                    (unsigned long)bitrate_bps);

    return 0;
}

int CanTask_Close(uint8_t channel_id)
{
    FDCAN_HandleTypeDef *hfdcan = ChannelHandle(channel_id);

    if (hfdcan == NULL) { return -1; }

    if (!g_channels[channel_id].started)
    {
        LOG_INFO("[CAN] ch%u close requested, already stopped\r\n", (unsigned)channel_id);
        return 0;
    }

    if (HAL_FDCAN_Stop(hfdcan) != HAL_OK)
    {
        LOG_ERR("[CAN] ch%u ERROR: HAL_FDCAN_Stop failed on close\r\n", (unsigned)channel_id);
        return -1;
    }

    g_channels[channel_id].started = 0;
    LOG_INFO("[CAN] ch%u channel stopped\r\n", (unsigned)channel_id);

    return 0;
}

/* ---------------------------------------------------------------------- */
/* Опрос регистров из ЗАДАЧИ CanTask.                                      */
/* ---------------------------------------------------------------------- */

/* ECR: каждую итерацию. CEL (бит 23..16) сбрасывается ЧТЕНИЕМ ECR,
 * поэтому каждое чтение обязательно суммируем в err_frames. */
static void CanTask_SampleEcr(uint8_t channel_id, FDCAN_HandleTypeDef *hfdcan)
{
    volatile FDCAN_DiagStats_t *st = &can_stats[channel_id];
    uint32_t ecr = hfdcan->Instance->ECR;

    uint32_t tec = (ecr & FDCAN_ECR_TEC_Msk) >> FDCAN_ECR_TEC_Pos;
    uint32_t rec = (ecr & FDCAN_ECR_REC_Msk) >> FDCAN_ECR_REC_Pos;
    uint32_t cel = (ecr & FDCAN_ECR_CEL_Msk) >> FDCAN_ECR_CEL_Pos;

    st->err_frames += cel;
    st->tec = tec;
    st->rec = rec;
    if (tec > st->tec_max) { st->tec_max = tec; }
    if (rec > st->rec_max) { st->rec_max = rec; }
}

/* Медленный опрос, раз в HWSTAT_SAMPLE_PERIOD_MS.
 * ВНИМАНИЕ: чтение PSR сбрасывает поле LEC в 7. Поэтому читаем PSR
 * только здесь (состояние узла) и в HAL_FDCAN_ErrorCallback (LEC). */
static void CanTask_SampleSlow(uint8_t channel_id, FDCAN_HandleTypeDef *hfdcan)
{
    volatile FDCAN_DiagStats_t *st = &can_stats[channel_id];
    uint32_t psr = hfdcan->Instance->PSR;
    uint32_t rxf0s = hfdcan->Instance->RXF0S;
    uint32_t fill = (rxf0s & FDCAN_RXF0S_F0FL_Msk) >> FDCAN_RXF0S_F0FL_Pos;

    if (fill > st->fifo_fill_max) { st->fifo_fill_max = fill; }

    st->bus_off        = (psr & FDCAN_PSR_BO_Msk) ? 1U : 0U;
    st->error_passive  = (psr & FDCAN_PSR_EP_Msk) ? 1U : 0U;
    st->warning_status = (psr & FDCAN_PSR_EW_Msk) ? 1U : 0U;
}

static void CanTask(void *argument)
{
    uint8_t channel_id = (uint8_t)(uintptr_t)argument;
    FDCAN_HandleTypeDef *hfdcan = ChannelHandle(channel_id);
    can_msg_t can_msg;
    FDCAN_TxHeaderTypeDef tx_hdr;
    uint8_t tx_data[8];
    uint32_t last_hw_sample_ms = 0U;
    uint32_t fifo_full_since = 0U;
    uint32_t last_rx_queue_drop_count = 0;

    LOG_INFO("[CAN] ch%u CanTask started\r\n", (unsigned)channel_id);
    LOG_INFO("[CAN] ch%u core_to_can_queue=%p can_to_core_queue=%p\r\n",
                    (unsigned)channel_id,
                    (void*)core_to_can_queues[channel_id],
                    (void*)can_to_core_queues[channel_id]);

    for (;;)
    {
        /* 0. Опрос регистров. ECR -- каждую итерацию (CEL быстро сбрасывается).
         *    PSR/RXF0S -- раз в 100 мс. Только чтение, поведение CAN не меняется. */
        CanTask_SampleEcr(channel_id, hfdcan);
        {
            uint32_t now = osKernelGetTickCount();
            if ((now - last_hw_sample_ms) >= HWSTAT_SAMPLE_PERIOD_MS)
            {
                last_hw_sample_ms = now;
                CanTask_SampleSlow(channel_id, hfdcan);
            }
        }

        /* 1. ПЕРВЫМ ДЕЛОМ проверяем место в TX FIFO. Если нет -- кадр из
         *    core_to_can_queue НЕ забираем (back-pressure, см. шапку). */
        if (HAL_FDCAN_GetTxFifoFreeLevel(hfdcan) == 0U)
        {
            can_stats[channel_id].tx_full++;

            {
                uint32_t now = osKernelGetTickCount();

                if ((fifo_full_since == 0U) || ((now - fifo_full_since) > 500U))
                {
                    if ((can_stats[channel_id].tx_full % 2000U) == 0U)
                    {
                        LOG_DBG("[CAN] ch%u WARNING: TX FIFO full for >500ms "
                                        "(count=%lu) TXFQS=0x%08lX PSR=0x%08lX\r\n",
                                        (unsigned)channel_id,
                                        (unsigned long)can_stats[channel_id].tx_full,
                                        (unsigned long)hfdcan->Instance->TXFQS,
                                        (unsigned long)hfdcan->Instance->PSR);
                    }
                    fifo_full_since = now;
                }
            }

            osDelay(1);
            continue;
        }
        fifo_full_since = 0U;

        /* 2. Место есть. Забираем кадр из core_to_can_queue (не блокируясь). */
        if (osMessageQueueGet(core_to_can_queues[channel_id], &can_msg, NULL, 0) != osOK)
        {
            osDelay(1);
            continue;
        }

        /* 3. Заголовок. */
        memset(&tx_hdr, 0, sizeof(tx_hdr));
        memset(tx_data, 0, sizeof(tx_data));

        if (CanTask_BuildTxHeader(&can_msg.frame, &tx_hdr) != 0)
        {
            LOG_DBG("[CAN] ch%u ERROR: failed to build TX header\r\n", (unsigned)channel_id);
            can_stats[channel_id].tx_drop++;
            EventLog_Add(EVLOG_CAN_TX_DROP, EVLOG_SRC_CHANNEL(channel_id), 1U);
            continue;
        }

        memcpy(tx_data, can_msg.frame.Data, can_msg.frame.Size);

        /* 4. Отправка в TX FIFO (не блокирующая). */
        if (HAL_FDCAN_AddMessageToTxFifoQ(hfdcan, &tx_hdr, tx_data) == HAL_OK)
        {
            can_stats[channel_id].tx_ok++;
        }
        else
        {
            can_stats[channel_id].tx_drop++;
            EventLog_Add(EVLOG_CAN_TX_DROP, EVLOG_SRC_CHANNEL(channel_id), 1U);

            if ((can_stats[channel_id].tx_drop == 1U) ||
                ((can_stats[channel_id].tx_drop % 200U) == 0U))
            {
                uint32_t err = HAL_FDCAN_GetError(hfdcan);
                LOG_DBG("[CAN] ch%u ERROR: AddMessageToTxFifoQ failed (count=%lu) "
                                "err=0x%08lX TXFQS=0x%08lX PSR=0x%08lX\r\n",
                                (unsigned)channel_id,
                                (unsigned long)can_stats[channel_id].tx_drop,
                                (unsigned long)err,
                                (unsigned long)hfdcan->Instance->TXFQS,
                                (unsigned long)hfdcan->Instance->PSR);
            }
            continue;
        }

        /* 5. Кадр в TX FIFO -> начисляем кредит клиенту ("CAN -- мастер"). */
        if (can_msg.slcan_cmd_len != 0U)
        {
            ClientHandler_AddRecvCredit(can_msg.client_id, (uint32_t)can_msg.slcan_cmd_len);
            g_channels[channel_id].tx_credit_granted_bytes += can_msg.slcan_cmd_len;
            g_channels[channel_id].tx_credit_granted_frames++;
        }

        /* 6. Молчаливые потери RX (для лога). */
        if (can_stats[channel_id].rx_queue_drop != last_rx_queue_drop_count)
        {
            last_rx_queue_drop_count = can_stats[channel_id].rx_queue_drop;
            LOG_DBG("[CAN] ch%u ERROR: can_to_core_queue FULL -- RX frame(s) silently "
                            "dropped in ISR, total=%lu\r\n",
                            (unsigned)channel_id,
                            (unsigned long)last_rx_queue_drop_count);
        }
    }
}

void CanTask_Start(uint8_t channel_id)
{
    if (channel_id >= NUM_CHANNELS)
    {
        LOG_ERR("[CAN] ERROR: CanTask_Start invalid channel_id=%u\r\n", (unsigned)channel_id);
        return;
    }

    g_channels[channel_id].hfdcan = (channel_id == 0U) ? &hfdcan1 : &hfdcan2;

    char name[16];
    snprintf(name, sizeof(name), "CanTask%u", (unsigned)channel_id);

    const osThreadAttr_t attr = {
        .name = name,
        .stack_size = 4096,
        .priority = (osPriority_t)osPriorityAboveNormal
    };

    g_channels[channel_id].task_handle =
        osThreadNew(CanTask, (void*)(uintptr_t)channel_id, &attr);

    if (!g_channels[channel_id].task_handle)
    {
        LOG_ERR("[CAN] ch%u ERROR: task create failed\r\n", (unsigned)channel_id);
    }
    else
    {
        LOG_INFO("[CAN] ch%u task created\r\n", (unsigned)channel_id);
    }
}

static int CanTask_FdcanRxToCanFrame(const FDCAN_RxHeaderTypeDef *rx_hdr,
                                     const uint8_t *rx_data,
                                     can_frame_t *out_frame)
{
    if ((rx_hdr == NULL) || (out_frame == NULL)) { return -1; }

    memset(out_frame, 0, sizeof(*out_frame));
    out_frame->Id = rx_hdr->Identifier;
    out_frame->Timestamp = 0U;

    if (rx_hdr->IdType == FDCAN_EXTENDED_ID) { out_frame->Flags |= CAN_FLAG_EXTENDED; }
    if (rx_hdr->RxFrameType == FDCAN_REMOTE_FRAME) { out_frame->Flags |= CAN_FLAG_RTR; }

    switch (rx_hdr->DataLength)
    {
        case FDCAN_DLC_BYTES_0: out_frame->Size = 0; break;
        case FDCAN_DLC_BYTES_1: out_frame->Size = 1; break;
        case FDCAN_DLC_BYTES_2: out_frame->Size = 2; break;
        case FDCAN_DLC_BYTES_3: out_frame->Size = 3; break;
        case FDCAN_DLC_BYTES_4: out_frame->Size = 4; break;
        case FDCAN_DLC_BYTES_5: out_frame->Size = 5; break;
        case FDCAN_DLC_BYTES_6: out_frame->Size = 6; break;
        case FDCAN_DLC_BYTES_7: out_frame->Size = 7; break;
        case FDCAN_DLC_BYTES_8: out_frame->Size = 8; break;
        default: return -1;
    }

    if (((out_frame->Flags & CAN_FLAG_RTR) == 0U) && (rx_data != NULL))
    {
        memcpy(out_frame->Data, rx_data, out_frame->Size);
    }

    return 0;
}

/* ---------------------------------------------------------------------- */
/* Колбэки HAL. Вызываются из HAL_FDCAN_IRQHandler (ISR, LINE0).           */
/* ---------------------------------------------------------------------- */

/* Parse_LEC_Code: разбор 3-битного кода ошибки (LEC или DLEC). */
static void Parse_LEC_Code(uint32_t code, volatile FDCAN_DiagStats_t *st)
{
    switch (code)
    {
        case 1: st->err_stuff++; break; /* Stuff Error */
        case 2: st->err_form++;  break; /* Form Error  */
        case 3: st->err_ack++;   break; /* Ack Error   */
        case 4: st->err_bit1++;  break; /* Bit1: передали 1, на шине 0 */
        case 5: st->err_bit0++;  break; /* Bit0: передали 0, на шине 1 */
        case 6: st->err_crc++;   break; /* CRC Error   */
        default: break;                 /* 0 = нет ошибки, 7 = без изменений */
    }
}

/* IR.PEA / IR.PED / IR.ELO / IR.WDI / IR.ARA -> этот колбэк (маска FDCAN_ERROR_MASK).
 * Вызывается в конце HAL_FDCAN_IRQHandler, только если hfdcan->ErrorCode != 0. */
void HAL_FDCAN_ErrorCallback(FDCAN_HandleTypeDef *hfdcan)
{
    int8_t ch = ChannelIdFromHandle(hfdcan);
    if (ch < 0) { return; }

    volatile FDCAN_DiagStats_t *st = &can_stats[ch];
    uint32_t err = HAL_FDCAN_GetError(hfdcan);

    /* ВАЖНО: HAL не сбрасывает ErrorCode сам. Без этой строки колбэк
     * сработает снова на следующем прерывании FDCAN и посчитает ту же
     * ошибку ещё раз. */
    hfdcan->ErrorCode = HAL_FDCAN_ERROR_NONE;

    if ((err & (HAL_FDCAN_ERROR_PROTOCOL_ARBT | HAL_FDCAN_ERROR_PROTOCOL_DATA)) != 0U)
    {
        /* PSR читаем ОДИН раз: чтение сбрасывает LEC/DLEC в 7. */
        uint32_t psr = hfdcan->Instance->PSR;

        if ((err & HAL_FDCAN_ERROR_PROTOCOL_ARBT) != 0U)
        {
            uint32_t lec = (psr & FDCAN_PSR_LEC_Msk) >> FDCAN_PSR_LEC_Pos;
            st->pea++;
            st->last_lec = lec;
            Parse_LEC_Code(lec, st);
        }

        if ((err & HAL_FDCAN_ERROR_PROTOCOL_DATA) != 0U)
        {
            uint32_t dlec = (psr & FDCAN_PSR_DLEC_Msk) >> FDCAN_PSR_DLEC_Pos;
            st->ped++;
            st->last_lec = dlec;
            Parse_LEC_Code(dlec, st);
        }
    }

    if ((err & HAL_FDCAN_ERROR_LOG_OVERFLOW) != 0U) { st->elo++; }
    if ((err & HAL_FDCAN_ERROR_RAM_WDG) != 0U)      { st->wdi++; }
    if ((err & HAL_FDCAN_ERROR_RESERVED_AREA) != 0U){ st->ara++; }
}

/* IR.BO / IR.EP / IR.EW -> этот колбэк (маска FDCAN_ERROR_STATUS_MASK).
 * Здесь НЕ читаем PSR (иначе сбросится LEC до ErrorCallback). */
void HAL_FDCAN_ErrorStatusCallback(FDCAN_HandleTypeDef *hfdcan, uint32_t ErrorStatusITs)
{
    int8_t ch = ChannelIdFromHandle(hfdcan);
    if (ch < 0) { return; }

    volatile FDCAN_DiagStats_t *st = &can_stats[ch];

    if ((ErrorStatusITs & FDCAN_IT_BUS_OFF) != 0U)        { st->bus_off_count++; }
    if ((ErrorStatusITs & FDCAN_IT_ERROR_PASSIVE) != 0U)  { st->err_passive_count++; }
    if ((ErrorStatusITs & FDCAN_IT_ERROR_WARNING) != 0U)  { st->warn_count++; }
}

/* IR.RF0N (новый кадр) и IR.RF0L (потеря кадра) -> этот колбэк. */
void HAL_FDCAN_RxFifo0Callback(FDCAN_HandleTypeDef *hfdcan, uint32_t RxFifo0ITs)
{
    FDCAN_RxHeaderTypeDef rx_hdr;
    uint8_t rx_data[64];
    can_msg_t can_msg;
    int8_t channel_id;

    if (hfdcan == NULL) { return; }

    channel_id = ChannelIdFromHandle(hfdcan);
    if ((channel_id < 0) || (channel_id >= 2)) { return; }

    volatile FDCAN_DiagStats_t *st = &can_stats[channel_id];

    /* 1. Потеря кадра: FIFO0 был полон, кадр не записан. */
    if ((RxFifo0ITs & FDCAN_IT_RX_FIFO0_MESSAGE_LOST) != 0U)
    {
        st->rx_fifo0_lost++;
    }

    if ((RxFifo0ITs & FDCAN_IT_RX_FIFO0_NEW_MESSAGE) == 0U) { return; }

    st->rx_irq++;

    uint32_t fill_level = (hfdcan->Instance->RXF0S & FDCAN_RXF0S_F0FL_Msk) >> FDCAN_RXF0S_F0FL_Pos;
    if (fill_level > 1U)
    {
        st->rx_fifo_residual++;
    }

    /* 2. Вычитываем ВСЕ кадры из RX FIFO0. */
    while (HAL_FDCAN_GetRxFifoFillLevel(hfdcan, FDCAN_RX_FIFO0) > 0U)
    {
        if (HAL_FDCAN_GetRxMessage(hfdcan, FDCAN_RX_FIFO0, &rx_hdr, rx_data) != HAL_OK)
        {
            break;
        }

        if (CanTask_FdcanRxToCanFrame(&rx_hdr, rx_data, &can_msg.frame) != 0)
        {
            continue;
        }

        if (can_to_core_queues[channel_id] == NULL)
        {
            continue;
        }

        can_msg.client_id = 0;
        can_msg.slcan_cmd_len = 0;

        if (osMessageQueuePut(can_to_core_queues[channel_id], &can_msg, 0, 0) == osOK)
        {
            st->rx_ok++;
        }
        else
        {
            st->rx_queue_drop++;
            EventLog_Add(EVLOG_CAN_RX_DROP, EVLOG_SRC_CHANNEL(channel_id), 1U);
        }
    }
}

/* Не используются (RF1L и TEFL: FIFO1 не используется, TX events выключены).
 * Оставлены, чтобы HAL имел куда звать и счётчики существовали. */
void HAL_FDCAN_RxFifo1Callback(FDCAN_HandleTypeDef *hfdcan, uint32_t RxFifo1ITs)
{
    int8_t ch = ChannelIdFromHandle(hfdcan);
    if (ch < 0) { return; }
    if ((RxFifo1ITs & FDCAN_IT_RX_FIFO1_MESSAGE_LOST) != 0U) {
        can_stats[ch].rx_fifo1_lost++;
    }
}

void HAL_FDCAN_TxEventFifoCallback(FDCAN_HandleTypeDef *hfdcan, uint32_t TxEventFifoITs)
{
    int8_t ch = ChannelIdFromHandle(hfdcan);
    if (ch < 0) { return; }
    if ((TxEventFifoITs & FDCAN_IT_TX_EVT_FIFO_ELT_LOST) != 0U) {
        can_stats[ch].tx_event_lost++;
    }
}

/* ---------------------------------------------------------------------- */
/* Вывод для сетевого ответа на "?" (вызывается из stat_server).           */
/* ---------------------------------------------------------------------- */

/* Строка заканчивается на "\r\n". Возвращает длину (0 -- если не влезла в
 * buf). STAT_LINE_MAX должен быть не меньше ~640 байт. */
int CanTask_FormatStats(uint8_t channel_id, char *buf, size_t size)
{
    volatile FDCAN_DiagStats_t *st;
    const char *state_str;
    int n;

    if ((buf == NULL) || (size == 0U) || (channel_id >= 2U)) { return 0; }
    st = &can_stats[channel_id];

    if (st->bus_off != 0U) {
        state_str = "BUS_OFF";
    } else if (st->error_passive != 0U) {
        state_str = "PASSIVE";
    } else if (st->warning_status != 0U) {
        state_str = "WARNING";
    } else {
        state_str = "ACTIVE";
    }

    n = snprintf(buf, size,
                 "CH%u state=%s tec=%lu rec=%lu tec_max=%lu rec_max=%lu err_frames=%lu last_lec=%lu "
                 "rx_ok=%lu rx_q_drop=%lu rx_irq=%lu rx_resid=%lu fifo_fill_max=%lu "
                 "fifo0_lost=%lu fifo1_lost=%lu "
                 "tx_ok=%lu tx_drop=%lu tx_full=%lu tx_evt_lost=%lu "
                 "pea=%lu ped=%lu elo=%lu wdi=%lu ara=%lu "
                 "err_stuff=%lu err_form=%lu err_ack=%lu err_bit1=%lu err_bit0=%lu err_crc=%lu "
                 "warn_cnt=%lu passive_cnt=%lu bus_off_cnt=%lu\r\n",
                 (unsigned)channel_id,
                 state_str,
                 (unsigned long)st->tec,
                 (unsigned long)st->rec,
                 (unsigned long)st->tec_max,
                 (unsigned long)st->rec_max,
                 (unsigned long)st->err_frames,
                 (unsigned long)st->last_lec,
                 (unsigned long)st->rx_ok,
                 (unsigned long)st->rx_queue_drop,
                 (unsigned long)st->rx_irq,
                 (unsigned long)st->rx_fifo_residual,
                 (unsigned long)st->fifo_fill_max,
                 (unsigned long)st->rx_fifo0_lost,
                 (unsigned long)st->rx_fifo1_lost,
                 (unsigned long)st->tx_ok,
                 (unsigned long)st->tx_drop,
                 (unsigned long)st->tx_full,
                 (unsigned long)st->tx_event_lost,
                 (unsigned long)st->pea,
                 (unsigned long)st->ped,
                 (unsigned long)st->elo,
                 (unsigned long)st->wdi,
                 (unsigned long)st->ara,
                 (unsigned long)st->err_stuff,
                 (unsigned long)st->err_form,
                 (unsigned long)st->err_ack,
                 (unsigned long)st->err_bit1,
                 (unsigned long)st->err_bit0,
                 (unsigned long)st->err_crc,
                 (unsigned long)st->warn_count,
                 (unsigned long)st->err_passive_count,
                 (unsigned long)st->bus_off_count);

    if ((n < 0) || ((size_t)n >= size)) { return 0; }
    return n;
}

/* Пишет статистику канала прямо в buf (STAT_BIN_SIZE байт, выровнен по 4) */
void CanTask_PackStats(uint8_t channel_id, uint8_t *buf)
{
    volatile FDCAN_DiagStats_t *st = &can_stats[channel_id];
    uint32_t *w = (uint32_t *)&buf[8];

    buf[0] = 'S';  buf[1] = 'T';  buf[2] = STAT_BIN_VERSION;
    buf[3] = channel_id;  buf[4] = STAT_BIN_FIELDS;
    buf[5] = 0;  buf[6] = 0;  buf[7] = 0;

    w[0]  = st->tec;             w[1]  = st->rec;
    w[2]  = st->tec_max;         w[3]  = st->rec_max;
    w[4]  = st->err_frames;      w[5]  = st->last_lec;
    w[6]  = st->rx_ok;           w[7]  = st->rx_queue_drop;
    w[8]  = st->rx_irq;          w[9]  = st->rx_fifo_residual;
    w[10] = st->fifo_fill_max;   w[11] = st->rx_fifo0_lost;
    w[12] = st->rx_fifo1_lost;   w[13] = st->tx_ok;
    w[14] = st->tx_drop;         w[15] = st->tx_full;
    w[16] = st->tx_event_lost;   w[17] = st->pea;
    w[18] = st->ped;             w[19] = st->elo;
    w[20] = st->wdi;             w[21] = st->ara;
    w[22] = st->err_stuff;       w[23] = st->err_form;
    w[24] = st->err_ack;         w[25] = st->err_bit1;
    w[26] = st->err_bit0;        w[27] = st->err_crc;
    w[28] = st->warn_count;      w[29] = st->err_passive_count;
    w[30] = st->bus_off_count;   w[31] = st->bus_off;
    w[32] = st->error_passive;   w[33] = st->warning_status;
}
