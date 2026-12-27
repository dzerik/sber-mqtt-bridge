"""Adapt the Home Assistant event loop to the partner acknowledgement audit."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from salute_mqtt_client.ack_audit import AckAudit as PartnerAudit

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


class AckAudit(PartnerAudit):
    """Use Home Assistant's event loop for all deadlines."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        grace_timeout: float,
        audit_delay: float,
        on_audit: Callable[[], None],
        on_guard_expired: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            hass.loop,
            grace_timeout=grace_timeout,
            audit_delay=audit_delay,
            on_audit=on_audit,
            on_guard_expired=on_guard_expired,
        )
