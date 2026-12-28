"""Home Assistant scheduling and TLS adapter for salute-mqtt-client."""

from __future__ import annotations

import asyncio
import random as random
import ssl
from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any

import aiomqtt as aiomqtt
from salute_mqtt_client.session import (
    STABLE_SESSION_SECONDS as STABLE_SESSION_SECONDS,
)
from salute_mqtt_client.session import (
    MqttClientService as PartnerSession,
)
from salute_mqtt_client.session import (
    MqttReconnectRequested as MqttReconnectRequested,
)
from salute_mqtt_client.session import (
    MqttServiceHooks,
    SberMqttCredentials,
)

from .ssl_utils import create_ssl_context

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


class MqttClientService(PartnerSession):
    """Run background tasks on the HA event loop and use its executor."""

    def __init__(
        self,
        *,
        hass: HomeAssistant,
        credentials: SberMqttCredentials,
        hooks: MqttServiceHooks,
        reconnect_min: int,
        reconnect_max: int,
        subscriptions: tuple[str, ...] = (),
    ) -> None:
        super().__init__(
            credentials=credentials,
            hooks=hooks,
            reconnect_min=reconnect_min,
            reconnect_max=reconnect_max,
            subscriptions=subscriptions,
        )
        self._hass = hass

    def _spawn[T](self, job: Coroutine[Any, Any, T], name: str) -> asyncio.Task[T]:
        return self._hass.async_create_background_task(job, name, eager_start=True)

    async def _create_ssl_context(self) -> ssl.SSLContext:
        """Build TLS context while keeping the one-argument test seam compatible."""
        if self._credentials.trusted_certificate:
            return await self._hass.async_add_executor_job(
                create_ssl_context,
                self._credentials.verify_ssl,
                self._credentials.trusted_certificate,
            )
        return await self._hass.async_add_executor_job(create_ssl_context, self._credentials.verify_ssl)
