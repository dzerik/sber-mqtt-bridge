"""Проверки рекомендаций по имени устройства Салют."""

from __future__ import annotations

import pytest

from custom_components.sber_mqtt_bridge.name_utils import is_salut_friendly_name

SALUT_NAME_CASES: list[tuple[str, bool]] = [
    # Sber's own documentation examples — the hyphen must pass.
    ("Смарт-телевизор", True),
    ("Люстра-1", True),
    ("-" * 3, True),
    # Plain Cyrillic.
    ("Свет", True),
    ("Лампа кухня", True),
    ("Ёжик", True),
    ("ёжик", True),
    ("ЁЛКА", True),
    ("приёмник", True),
    # Digits and spaces.
    ("123", True),
    ("   ", True),
    ("Розетка 2", True),
    # Length bounds: 3..33 inclusive.
    ("аб", False),
    ("абв", True),
    ("а" * 33, True),
    ("а" * 34, False),
    ("", False),
    # Alphabet bounds.
    ("Living Room", False),
    ("Лампа_кухня", False),
    ("Лампа!", False),
    ("Лампа.", False),
    ("Свет\n", False),
    ("Свет\nещё", False),
    ("Лампа 💡", False),
    ("Свет,кухня", False),
]


@pytest.mark.parametrize(("name", "expected"), SALUT_NAME_CASES)
def test_name_advice(name: str, expected: bool) -> None:
    """Check the name constraints independently of the optional wizard."""
    assert is_salut_friendly_name(name) is expected
