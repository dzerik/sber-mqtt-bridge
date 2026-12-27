"""Config flow for Sber Smart Home MQTT Bridge.

Provides UI-based configuration for Sber MQTT credentials
and entity selection via Options Flow with menu-based navigation,
entity type overrides, and label-based filtering.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Mapping
from typing import Any

import aiomqtt
import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_CONFIG_MAX_WAIT,
    CONF_CONFIG_SETTLE_DELAY,
    CONF_ENTITY_TYPE_OVERRIDES,
    CONF_EXPOSED_ENTITIES,
    CONF_LABEL_RULES,
    CONF_SBER_BROKER,
    CONF_SBER_LOGIN,
    CONF_SBER_PASSWORD,
    CONF_SBER_PORT,
    CONF_SBER_TRUSTED_CERTIFICATE,
    CONF_SBER_VERIFY_SSL,
    DOMAIN,
    HOT_APPLY_ENTITY_OPTION_KEYS,
    HOT_APPLY_SETTINGS_OPTION_KEYS,
    SBER_BROKER_DEFAULT,
    SBER_PORT_DEFAULT,
    SETTINGS_DEFAULTS,
)
from .entity_defaults import apply_new_sensor_defaults
from .entity_selection import DOMAIN_PRIORITY, SelectionCatalog
from .label_rules import manual_selection
from .mqtt_errors import ERROR_CANNOT_CONNECT, ERROR_INVALID_AUTH, connection_error_key
from .sber_entity_map import (
    SUPPORTED_DOMAINS,
    UI_OVERRIDABLE_CATEGORIES,
    build_probe_entity,
    category_label,
)
from .ssl_utils import (
    CertificateTrustError,
    ServerCertificate,
    entry_trusted_certificate,
    entry_verify_ssl,
    inspect_server_certificate,
    validate_certificate_trust,
)
from .ssl_utils import create_ssl_context as create_ssl_context

_LOGGER = logging.getLogger(__name__)

USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_SBER_LOGIN): str,
        vol.Required(CONF_SBER_PASSWORD): str,
        vol.Optional(CONF_SBER_BROKER, default=SBER_BROKER_DEFAULT): str,
        vol.Optional(CONF_SBER_PORT, default=SBER_PORT_DEFAULT): int,
        vol.Optional(CONF_SBER_VERIFY_SSL, default=True): bool,
    }
)

# Human-readable domain labels for the domain selector.
#
# Must cover every entry of SUPPORTED_DOMAINS — prose cannot be derived
# from the category registry, so completeness is enforced by
# tests/hacs/test_config_flow_options.py instead of by construction.
DOMAIN_LABELS: dict[str, str] = {
    "light": "Lights",
    "switch": "Switches",
    "cover": "Covers (curtains, blinds, gates)",
    "climate": "Climate (HVAC, radiators)",
    "sensor": "Sensors (temperature, humidity)",
    "binary_sensor": "Binary sensors (motion, door, leak)",
    "fan": "Fans (ventilation, air purifiers)",
    "humidifier": "Humidifiers",
    "valve": "Valves",
    "input_boolean": "Input booleans (scenario buttons)",
    "input_button": "Input buttons (relay or scenario button)",
    "scene": "Scenes (relay or scenario button)",
    "event": "Events (Zigbee buttons)",
    "script": "Scripts",
    "button": "Buttons",
    "media_player": "Media players (TV)",
    "vacuum": "Vacuums",
    "water_heater": "Water heaters (boiler, kettle)",
    "lock": "Locks (intercom)",
}

# NOTE: category labels come from sber_entity_map.category_label()
# (CATEGORY_UI_META) — the former hand-written CATEGORY_LABELS copy
# drifted from the registry and was removed.
#
# NOTE: create_ssl_context is re-exported from ssl_utils (see import
# above) for backward compatibility of ``config_flow.create_ssl_context``
# imports; the implementation lives in ssl_utils only.


async def _validate_sber_connection(
    hass: HomeAssistant,
    login: str,
    password: str,
    broker: str,
    port: int,
    *,
    verify_ssl: bool = True,
    trusted_certificate: str | None = None,
) -> str | None:
    """Validate Sber MQTT credentials by attempting a connection.

    Args:
        hass: Home Assistant instance (used for executor offloading).
        login: Sber MQTT login.
        password: Sber MQTT password.
        broker: MQTT broker hostname.
        port: MQTT broker port.
        verify_ssl: Whether to verify the broker's SSL certificate.
        trusted_certificate: The certificate explicitly trusted for this entry.

    Returns:
        ``None`` if the connection succeeded, otherwise a config-flow error
        key: ``invalid_auth`` when the broker refused the credentials,
        ``cannot_connect`` for any other (transient) failure — classified by
        :func:`.mqtt_errors.connection_error_key`, the same rule the running
        bridge uses to decide whether to start reauthentication.
    """
    try:
        if trusted_certificate:
            ssl_context = await hass.async_add_executor_job(create_ssl_context, verify_ssl, trusted_certificate)
        else:
            ssl_context = await hass.async_add_executor_job(create_ssl_context, verify_ssl)

        async with aiomqtt.Client(
            hostname=broker,
            port=port,
            username=login,
            password=password,
            tls_context=ssl_context,
        ):
            pass
    except asyncio.CancelledError:
        raise
    except aiomqtt.MqttError as err:
        error_key = connection_error_key(err)
        if error_key == ERROR_INVALID_AUTH:
            _LOGGER.error("Sber MQTT broker rejected the login or password: %s", err)
        else:
            _LOGGER.error("Cannot connect to Sber MQTT broker %s:%s: %s", broker, port, err)
        return error_key
    except Exception:
        _LOGGER.exception("Cannot connect to Sber MQTT broker")
        return ERROR_CANNOT_CONNECT
    else:
        return None


def _category_options(current: str) -> list[SelectOptionDict]:
    """Build the category dropdown options for one entity's override selector.

    Offers ``auto`` plus every user-pickable category
    (:data:`UI_OVERRIDABLE_CATEGORIES`).  The entity's ``current`` value is
    unioned in even when it is not user-pickable: overrides set through the
    WebSocket API / the wizard may legitimately hold an internal category
    (e.g. ``sensor_humidity``), and a default outside the option list makes
    ``SelectSelector`` reject the *unchanged* form on submit.

    Args:
        current: Currently stored override, or ``"auto"``.

    Returns:
        Ordered list of selector options, ``auto`` first.
    """
    categories = list(UI_OVERRIDABLE_CATEGORIES)
    if current != "auto" and current not in categories:
        categories.append(current)
    options = [SelectOptionDict(value="auto", label="Auto (detect from domain)")]
    options.extend(SelectOptionDict(value=cat, label=category_label(cat)) for cat in categories)
    return options


class SberMqttBridgeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Sber MQTT Bridge."""

    VERSION = 3
    MINOR_VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the initial user configuration step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_SBER_LOGIN])
            self._abort_if_unique_id_configured()

            error = await _validate_sber_connection(
                self.hass,
                user_input[CONF_SBER_LOGIN],
                user_input[CONF_SBER_PASSWORD],
                user_input[CONF_SBER_BROKER],
                user_input[CONF_SBER_PORT],
                verify_ssl=user_input.get(CONF_SBER_VERIFY_SSL, True),
            )
            if error:
                errors["base"] = error
            else:
                return self.async_create_entry(
                    title=f"Sber ({user_input[CONF_SBER_LOGIN]})",
                    data=user_input,
                )

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(USER_DATA_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_reauth(self, _entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Handle re-authentication when credentials become invalid."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show re-authentication form and validate new credentials."""
        return await self._password_step("reauth_confirm", self._get_reauth_entry(), user_input)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Rotate the password for this controller without moving its export to another login."""
        return await self._password_step("reconfigure", self._get_reconfigure_entry(), user_input)

    async def _password_step(
        self, step_id: str, entry: ConfigEntry, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        """Verify the replacement password against the configured broker and TLS policy."""
        errors: dict[str, str] = {}
        if user_input is not None:
            error = await _validate_sber_connection(
                self.hass,
                entry.data[CONF_SBER_LOGIN],
                user_input[CONF_SBER_PASSWORD],
                entry.data[CONF_SBER_BROKER],
                entry.data[CONF_SBER_PORT],
                verify_ssl=entry_verify_ssl(entry.data, entry.options),
                trusted_certificate=entry_trusted_certificate(entry.data, entry.options),
            )
            if error:
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={CONF_SBER_PASSWORD: user_input[CONF_SBER_PASSWORD]},
                )

        return self.async_show_form(
            step_id=step_id,
            description_placeholders={"login": entry.data[CONF_SBER_LOGIN]},
            data_schema=vol.Schema(
                {vol.Required(CONF_SBER_PASSWORD): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))}
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> SberMqttBridgeOptionsFlow:
        """Get the options flow handler."""
        return SberMqttBridgeOptionsFlow()


def changed_option_keys(old: Mapping[str, Any], new: Mapping[str, Any]) -> set[str]:
    """Return the options keys whose value differs between two option mappings.

    A key present on one side only counts as changed.

    Args:
        old: Options before the change.
        new: Options after the change.

    Returns:
        The set of changed keys (empty when both mappings are equal).
    """
    missing = object()
    return {key for key in old.keys() | new.keys() if old.get(key, missing) != new.get(key, missing)}


class SberMqttBridgeOptionsFlow(OptionsFlowWithReload):
    """Handle options flow for Sber MQTT Bridge.

    Primary device management is done through the sidebar panel.
    Options Flow is kept as a fallback with a link to the panel
    and advanced entity selection for users who prefer it.

    ``OptionsFlowWithReload`` reloads the entry whenever a save changes the
    options.  Changes a running bridge can take over live are applied by
    :meth:`_async_save_options` before the flow finishes, so the reload
    only happens for what really needs it — see :meth:`_async_apply_live`.
    """

    _bulk_preview: dict[str, str]

    def _async_save_options(self, **updates: Any) -> ConfigFlowResult:
        """Create the options entry, preserving every unrelated options key.

        ``async_create_entry`` replaces ``entry.options`` wholesale, so any
        step that saves only the keys it edited would silently wipe the
        user's type overrides, entity links and bridge settings.  All
        options-flow steps must save through this helper.

        Args:
            **updates: Option keys to overwrite (e.g. ``exposed_entities``).

        Returns:
            The finished flow result.
        """
        new_options = {**self.config_entry.options, **updates}
        if CONF_EXPOSED_ENTITIES in updates:
            selected = updates[CONF_EXPOSED_ENTITIES]
            apply_new_sensor_defaults(self.hass, self.config_entry.options, new_options)
            if selected:
                manual_selection(
                    new_options, set(self.config_entry.options.get(CONF_EXPOSED_ENTITIES, [])) - set(selected)
                )
            else:
                new_options.pop(CONF_LABEL_RULES, None)
        self._async_apply_live(new_options)
        return self.async_create_entry(data=new_options)

    def _async_apply_live(self, new_options: dict[str, Any]) -> None:
        """Persist and apply ``new_options`` to the running bridge when no reload is needed.

        Saving an exposed-entity selection or a type override used to
        reload the entry, which dropped the MQTT connection and re-sent the
        whole device list — devices blinked out in the Sber app.  When
        every changed key is one the bridge can take over live
        (:data:`~.const.HOT_APPLY_ENTITY_OPTION_KEYS`,
        :data:`~.const.HOT_APPLY_SETTINGS_OPTION_KEYS`) the options are
        written here and applied to the bridge; the flow then finishes with
        options that no longer differ, and ``OptionsFlowWithReload`` —
        which reloads only on an actual change — leaves the entry alone.

        Anything else (an unknown key) or an entry
        whose bridge is not running is left untouched here, and the
        automatic reload applies it as before.

        Args:
            new_options: The complete options mapping about to be saved.
        """
        entry = self.config_entry
        changed = changed_option_keys(entry.options, new_options)
        if not changed or not changed <= HOT_APPLY_ENTITY_OPTION_KEYS | HOT_APPLY_SETTINGS_OPTION_KEYS:
            return
        runtime_data = getattr(entry, "runtime_data", None)
        if entry.state is not ConfigEntryState.LOADED or runtime_data is None:
            return
        bridge = runtime_data.bridge
        self.hass.config_entries.async_update_entry(entry, options=new_options)
        if changed & HOT_APPLY_SETTINGS_OPTION_KEYS:
            bridge.apply_settings(new_options)
        if changed & HOT_APPLY_ENTITY_OPTION_KEYS:
            bridge.async_apply_entity_changes("options changed in the options flow")

    def _entity_category_label(self, entry: er.RegistryEntry, override: str | None) -> str:
        """Return the human-readable Sber category label for a registry entry.

        Shared by the summary and preview builders — constructs the probe
        entity via :func:`build_probe_entity` and resolves the label from
        the category registry.

        Args:
            entry: Entity registry entry of the exposed entity.
            override: Optional user category override for this entity.

        Returns:
            Category label, or ``"unknown"`` when no category matches.
        """
        sber_entity = build_probe_entity(entry, override, hass=self.hass)
        return category_label(sber_entity.category) if sber_entity else "unknown"

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show panel link with fallback to advanced options."""
        if user_input is not None:
            mode = user_input.get("action", "panel")
            if mode == "preview":
                return await self.async_step_entity_preview()
            if mode == "advanced":
                return await self.async_step_advanced_menu()
            # Default: just close (user goes to panel)
            return self.async_create_entry(data=self.config_entry.options)

        exposed_count = len(self.config_entry.options.get(CONF_EXPOSED_ENTITIES, []))
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required("action", default="preview"): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value="preview",
                                    label=f"Entity type preview ({exposed_count})",
                                ),
                                SelectOptionDict(
                                    value="panel",
                                    label="Open Sber Bridge panel (recommended)",
                                ),
                                SelectOptionDict(
                                    value="advanced",
                                    label="Advanced entity management (fallback)",
                                ),
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
            description_placeholders={
                "entity_summary": self._build_entity_summary(),
            },
        )

    async def async_step_advanced_menu(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the advanced (panel-less) entity management menu.

        Must exist as a real step: ``async_show_menu`` results are validated
        by ``FlowManager._raise_if_step_does_not_exist``, so returning a menu
        whose ``step_id`` has no handler makes the whole branch raise
        ``UnknownStep`` as soon as the user picks it.

        Args:
            user_input: Unused; menus are dispatched by ``next_step_id``.

        Returns:
            The menu flow result.
        """
        return self.async_show_menu(
            step_id="advanced_menu",
            menu_options=[
                "select_entities_menu",
                "type_overrides",
                "device_sync",
                "connection_settings",
                "broker_certificate",
            ],
        )

    async def async_step_connection_settings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Change TLS verification even when the entry is not currently loaded.

        Keep a recovery route in the standard HA dialog even when frontend
        registration fails or the entry has not loaded. The same setting
        can be applied live to a loaded, disconnected bridge.
        """
        if user_input is not None:
            return self._async_save_options(**user_input)
        return self.async_show_form(
            step_id="connection_settings",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SBER_VERIFY_SSL,
                        default=entry_verify_ssl(self.config_entry.data, self.config_entry.options),
                    ): bool,
                }
            ),
        )

    async def async_step_broker_certificate(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Inspect and explicitly trust the broker certificate without a loaded bridge.

        A fresh TLS inspection on confirmation detects rotation between
        review and trust. This diagnostic connection never sends MQTT credentials.
        """
        errors: dict[str, str] = {}
        previous: ServerCertificate | None = getattr(self, "_reviewed_certificate", None)
        action = user_input.get("action", "refresh") if user_input is not None else "refresh"
        confirmed = user_input is not None and user_input.get("confirm", False)
        if action in {"trust", "remove"} and not confirmed:
            errors["confirm"] = "certificate_confirmation_required"
        if action == "remove" and confirmed:
            return self._async_save_options(**{CONF_SBER_TRUSTED_CERTIFICATE: None, CONF_SBER_VERIFY_SSL: True})

        certificate: ServerCertificate | None = None
        try:
            certificate = await self.hass.async_add_executor_job(
                inspect_server_certificate,
                self.config_entry.data[CONF_SBER_BROKER],
                self.config_entry.data[CONF_SBER_PORT],
            )
        except (OSError, TimeoutError, ValueError):
            errors["base"] = "certificate_unavailable"
        self._reviewed_certificate = certificate

        if action == "trust" and confirmed and certificate is not None:
            try:
                validate_certificate_trust(certificate, previous.fingerprint if previous is not None else "")
            except CertificateTrustError as err:
                errors["base"] = err.code
            else:
                return self._async_save_options(
                    **{CONF_SBER_TRUSTED_CERTIFICATE: certificate.pem, CONF_SBER_VERIFY_SSL: True}
                )

        placeholders = {
            key: str(getattr(certificate, key, "—"))
            for key in ("subject", "issuer", "not_before", "not_after", "fingerprint")
        }
        placeholders["trusted"] = (
            "✓" if entry_trusted_certificate(self.config_entry.data, self.config_entry.options) else "—"
        )
        return self.async_show_form(
            step_id="broker_certificate",
            data_schema=vol.Schema(
                {
                    vol.Required("action", default="refresh"): SelectSelector(
                        SelectSelectorConfig(
                            options=["refresh", "trust", "remove"],
                            mode=SelectSelectorMode.DROPDOWN,
                            translation_key="certificate_action",
                        )
                    ),
                    vol.Required("confirm", default=False): bool,
                }
            ),
            description_placeholders=placeholders,
            errors=errors,
        )

    async def async_step_device_sync(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Tune how long the bridge waits for devices before publishing config.

        Sber reads every ``up/config`` as the complete device list, so the
        bridge holds the publish until slow devices have reported (issue #44).
        Battery-powered Zigbee sensors can take far longer than the default
        settle window, which is why this is user-tunable here as well as in
        the panel.

        Args:
            user_input: Submitted values, or ``None`` to render the form.

        Returns:
            The form, or the saved options entry.
        """
        if user_input is not None:
            return self._async_save_options(**user_input)

        options = self.config_entry.options
        return self.async_show_form(
            step_id="device_sync",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_CONFIG_SETTLE_DELAY,
                        default=options.get(CONF_CONFIG_SETTLE_DELAY, SETTINGS_DEFAULTS[CONF_CONFIG_SETTLE_DELAY]),
                    ): vol.All(vol.Coerce(float), vol.Range(min=0, max=300)),
                    vol.Required(
                        CONF_CONFIG_MAX_WAIT,
                        default=options.get(CONF_CONFIG_MAX_WAIT, SETTINGS_DEFAULTS[CONF_CONFIG_MAX_WAIT]),
                    ): vol.All(vol.Coerce(float), vol.Range(min=1, max=900)),
                }
            ),
        )

    # ── Entity Type Preview ──

    def _build_entity_summary(self) -> str:
        """Build a brief entity count summary grouped by Sber category."""
        exposed = list(self.config_entry.options.get(CONF_EXPOSED_ENTITIES, []))
        if not exposed:
            return "No entities exposed yet"

        entity_reg = er.async_get(self.hass)
        overrides = dict(self.config_entry.options.get(CONF_ENTITY_TYPE_OVERRIDES, {}))

        cat_counts: dict[str, int] = {}
        for entity_id in exposed:
            entry = entity_reg.async_get(entity_id)
            if entry is None:
                cat_counts["unknown"] = cat_counts.get("unknown", 0) + 1
                continue
            cat_label = self._entity_category_label(entry, overrides.get(entity_id))
            cat_counts[cat_label] = cat_counts.get(cat_label, 0) + 1

        parts = [f"{label}: {count}" for label, count in sorted(cat_counts.items())]
        return f"**Exposed: {len(exposed)} entities** ({', '.join(parts)})"

    def _build_preview_text(self) -> str:
        """Build full entity → Sber type preview grouped by category."""
        exposed = list(self.config_entry.options.get(CONF_EXPOSED_ENTITIES, []))
        if not exposed:
            return "No entities exposed yet. Add entities first."

        entity_reg = er.async_get(self.hass)
        overrides = dict(self.config_entry.options.get(CONF_ENTITY_TYPE_OVERRIDES, {}))

        by_category: dict[str, list[str]] = {}
        for entity_id in sorted(exposed):
            entry = entity_reg.async_get(entity_id)
            if entry is None:
                by_category.setdefault("⚠️ Not found", []).append(entity_id)
                continue
            override = overrides.get(entity_id)
            cat_label = self._entity_category_label(entry, override)
            name = entry.name or entry.original_name or entity_id
            display = f"{name} (`{entity_id}`)"
            if override:
                display += " ✏️"
            by_category.setdefault(cat_label, []).append(display)

        lines: list[str] = []
        for cat_label, entities in sorted(by_category.items()):
            lines.append(f"**{cat_label}** ({len(entities)}):")
            lines.extend(f"  • {e}" for e in entities)
            lines.append("")

        return "\n".join(lines)

    async def async_step_entity_preview(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show entity → Sber device type preview."""
        if user_input is not None:
            return await self.async_step_init()

        return self.async_show_form(
            step_id="entity_preview",
            data_schema=vol.Schema({}),
            description_placeholders={"preview": self._build_preview_text()},
        )

    # ── Entity Selection Menu ──

    async def async_step_select_entities_menu(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Choose entity selection mode."""
        if user_input is not None:
            mode = user_input.get("selection_mode", "manual")
            if mode == "clear_all":
                _LOGGER.info("Clearing all exposed entities")
                return self._async_save_options(**{CONF_EXPOSED_ENTITIES: []})
            if mode == "add_all":
                return await self._review(SUPPORTED_DOMAINS)
            if mode == "by_domain":
                return await self.async_step_select_domains()
            if mode == "by_label":
                return await self.async_step_select_labels()
            return await self.async_step_select_entities()

        return self.async_show_form(
            step_id="select_entities_menu",
            data_schema=vol.Schema(
                {
                    vol.Required("selection_mode", default="manual"): SelectSelector(
                        SelectSelectorConfig(
                            options=["manual", "by_domain", "by_label", "add_all", "clear_all"],
                            translation_key="selection_mode",
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
        )

    async def async_step_select_entities(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Manual entity selection step."""
        catalog = self._catalog()
        if user_input is not None:
            selected = user_input.get(CONF_EXPOSED_ENTITIES, [])
            if catalog.linked_ids.isdisjoint(selected):
                return self._async_save_options(**{CONF_EXPOSED_ENTITIES: selected})

        return self.async_show_form(
            step_id="select_entities",
            errors={"base": "selection_changed"} if user_input is not None else {},
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Optional(CONF_EXPOSED_ENTITIES): EntitySelector(
                            EntitySelectorConfig(
                                multiple=True,
                                exclude_entities=catalog.excluded_ids,
                                filter={"domain": SUPPORTED_DOMAINS},
                            )
                        ),
                    }
                ),
                self.config_entry.options,
            ),
        )

    async def async_step_select_domains(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose HA domains, then review only the additions."""
        if user_input is not None:
            if domains := user_input.get("domains"):
                return await self._review(domains)
            return self.async_create_entry(data=self.config_entry.options)

        counts = Counter(entry.domain for entry in self._catalog().selectable())
        options = [
            SelectOptionDict(value=domain, label=f"{DOMAIN_LABELS[domain]} ({counts[domain]})")
            for domain in sorted(counts, key=lambda d: -DOMAIN_PRIORITY[d])
        ]
        return self._show_choices("select_domains", "domains", options)

    async def async_step_select_labels(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Offer HA label names, matching by their stable IDs."""
        if user_input is not None:
            if labels := user_input.get("labels"):
                return await self._review(SUPPORTED_DOMAINS, labels)
            return self.async_create_entry(data=self.config_entry.options)

        registry = lr.async_get(self.hass)
        label_ids = {label for entry in self._catalog().selectable() for label in entry.labels}
        options = [
            SelectOptionDict(value=key, label=label.name if (label := registry.async_get_label(key)) else key)
            for key in sorted(label_ids)
        ]
        return self._show_choices("select_labels", "labels", options)

    def _catalog(self) -> SelectionCatalog:
        return SelectionCatalog.from_options(self.hass, self.config_entry.options)

    def _show_choices(self, step: str, field: str, options: list[SelectOptionDict]) -> ConfigFlowResult:
        selector = SelectSelector(SelectSelectorConfig(options=options, multiple=True, mode=SelectSelectorMode.LIST))
        return self.async_show_form(step_id=step, data_schema=vol.Schema({vol.Optional(field): selector}))

    async def _review(self, domains: list[str], labels: list[str] | None = None) -> ConfigFlowResult:
        self._bulk_domains = domains
        self._bulk_labels = labels
        return await self.async_step_bulk_preview()

    async def async_step_bulk_preview(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Review new channels without replacing earlier or concurrent choices.

        Args:
            user_input: Checked entity IDs. An empty selection makes no changes.
        """
        catalog = self._catalog()
        plan = catalog.bulk(self._bulk_domains, self._bulk_labels)
        identities = {eid: item.id for eid, item in plan.additions.items()}
        errors: dict[str, str] = {}
        selected = list(identities)
        if user_input is not None:
            requested = set(user_input.get("additions", [])) - catalog.exposed
            selected = [
                eid for eid in identities if eid in requested and self._bulk_preview.get(eid) == identities[eid]
            ]
            if len(selected) == len(requested):
                if not selected:
                    return self.async_create_entry(data=self.config_entry.options)
                return self._async_save_options(**{CONF_EXPOSED_ENTITIES: sorted(catalog.exposed.union(selected))})
            errors["base"] = "selection_changed"

        self._bulk_preview = identities
        options = []
        for eid, entry in plan.additions.items():
            state = self.hass.states.get(eid)
            name = entry.name or (state.name if state else None) or entry.original_name
            options.append(SelectOptionDict(value=eid, label=f"{name} · {eid}" if name and name != eid else eid))
        selector = SelectSelector(SelectSelectorConfig(options=options, multiple=True, mode=SelectSelectorMode.LIST))
        skip = plan.skipped
        return self.async_show_form(
            step_id="bulk_preview",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Optional("additions"): selector}), {"additions": selected}
            ),
            description_placeholders={
                "kept": str(len(catalog.exposed)),
                "new": str(len(identities)),
                "service": str(skip["config"] + skip["diagnostic"] + skip["hidden"]),
                "represented": str(skip["represented"]),
                "other": str(skip["telemetry"] + skip["unsupported"]),
            },
            errors=errors,
        )

    async def async_step_type_overrides(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Entity type override selection step.

        Shows exposed entities and allows overriding their Sber category.
        """
        exposed = list(self.config_entry.options.get(CONF_EXPOSED_ENTITIES, []))
        current_overrides: dict[str, str] = dict(self.config_entry.options.get(CONF_ENTITY_TYPE_OVERRIDES, {}))

        if user_input is not None:
            # Only the entities the form actually showed are rewritten.  An
            # exposed entity missing from the entity registry gets no
            # selector, so its key is absent from the submission — reading
            # that as "auto" silently deleted an override the user never
            # touched.
            new_overrides = dict(current_overrides)
            for entity_id in exposed:
                key = f"override_{entity_id}"
                if key not in user_input:
                    continue
                selected = user_input[key]
                if selected == "auto":
                    new_overrides.pop(entity_id, None)
                else:
                    new_overrides[entity_id] = selected

            _LOGGER.info("Entity type overrides updated: %s", new_overrides)
            return self._async_save_options(
                **{
                    CONF_EXPOSED_ENTITIES: exposed,
                    CONF_ENTITY_TYPE_OVERRIDES: new_overrides,
                }
            )

        if not exposed:
            # Nothing to override: an empty form would only offer a Submit
            # button with no explanation, so say why and stop here.
            return self.async_abort(reason="no_exposed_entities")

        # Build form with one selector per exposed entity
        entity_reg = er.async_get(self.hass)
        schema_dict: dict = {}

        for entity_id in exposed:
            entry = entity_reg.async_get(entity_id)
            if entry is None:
                continue

            # Determine current auto-detected category and features
            auto_entity = build_probe_entity(entry, hass=self.hass)
            auto_cat = auto_entity.category if auto_entity else "unknown"
            features_str = ""
            if auto_entity is not None:
                features = auto_entity.get_final_features_list()
                features_str = f" features: {', '.join(features)}"

            # Current override value
            current = current_overrides.get(entity_id, "auto")

            display_name = entry.name or entry.original_name or entity_id
            key = f"override_{entity_id}"

            schema_dict[
                vol.Optional(
                    key, default=current, description={"suffix": f" [{auto_cat}] {display_name}{features_str}"}
                )
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=_category_options(current),
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )

        return self.async_show_form(
            step_id="type_overrides",
            data_schema=vol.Schema(schema_dict),
        )
