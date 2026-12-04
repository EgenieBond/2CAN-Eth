# 2CAN-Eth

## Ветки
- **main** - стабильная версия
- **Fixing** - ветка для исправлений и тестирования всего проекта (промежуточные версии)
- **fix_ethernet_rst** - ветка для проверки, почему соединение разрывается при тесте только Eth
- **was-stable-4-hours** - ветка с проектом, который работает без ошибок 4 часа
- **was-stable-4-hours-v2** - ветка с проектом, который работает без ошибок 4 часа, с обновлениями

## Последняя версия (04.12)
- перешли на HAL 1.13
- с Ethernet все проверки завершены
- в процессе проверки стабильности части с can

## Доп. файлы проекта
- canable_load_raw.py - тест для проверки с canable

## Используемые версии
- плата STM32 NUCLEO H723ZG
- STM32CubeIDE Version: 1.17.0
- LWIP.Version=v2.1.2_Cube
- LWIP0.BSP.component=LAN8742
- Mcu.CPN=STM32H723ZGT6
- Mcu.IP0=CORTEX_M7
- MxCube.Version=6.13.0
- ProjectManager.FirmwarePackage=STM32Cube FW_H7 V1.13.0