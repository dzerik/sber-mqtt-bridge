"""Словарь функций, расшифровка ошибок и их отображение в статусе моста."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from _ws_dispatch import dispatch

from custom_components.sber_mqtt_bridge._generated.feature_labels import (
    FEATURE_ENUM_LABELS,
    FEATURE_TITLES_RU,
)
from custom_components.sber_mqtt_bridge.message_logger import MessageLogger, last_error_moment, parse_sber_error
from custom_components.sber_mqtt_bridge.websocket_api.reference import LABEL_LANGUAGE, ws_feature_labels
from custom_components.sber_mqtt_bridge.websocket_api.status import ws_get_status

_STATUS_MODULE = "custom_components.sber_mqtt_bridge.websocket_api.status"
"""Модуль, в котором патчатся ``get_bridge`` / ``get_config_entry``."""


class TestVocabularyCommand:
    """``sber_mqtt_bridge/feature_labels`` — источник имён для панели."""

    @pytest.mark.asyncio
    async def test_command_returns_the_generated_tables_verbatim(self) -> None:
        """Отдаются ровно сгенерированные таблицы, без пересборки по дороге.

        Что сломается у пользователя, если тест упадёт: панель подпишет
        функцию словами, которых нет в документации Sber, — а значит и в
        приложении Салют; сверить одно с другим станет невозможно.
        """
        hass = MagicMock()
        connection = MagicMock()

        await dispatch(ws_feature_labels, hass, connection, {"id": 1})

        payload = connection.send_result.call_args[0][1]
        assert payload["titles"] == FEATURE_TITLES_RU
        assert payload["enum_labels"] == FEATURE_ENUM_LABELS
        assert payload["language"] == LABEL_LANGUAGE

    @pytest.mark.asyncio
    async def test_command_works_without_a_bridge(self) -> None:
        """Словарь отдаётся и когда моста нет.

        Что сломается у пользователя, если тест упадёт: вкладка проверки
        схемы читается именно тогда, когда связь с облаком не работает.
        Если словарь придёт только вместе с живым мостом, замечания в
        этот момент останутся подписаны идентификаторами.
        """
        hass = MagicMock()
        hass.config_entries.async_loaded_entries = MagicMock(return_value=[])
        connection = MagicMock()

        await dispatch(ws_feature_labels, hass, connection, {"id": 1})

        assert not connection.send_error.called
        assert connection.send_result.call_args[0][1]["titles"]


class TestErrorPacketIsDecoded:
    """Бэкенд достаёт код из пакета, панель его показывает."""

    def test_error_packet_yields_code_message_and_device(self) -> None:
        """Из документированного пакета берутся все три поля.

        Что сломается у пользователя, если тест упадёт: рядом с числом
        не окажется ни текста ошибки, ни устройства, из-за которого она
        пришла.
        """
        parsed = parse_sber_error('{"code": 400, "message": "bad value", "id": "light.kitchen"}')

        assert parsed == {"code": 400, "message": "bad value", "device_id": "light.kitchen"}

    def test_truncated_payload_still_yields_the_code(self) -> None:
        """Обрезанный JSON отдаёт хотя бы код.

        ``SberBridge`` хранит последнюю ошибку обрезанной до 500
        символов, так что длинный ``details`` оставляет от пакета
        огрызок.

        Что сломается у пользователя, если тест упадёт: самая полезная
        часть длинной ошибки — её код — потеряется именно на длинных
        ошибках.
        """
        parsed = parse_sber_error('{"code": 503, "message": "service unavai')

        assert parsed is not None
        assert parsed["code"] == 503

    @pytest.mark.parametrize(
        "payload",
        ["", "   not json at all", "[1, 2, 3]", '"just a string"'],
    )
    def test_a_non_error_payload_is_reported_as_such(self, payload: str) -> None:
        """Мусор не превращается в ошибку с выдуманным кодом.

        Что сломается у пользователя, если тест упадёт: в журнале
        появится красная строка про несуществующий код.
        """
        assert parse_sber_error(payload) is None

    def test_a_boolean_is_not_mistaken_for_a_code(self) -> None:
        """``true`` — не код 1.

        В Python ``bool`` наследует ``int``, и наивная проверка
        пропустила бы ``{"code": true}`` как код ``1``.

        Что сломается у пользователя, если тест упадёт: панель покажет
        расшифровку кода, которого в пакете не было.
        """
        parsed = parse_sber_error('{"code": true, "message": "x"}')

        assert parsed is not None
        assert parsed["code"] is None

    def test_only_the_errors_topic_is_decoded(self) -> None:
        """Разбирается пакет с ``down/errors``, остальные — нет.

        Что сломается у пользователя, если тест упадёт: каждое
        опубликованное состояние будет зря разбираться как JSON, а
        полезная нагрузка команды со словом ``code`` внутри нарисуется
        в журнале красной строкой про ошибку.
        """
        logger = MessageLogger(maxlen=10)

        logger.log("in", "sbdev/user/down/errors", '{"code": 403, "message": "no"}')
        logger.log("in", "sbdev/user/down/commands", '{"code": 403}')

        error_entry, command_entry = logger.entries
        assert error_entry["sber_error"]["code"] == 403
        assert "sber_error" not in command_entry

    def test_log_entry_survives_an_unparseable_error(self) -> None:
        """Нечитаемая ошибка всё равно попадает в журнал.

        Что сломается у пользователя, если тест упадёт: пакет, который
        не удалось разобрать, исчезнет из журнала целиком — а это ровно
        тот пакет, ради которого журнал и открывают.
        """
        logger = MessageLogger(maxlen=10)

        logger.log("in", "sbdev/user/down/errors", "<binary garbage>")

        (entry,) = logger.entries
        assert entry["payload"] == "<binary garbage>"
        assert "sber_error" not in entry


class TestStatusCarriesTheLastError:
    """Статус несёт разобранную последнюю ошибку, а не только счётчик."""

    async def _status(self, stats: dict[str, Any], messages: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Вызвать ``ws_get_status`` с подставленной статистикой.

        Args:
            stats: Значение ``bridge.stats``.
            messages: Значение ``bridge.message_log`` — журнал пакетов,
                по которому датируется последняя ошибка.

        Returns:
            Тело ответа команды.
        """
        hass = MagicMock()
        hass.config.location_name = "Home"
        connection = MagicMock()
        bridge = MagicMock()
        bridge.stats = stats
        bridge.message_log = [] if messages is None else messages
        bridge.unacknowledged_entities = []
        bridge.is_connected = True
        bridge.connection_phase = "connected"
        bridge.entities_count = 0
        bridge.enabled_entity_ids = []
        entry = MagicMock()
        entry.options = {}

        with (
            patch(f"{_STATUS_MODULE}.get_config_entry", return_value=entry),
            patch(f"{_STATUS_MODULE}.get_bridge", return_value=bridge),
        ):
            await dispatch(ws_get_status, hass, connection, {"id": 1})
        return connection.send_result.call_args[0][1]

    @pytest.mark.asyncio
    async def test_last_error_is_decoded_for_the_panel(self) -> None:
        """Код последней ошибки доезжает до панели разобранным.

        Что сломается у пользователя, если тест упадёт: панель снова
        покажет только «Ошибок от Сбера: 3», и неверный пароль (403)
        будет неотличим от недоступного облака (503).
        """
        result = await self._status({"errors_from_sber": 3, "last_error_detail": '{"code": 403, "message": "denied"}'})

        assert result["last_error"]["code"] == 403
        assert result["last_error"]["message"] == "denied"
        assert result["last_error"]["device_id"] == ""

    @pytest.mark.asyncio
    async def test_no_error_means_no_block(self) -> None:
        """Пока ошибок не было, показывать нечего.

        Что сломается у пользователя, если тест упадёт: на здоровом
        мосту появится пустая красная плитка.
        """
        result = await self._status({"errors_from_sber": 0, "last_error_detail": ""})

        assert result["last_error"] is None

    @pytest.mark.asyncio
    async def test_the_error_arrives_dated(self) -> None:
        """Вместе с кодом уезжает момент, когда ошибка пришла.

        Что сломается у пользователя, если тест упадёт: плитка снова
        станет вневременной, и «сейчас сломано» будет не отличить от
        «сломалось один раз при старте».
        """
        result = await self._status(
            {"errors_from_sber": 1, "last_error_detail": '{"code": 403, "message": "denied"}'},
            [{"time": 1000.0, "direction": "in", "topic": "sbdev/u/down/errors", "payload": "{}"}],
        )

        assert result["last_error"]["at"] == 1000.0
        assert result["last_error"]["superseded"] is False

    @pytest.mark.asyncio
    async def test_a_later_answer_from_sber_marks_the_error_as_history(self) -> None:
        """Ответ Сбера после ошибки помечает её как пережитую.

        ``last_error_detail`` не очищается ни при переподключении, ни при
        удачной публикации: пользователь исправил пароль, мост работает —
        а красная плитка «403, ошибка проверки токена» висит до
        перезапуска Home Assistant.

        Что сломается у пользователя, если тест упадёт: панель снова
        будет пугать давно исправленной ошибкой.
        """
        result = await self._status(
            {"errors_from_sber": 1, "last_error_detail": '{"code": 403, "message": "denied"}'},
            [
                {"time": 1000.0, "direction": "in", "topic": "sbdev/u/down/errors", "payload": "{}"},
                {"time": 1001.0, "direction": "out", "topic": "sbdev/u/up/status", "payload": "{}"},
                {"time": 1002.0, "direction": "in", "topic": "sbdev/u/down/status_request", "payload": "{}"},
            ],
        )

        assert result["last_error"]["superseded"] is True

    @pytest.mark.asyncio
    async def test_an_error_older_than_the_log_is_not_dated_by_guesswork(self) -> None:
        """Ошибку, которой нет в журнале, не датируют наугад.

        Кольцевой буфер ограничен, и пользователь может очистить его
        кнопкой.

        Что сломается у пользователя, если тест упадёт: рядом со старой
        ошибкой встанет сегодняшнее время, и человек пойдёт искать
        поломку, которой сейчас нет.
        """
        result = await self._status({"errors_from_sber": 1, "last_error_detail": '{"code": 503, "message": "later"}'})

        assert result["last_error"]["at"] is None
        assert result["last_error"]["superseded"] is False


class TestLastErrorMoment:
    """``last_error_moment`` читает журнал так же, как его пишет мост."""

    def test_the_latest_error_wins(self) -> None:
        """Датируется последняя ошибка, а не первая.

        Что сломается у пользователя, если тест упадёт: панель подпишет
        свежую ошибку временем давней.
        """
        moment = last_error_moment(
            [
                {"time": 1.0, "direction": "in", "topic": "sbdev/u/down/errors"},
                {"time": 2.0, "direction": "in", "topic": "sbdev/u/down/errors"},
            ]
        )

        assert moment == {"at": 2.0, "superseded": False}

    def test_an_unparseable_error_packet_is_still_dated(self) -> None:
        """Нечитаемый пакет ошибки тоже датируется.

        Он одинаково увеличивает счётчик и переписывает
        ``last_error_detail``, поэтому определять ошибку по разобранному
        полю нельзя — только по топику.

        Что сломается у пользователя, если тест упадёт: самая непонятная
        ошибка останется единственной без времени.
        """
        moment = last_error_moment([{"time": 5.0, "direction": "in", "topic": "sbdev/u/down/errors"}])

        assert moment["at"] == 5.0

    def test_our_own_publishes_do_not_count_as_an_answer(self) -> None:
        """Наши публикации после ошибки — не признак выздоровления.

        Мост публикует состояния независимо от того, принимает их облако
        или молча отбрасывает.

        Что сломается у пользователя, если тест упадёт: плитка потускнеет
        сразу после первой же публикации, то есть всегда.
        """
        moment = last_error_moment(
            [
                {"time": 1.0, "direction": "in", "topic": "sbdev/u/down/errors"},
                {"time": 2.0, "direction": "out", "topic": "sbdev/u/up/config"},
            ]
        )

        assert moment["superseded"] is False

    def test_a_later_error_does_not_supersede_itself(self) -> None:
        """Следующая ошибка не считается ответом облака.

        Что сломается у пользователя, если тест упадёт: непрерывный поток
        ошибок будет выглядеть как выздоровление.
        """
        moment = last_error_moment(
            [
                {"time": 1.0, "direction": "in", "topic": "sbdev/u/down/errors"},
                {"time": 2.0, "direction": "in", "topic": "sbdev/u/down/errors"},
            ]
        )

        assert moment["superseded"] is False

    def test_an_empty_log_dates_nothing(self) -> None:
        """Пустой журнал не рождает ни времени, ни выводов.

        Что сломается у пользователя, если тест упадёт: сразу после
        перезапуска панель припишет ошибке время «прямо сейчас».
        """
        assert last_error_moment([]) == {"at": None, "superseded": False}

    def test_the_logger_and_the_reader_agree_on_the_topic(self) -> None:
        """Читатель узнаёт ровно те записи, которые пишет ``MessageLogger``.

        Проверяется через настоящий логгер, а не через выдуманные словари:
        разойдись имя топика — и функция молча перестанет находить ошибки.

        Что сломается у пользователя, если тест упадёт: время у ошибки
        исчезнет, и плитка вернётся к вечно красному состоянию.
        """
        logger = MessageLogger(maxlen=10)
        logger.log("in", "sbdev/user/down/errors", '{"code": 403, "message": "no"}')
        logger.log("in", "sbdev/user/down/status_request", "{}")

        moment = last_error_moment(logger.entries)

        assert moment["at"] == logger.entries[0]["time"]
        assert moment["superseded"] is True
