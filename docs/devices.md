# Поддерживаемые устройства

Интеграция поддерживает **28 категорий Sber**: 27 типов устройств с автоматическим маппингом между доменами Home Assistant и категориями Sber Smart Home, плюс виртуальный hub (корневое устройство, создаётся автоматически).

## Таблица соответствий

| Домен HA | Device class | Категория Sber | Класс | Возможности | Роли связывания |
|----------|-------------|----------------|-------|-------------|-----------------|
| `light` | -- | light | LightEntity | Вкл/выкл, яркость, цвет (HSV), цветовая температура | -- |
| `light` | -- (LED) | led_strip | LedStripEntity | LED-лента с цветом/яркостью | -- |
| `switch` | -- | relay | RelayEntity | Вкл/выкл | -- |
| `switch` | `outlet` | socket | SocketEntity | Вкл/выкл (иконка розетки в Сбер) | -- |
| `script` | -- | relay | RelayEntity | Запуск скрипта | -- |
| `button` | -- | relay | RelayEntity | Нажатие кнопки | -- |
| `cover` | -- | curtain | CurtainEntity | Открыть/закрыть/стоп, позиция 0-100% | -- |
| `cover` | `blind` / `shade` | window_blind | WindowBlindEntity | Открыть/закрыть/стоп, позиция 0-100% | -- |
| `climate` | -- | hvac_ac | ClimateEntity | Вкл/выкл, температура, вентилятор, качание, режим HVAC | temperature |
| `climate` | `radiator` | hvac_radiator | HvacRadiatorEntity | Вкл/выкл, текущая и целевая температура | temperature |
| `climate` | `heater` | hvac_heater | HvacHeaterEntity | Обогреватель, настройка температуры | temperature |
| `climate` | `underfloor` / `underfloor_heating` | hvac_underfloor_heating | HvacUnderfloorEntity | Тёплый пол, настройка температуры | temperature |
| `sensor` | `temperature` | sensor_temp | SensorTempEntity | Показания температуры (точность 0.1 C) | battery, signal_strength, humidity |
| `sensor` | `humidity` | sensor_humidity | HumiditySensorEntity | Показания влажности (0-100%) | battery, signal_strength, temperature |
| `binary_sensor` | `motion` / `occupancy` / `presence` | sensor_pir | MotionSensorEntity | Обнаружение движения | battery, signal_strength |
| `binary_sensor` | `door` / `window` | sensor_door | DoorSensorEntity | Состояние открыто/закрыто | battery, signal_strength |
| `binary_sensor` | `moisture` | sensor_water_leak | WaterLeakSensorEntity | Обнаружение протечки | battery, signal_strength |
| `binary_sensor` | `smoke` | sensor_smoke | SmokeSensorEntity | Датчик дыма | battery, signal_strength |
| `binary_sensor` | `gas` | sensor_gas | GasSensorEntity | Датчик утечки газа | battery, signal_strength |
| `input_boolean` | -- | scenario_button | ScenarioButtonEntity | Клик / двойной клик | -- |
| `event` | `button`, `doorbell`, без класса | scenario_button | ScenarioButtonEntity | Клик / двойной клик / долгое нажатие | -- |
| `valve` | -- | valve | ValveEntity | Открыть/закрыть вентиль | -- |
| `humidifier` | -- | hvac_humidifier | HumidifierEntity | Вкл/выкл, влажность, режим работы | humidity |
| `fan` | -- | hvac_fan | HvacFanEntity | Вентилятор | -- |
| `fan` | `air_purifier` | hvac_air_purifier | HvacAirPurifierEntity | Очиститель воздуха | -- |
| `water_heater` | -- | hvac_boiler | HvacBoilerEntity | Бойлер/водонагреватель | -- |
| `water_heater` | `kettle` | kettle | KettleEntity | Умный чайник | -- |
| `media_player` | -- | tv | TvEntity | Телевизор | -- |
| `vacuum` | -- | vacuum_cleaner | VacuumCleanerEntity | Робот-пылесос | -- |
| -- | -- (override only) | intercom | IntercomEntity | Домофон | -- |
| -- | -- (автоматически) | hub | -- | Виртуальный хаб (корневое устройство) | -- |

## Освещение (light)

**Категория Sber**: `light`

Поддерживаемые возможности:

- **on_off** -- включение/выключение
- **light_brightness** -- яркость (0-100%)
- **light_colour** -- цвет в формате HSV (Hue, Saturation, Value)
- **light_colour_temp** -- цветовая температура

При получении команды от Sber интеграция вызывает `light.turn_on` / `light.turn_off` с соответствующими параметрами. Конвертация цвета между форматами HA и Sber выполняется автоматически.

## Переключатели (switch, script, button)

**Категория Sber**: `relay`

Простые устройства вкл/выкл. Скрипты и кнопки также маппятся как relay, но с соответствующими HA-сервисами (`script.turn_on`, `button.press`).

## Розетки (switch с device_class=outlet)

**Категория Sber**: `socket`

Аналогичны relay, но в приложении Сбер отображаются с иконкой розетки. Автоматически определяются по `device_class: outlet` у switch-сущности.

## Шторы и жалюзи (cover)

**Категории Sber**: `curtain` / `window_blind`

Поддерживаемые возможности:

- **open_state** -- состояние открыто/закрыто
- **curtain_position** -- позиция (0-100%)

Тип определяется по `device_class`: жалюзи (`blind`, `shade`) маппятся как `window_blind`, остальные -- как `curtain`.

## Климат (climate)

**Термоголовки и отопление.** Если у сущности `climate` нет `device_class`, в мастере можно
выбрать **Radiator**, **Heater** или **Underfloor heating**. Для уже добавленной термоголовки
смените категорию на `hvac_radiator` в настройках сущности. После смены проверьте комнату
и сценарии в Салюте.

В режиме **Auto** мост распознаёт термоголовку по обозначению TRV или Radiator Valve в модели
и поддержке отопления без охлаждения. При неоднозначных данных остаётся **Air conditioner**.

<a id="half-degree"></a>

**Шаг 0,5 °C.** Если от Сбера приходит команда на 21,5 °C и термоголовка поддерживает это
значение, мост передаёт в HA ровно 21,5 °C. В обратную сторону мост сообщает ближайшее
допустимое целое значение по [спецификации Сбера](https://developers.sber.ru/docs/ru/smarthome/c2c/hvac_temp_set).
Поэтому показание в Салюте может отличаться от цели в HA.

Для SONOFF TRV-ZBT с диапазоном 5–30 °C и шагом 0,5 °C мост публикует диапазон 5–30 °C
с целым шагом 1 °C. Если после нажатия «+» значение вернулось обратно, сравните
входящее сообщение `commands` в журнале MQTT на вкладке **Инструменты** с атрибутом
`temperature` термоголовки в HA. Если в `hvac_temp_set` пришло целое число или команды
нет, мост не может определить, что Вы нажали кнопку на полградуса.

**Две команды для точной регулировки.** В этом варианте Салют запускает сценарий,
а HA меняет цель по текущим данным термоголовки.

1. В HA откройте **Настройки → Автоматизации и сцены → Сценарии**. Создайте сценарий
   «Теплее» и вставьте [пример YAML](examples/half-degree.yaml) в редактор YAML.
   Замените `climate.bedroom` на свою сущность.
2. Создайте копию «Холоднее» и замените `delta: 0.5` на `delta: -0.5`.
3. Добавьте оба сценария в мост как **Relay**. Включение нужного реле меняет цель
   на 0,5 °C. Перед следующим нажатием дождитесь обновления `temperature` в HA.

Пример рассчитан на термоголовку в °C с шагом 0,5, режимом `heat` или `auto`
и одной целевой температурой. Он пропускает команду, если нет необходимых данных
или результат выходит за пределы `min_temp` и `max_temp`.

### Кондиционер (hvac_ac)

- **on_off** -- включение/выключение
- **temperature** -- целевая температура
- **fan_speed** -- скорость вентилятора (turbo, high, medium, low, quiet, auto)
- **hvac_swing** -- качание (on/off)
- **hvac_work_mode** -- режим работы: cooling, heating, ventilation, dehumidification, auto

**Роли связывания**: `temperature` — внешний датчик температуры может быть привязан для передачи фактической температуры в помещении.

### Радиатор (hvac_radiator)

- **on_off** -- включение/выключение
- **temperature** — фактическая температура
- **hvac_temp_set** — целевая температура

Для радиатора, обогревателя и тёплого пола мост использует границы и шаг HA в пределах 5–50 °C.
Например, при диапазоне 5–30 °C и шаге 2 °C доступны 5, 7, 9 и далее до 29 °C.
Если в диапазоне нет двух доступных целых значений, мост сохраняет управление питанием
и пропускает настройку температуры.

## Датчики

### Датчик температуры (sensor с device_class=temperature)

**Категория Sber**: `sensor_temp`

Передаёт показания температуры с точностью до 0.1 C (значение умножается на 10 для протокола Sber).

**Роли связывания**: `battery`, `signal_strength`, `humidity` — уровень заряда батареи, уровень сигнала и показания влажности могут быть привязаны к этому устройству через Entity Linking.

### Датчик влажности (sensor с device_class=humidity)

**Категория Sber**: `sensor_humidity`

Передаёт показания влажности в процентах (0-100%). Целочисленное значение.

**Роли связывания**: `battery`, `signal_strength`, `temperature` — уровень заряда, уровень сигнала и показания температуры могут быть привязаны к этому устройству через Entity Linking.

### Датчик движения (binary_sensor с device_class=motion/occupancy/presence)

**Категория Sber**: `sensor_pir`

Передаёт boolean-значение: движение обнаружено / не обнаружено. Поддерживает device_class: `motion`, `occupancy`, `presence`.

**Роли связывания**: `battery`, `signal_strength`.

### Датчик двери/окна (binary_sensor с device_class=door/window)

**Категория Sber**: `sensor_door`

Передаёт состояние: открыто / закрыто.

**Роли связывания**: `battery`, `signal_strength`.

### Датчик протечки (binary_sensor с device_class=moisture)

**Категория Sber**: `sensor_water_leak`

Передаёт boolean-значение: протечка обнаружена / не обнаружена.

**Роли связывания**: `battery`, `signal_strength`.

## Сценарная кнопка (input_boolean, event)

**Категория Sber**: `scenario_button`

Нажатие сценарной кнопки запускает сценарий в приложении Сбера. Источником
нажатий может быть:

- **`input_boolean`** — включение считается кликом, выключение двойным кликом.
- **`event`** — кнопки и пульты Zigbee из Zigbee2MQTT и ZHA. Подходят сущности
  с классом `button`, `doorbell` или без класса; `motion` — это датчик, а не
  кнопка, и сюда не попадает. Тип события переводится по названию:

  | `event_type` содержит | В Сбер уходит |
  |---|---|
  | `hold`, `long` | долгое нажатие (`long_press`) |
  | `double` | двойной клик (`double_click`) |
  | `single`, `click`, `short`, `press`, `toggle` | клик (`click`) |
  | `release`, `triple`, `quadruple`, `many` и остальное | ничего — у Сбера нет такого значения |

  Примеры: `single`, `double`, `hold` из Zigbee2MQTT; `remote_button_short_press`
  из ZHA. Пульт с несколькими кнопками, у которого одна сущность `event` на все
  кнопки, отображается в Сбере одной кнопкой.

В Сбер уходит только новое нажатие. При запуске Home Assistant, переподключении
к Сберу и запросе статуса мост сообщает лишь, что кнопка на связи, — прошлое
нажатие не повторяется, и сценарий сам не срабатывает. Повторное одинаковое
нажатие (два клика подряд) передаётся как два нажатия.

## Вентиль (valve)

**Категория Sber**: `valve`

Простое устройство вкл/выкл для управления вентилями (запорная арматура).

## Увлажнитель (humidifier)

**Категория Sber**: `hvac_humidifier`

Поддерживаемые возможности:

- **on_off** -- включение/выключение
- **humidity** -- целевая влажность (0-100%)
- **hvac_air_flow_power** -- мощность потока воздуха (режим работы из доступных режимов HA-сущности)

**Роли связывания**: `humidity` — внешний датчик влажности может быть привязан для передачи фактического уровня влажности в помещении.

## Связывание entity (Entity Linking)

Entity Linking позволяет объединить несколько HA-сущностей в одно устройство Sber. Это решает проблему, когда одно физическое устройство (например, Zigbee-датчик) создаёт несколько entity в HA: основную (leak, motion, temperature) и вспомогательные (battery, signal).

### Принцип работы

Привязанные entity не публикуются как отдельные устройства Sber. Вместо этого их данные включаются в состояние основного устройства при каждой публикации. При изменении состояния привязанной entity немедленно выполняется повторная публикация основного устройства.

Привязанные entity скрываются из списка доступных entity в панели управления — ими управляет основное устройство.

### Хранение конфигурации

Связи хранятся в `config_entry.options` под ключом `entity_links`:

```
{
  "binary_sensor.water_leak": {
    "battery": "sensor.water_leak_battery",
    "signal_strength": "sensor.water_leak_signal"
  }
}
```

### Автоопределение в мастере

При добавлении нового устройства через мастер интеграция автоматически ищет entity с тем же `device_id` в HA и предлагает совместимые для привязки. Несовместимые entity отображаются серым с пояснением "(not supported)".

### Поддерживаемые роли по категории

| Категория Sber | Доступные роли связывания |
|----------------|--------------------------|
| sensor_water_leak | battery, battery_low, signal_strength |
| sensor_pir | battery, battery_low, signal_strength |
| sensor_door | battery, battery_low, signal_strength |
| sensor_temp | battery, battery_low, signal_strength, humidity |
| sensor_humidity | battery, battery_low, signal_strength, temperature |
| hvac_ac | temperature |
| hvac_humidifier | humidity |

### Hub (корневое устройство)

Hub создаётся автоматически и не требует настройки. Он является корневым устройством в иерархии Sber и отвечает за идентификацию интеграции в облаке. Все экспортируемые устройства логически подчинены hub через поле `parent_id` в протоколе Sber.

## Статус тестирования на реальном оборудовании

!!! info "Данные из продакшен-инсталляции"
    Таблица отражает реальный опыт работы с Sber cloud. Устройства помечены статусом тестирования на физическом оборудовании.

### Протестировано на реальном оборудовании

| Категория Sber | Кол-во | Платформы HA | Примечания |
|----------------|:------:|-------------|------------|
| `light` | 15 | Zigbee (MQTT), ESPHome, switch_as_x | Яркость, цветовая температура, RGB (ESPHome). Все режимы проверены с Sber |
| `hvac_ac` | 2 | SmartIR | Кондиционеры: режимы, температура, вентилятор |
| `curtain` | 1 | Zigbee (MQTT) | Мотор штор: позиция 0-100%, open/close/stop |
| `valve` | 2 | switch_as_x | Моторизованные краны: ввод горячей/холодной воды |
| `hvac_fan` | 3 | switch_as_x | Вытяжная вентиляция: кухня, ванная, туалет |
| `sensor_pir` | 3 | Zigbee (MQTT) | Датчики движения/присутствия: Aqara, Tuya |
| `sensor_temp` | 3 | Zigbee (MQTT) | Датчики температуры + линковка humidity и battery |
| `sensor_water_leak` | 4 | Zigbee (MQTT) | Датчики протечки: Aqara, Tuya. С battery linking |
| `hvac_humidifier` | 1 | xiaomi_miio | Увлажнитель Xiaomi: режимы, влажность, humidity linking |
| `tv` | 4 | yandex_station, cast | Яндекс Станции + Haier Android TV (cast) |
| `scenario_button` | 1 | input_boolean | Эмуляция присутствия: click/double_click |
| `hub` | 1 | (автоматически) | Корневое устройство, parent_id для всех |

### Не тестировалось (нет оборудования)

!!! warning "Требуется помощь сообщества"
    Если у вас есть эти устройства и вы используете Sber Smart Home — помогите протестировать! Создайте issue с результатами.

| Категория Sber | Что нужно проверить | Приоритет |
|----------------|--------------------:|:---------:|
| `relay` | Zigbee/Wi-Fi реле (отдельное устройство, не switch_as_x) | Высокий |
| `socket` | Умная розетка с мониторингом энергии (power/voltage/current) | Высокий |
| `sensor_door` | Датчик открытия двери/окна: doorcontact_state (BOOL) | Высокий |
| `sensor_smoke` | Датчик дыма: smoke_state, alarm_mute | Средний |
| `sensor_gas` | Датчик утечки газа: gas_leak_state, alarm_mute | Средний |
| `hvac_radiator` | Термоголовка/терморегулятор на радиатор (Zigbee/Z-Wave) | Средний |
| `hvac_heater` | Электрический обогреватель с контролем температуры | Средний |
| `hvac_boiler` | Водонагреватель/бойлер | Средний |
| `hvac_underfloor_heating` | Контроллер тёплого пола | Средний |
| `hvac_air_purifier` | Очиститель воздуха с режимами и ионизацией | Средний |
| `kettle` | Умный чайник с контролем температуры | Низкий |
| `vacuum_cleaner` | Робот-пылесос с программами уборки | Низкий |
| `gate` | Ворота/гараж: open/close/stop | Низкий |
| `window_blind` | Жалюзи/рулонные шторы с позицией и tilt | Низкий |
| `led_strip` | Светодиодная лента (отдельно от обычного light) | Низкий |
| `intercom` | Домофон: входящий вызов, открытие замка | Низкий |
