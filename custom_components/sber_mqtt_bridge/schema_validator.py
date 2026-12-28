"""Sber payload schema validator for DevTools.

Validates every outgoing publish against the auto-generated Sber spec
(see ``_generated/``).  Two payload shapes reach it, and the ``scope``
argument of :func:`validate_publish` says which one:

* ``"state"`` — a status publish (``up/status``), where ``devices`` is a
  **dict** of ``{"states": [...]}`` blocks.  Every check below applies.
* ``"model"`` — a config publish (``up/config``), where ``devices`` is a
  **list** of device descriptors carrying ``model.category`` and
  ``model.features`` and no states at all.  Only the checks that read the
  declared feature list apply; the payload-content ones are skipped,
  since there is no payload content to read.

The issue kinds:

* **missing_obligatory** — a feature listed in
  :data:`CATEGORY_OBLIGATORY_FEATURES` is missing from the device model,
  or absent from the payload while being able to carry a quiet value.
  Sber silently drops such a device.  Event-only features
  (:data:`EVENT_ONLY_FEATURES`) are exempt from the payload half: they
  have no value for "nothing happened", so silence *is* the quiet state.
* **missing_conditional** — the device declares none of an
  "at least one of" group (:data:`CATEGORY_CONDITIONAL_FEATURES`): a
  gate with no way to open, an air sensor measuring nothing.  Just as
  fatal as the above, and checked against the *declared features*
  rather than the states — command-only members such as ``open_set``
  never appear in a publish.
* **unknown_enum_value** — an ENUM value outside the vocabulary the
  function's own page documents (``source: "HDMI 1"`` where Sber knows
  only ``hdmi1``).  The cloud cannot route a value it does not know.
* **out_of_range** — a numeric value outside the function's documented
  bounds.  A warning, not an error: the bound describes the function,
  and a device idling below it (a socket at 0 W against a 10 W floor)
  is common enough that an error would be noise.  The bounds come from
  :func:`_documented_bounds`, the same helper the ``allowed_values``
  half uses, so a category whose own Sber example is wider than the
  function page (:data:`_CATEGORY_RANGE_SANCTIONED`) is judged by one
  rule in both scopes rather than passing the config check and failing
  every status publish.
* **unknown_for_category** — a feature key that isn't in the Sber
  reference set for this category.  Checked both on the keys that reach
  a state publish and on the ``features`` list the device advertises:
  an invented feature name that is never published is invisible to the
  first half and still makes the app render a dead control.  Often
  tolerated today but an easy future breakage.
* **declared_not_published** — the device advertises a state-bearing
  feature (:data:`STATE_BEARING_FEATURES`) that carries no value in the
  publish, so the app shows a control that never updates (issue #63).
  Command-only and event-only features are exempt by construction —
  they have no state to report.  Opt-in via ``check_completeness``,
  all the way up to :meth:`ValidationCollector.record_publish_payload`:
  a partial push is legal, and the command echo is deliberately one
  (it drops the keys the command made irrelevant), so only a caller
  that knows it built a full snapshot may ask for the check.
* **type_mismatch** — the payload's ``value.type`` does not match
  :data:`FEATURE_TYPES` for that key (e.g. sending ``INTEGER`` where
  the spec declares ``BOOL``).  Reliable way to get silently rejected.
* **not_declared** — the state's key isn't in the device's own
  ``features`` list as published in the config.  Sber's rule is
  unconditional and repeated on all 96 function pages: "Функция должна
  быть добавлена в описания моделей всех поддерживающих ее устройств".
  Publishing a value for a feature the model never mentions is therefore
  a direct violation, and the cloud has no slot to route the value into.
* **value_shape** — the ``value`` envelope itself is malformed: no
  ``type``, a ``type`` Sber does not define, a payload key that does not
  belong to the declared type, or a payload carried in the wrong JSON
  type.  The one that bites in practice is ``integer_value``: Sber
  documents it as "целочисленное значение long, записанное **в виде
  строки**", so ``{"type": "INTEGER", "integer_value": 42}`` looks right,
  passes every other check here and is then dropped without a word.
  A *missing* payload key is deliberately **not** reported — proto3
  elides fields holding their type's default, so ``{"type": "BOOL"}``
  legitimately means ``false`` and the command echo forwards Sber's own
  elided values back verbatim.
* **colour_out_of_range** — a ``colour_value`` component outside the
  bounds the ``value`` page states (``h`` 0–360, ``s`` 0–1000, ``v``
  **100**–1000).  Components absent from the payload are skipped for the
  proto3 reason above.
* **missing_required_field** — a device or model descriptor is missing a
  field Sber marks ✔︎ obligatory.  Sber drops such a model whole, and
  every device that references it with it.
* **partner_meta_too_long** — ``partner_meta`` exceeds the only numeric
  limit in the entire C2C reference (1024 characters of JSON).
* **allowed_values_widened** — a numeric ``allowed_values`` entry offers
  a range wider than the function's own page documents.  Sber is explicit
  that "диапазон можно только сократить, а шаг можно установить любой",
  so a Home Assistant entity reporting 0–100 % humidity must still
  advertise no more than the documented 30–90.  A warning rather than an
  error: Sber's own category examples break this rule (see
  :data:`_CATEGORY_RANGE_SANCTIONED`), so the wording is stronger than
  the cloud's actual behaviour.
* **allowed_values_shape** — an ``allowed_values`` entry that cannot mean
  what it says: a type outside FLOAT / INTEGER / ENUM carrying limits, a
  ``*_values`` block that does not match the entry's own ``type``, or a
  narrowing of a feature whose page never *states* that narrowing is
  allowed.  That last one is reported as unconfirmed, not as a
  violation — Sber writes the permission on 68 of the 96 function pages
  and writes the prohibition on none.
* **allowed_values_inert** — an entry that is structurally illegal but
  overrides nothing, in practice only ``{"type": "COLOUR"}``.  Reported
  at ``info`` on purpose: every RGB lamp the bridge has ever published
  carries one and every one of them works, so painting them yellow would
  cost more than the finding is worth.

Each issue carries ``severity`` (``error`` / ``warning`` / ``info``),
the ``entity_id`` and ``key``, an English ``description`` for logs and
diagnostics, and the ``message_key`` / ``message_args`` pair the panel
translates into the user's own language (see
:data:`VALIDATION_MESSAGES`).

The collector keeps two views:

* ``recent_issues`` — ring buffer of every issue emitted, newest
  first, used for chronological scanning.
* ``by_entity`` — latest-only per (entity_id, key, type) tuple, so
  the UI can render a "current health of each entity" table.  State-
  and model-scope findings are stored side by side there: a config
  publish must not wipe what the last status publish found, nor the
  other way round.
"""

from __future__ import annotations

import json
import logging
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from salute_c2c_spec.validation import _CATEGORY_RANGE_SANCTIONED as _CATEGORY_RANGE_SANCTIONED
from salute_c2c_spec.validation import ALLOWED_VALUES_TYPES as ALLOWED_VALUES_TYPES
from salute_c2c_spec.validation import COLOUR_COMPONENT_RANGES as COLOUR_COMPONENT_RANGES
from salute_c2c_spec.validation import DEVICE_REQUIRED_FIELDS as DEVICE_REQUIRED_FIELDS
from salute_c2c_spec.validation import EVENT_ONLY_FEATURES as EVENT_ONLY_FEATURES
from salute_c2c_spec.validation import EVENT_SHAPED_STATE_FEATURES as EVENT_SHAPED_STATE_FEATURES
from salute_c2c_spec.validation import FEATURE_NARROWING as FEATURE_NARROWING
from salute_c2c_spec.validation import MODEL_REQUIRED_FIELDS as MODEL_REQUIRED_FIELDS
from salute_c2c_spec.validation import OFF_SILENT_FEATURES as OFF_SILENT_FEATURES
from salute_c2c_spec.validation import PARTNER_META_MAX_CHARS as PARTNER_META_MAX_CHARS
from salute_c2c_spec.validation import STATE_BEARING_FEATURES as STATE_BEARING_FEATURES
from salute_c2c_spec.validation import VALIDATION_MESSAGES as VALIDATION_MESSAGES
from salute_c2c_spec.validation import VALUE_FIELD_BY_TYPE as VALUE_FIELD_BY_TYPE
from salute_c2c_spec.validation import VALUE_FIELD_JSON_TYPES as VALUE_FIELD_JSON_TYPES
from salute_c2c_spec.validation import VALUE_TYPES as VALUE_TYPES
from salute_c2c_spec.validation import IssueType as IssueType
from salute_c2c_spec.validation import PayloadScope
from salute_c2c_spec.validation import Severity as Severity
from salute_c2c_spec.validation import ValidationIssue as ValidationIssue
from salute_c2c_spec.validation import _documented_bounds as _documented_bounds
from salute_c2c_spec.validation import validate_device_descriptor as validate_device_descriptor
from salute_c2c_spec.validation import validate_publish as validate_publish

_LOGGER = logging.getLogger(__name__)


class ValidationCollector:
    """Stores recent validation issues with live subscribe fan-out.

    Keeps two complementary views: a chronological ring buffer
    (``recent_issues``) and a per-entity latest-snapshot
    (``issues_by_entity``) so the UI can answer both "what was the
    last problem" and "which entities are currently broken".

    The per-entity view is kept per :data:`PayloadScope`.  Config and
    status publishes alternate on a live bridge, and a single list would
    let each wipe what the other found — a device whose model is wrong
    would look clean for as long as its states are fine.
    """

    def __init__(self, maxlen: int = 500) -> None:
        """Initialize a collector with the given ring-buffer capacity."""
        self._recent: deque[ValidationIssue] = deque(maxlen=maxlen)
        self._by_entity: dict[str, dict[PayloadScope, list[ValidationIssue]]] = {}
        self._subscribers: set[Callable[[list[ValidationIssue]], None]] = set()

    @property
    def maxlen(self) -> int | None:
        """Return ring-buffer capacity."""
        return self._recent.maxlen

    def resize(self, new_maxlen: int) -> None:
        """Resize the ring buffer keeping the newest entries."""
        if new_maxlen == self._recent.maxlen:
            return
        old = list(self._recent)
        self._recent = deque(old[-new_maxlen:], maxlen=new_maxlen)

    @staticmethod
    def _merge_scopes(per_scope: dict[PayloadScope, list[ValidationIssue]]) -> list[ValidationIssue]:
        """Flatten the per-scope lists of one entity into the UI's single list.

        A model-scope finding is dropped when the state scope already
        reports the same ``(type, key)``: an invented feature that is both
        advertised and published is one problem, and showing it twice —
        once from the config publish, once from the status publish — reads
        as two broken things.

        Args:
            per_scope: This entity's ``scope → issues`` mapping.

        Returns:
            State-scope issues first, then the model-scope ones that add
            something new.
        """
        state_issues = per_scope.get("state", [])
        seen = {(i.type, i.key) for i in state_issues}
        return [*state_issues, *(i for i in per_scope.get("model", []) if (i.type, i.key) not in seen)]

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of both views."""
        return {
            "recent": [i.as_dict() for i in self._recent],
            "by_entity": {
                eid: [i.as_dict() for i in self._merge_scopes(per_scope)] for eid, per_scope in self._by_entity.items()
            },
        }

    def clear(self) -> None:
        """Drop all stored issues."""
        self._recent.clear()
        self._by_entity.clear()

    def record(self, entity_id: str, issues: list[ValidationIssue], *, scope: PayloadScope = "state") -> None:
        """Persist the set of issues for ``entity_id`` after a publish.

        A publish that fixes an entity's last error must overwrite the
        per-entity snapshot so DevTools flips it from red to clean;
        that's why we replace (not append) the per-entity list — but only
        within ``scope``, so a config publish does not erase what the last
        status publish found.

        Args:
            entity_id: HA entity id / Sber device id the issues belong to.
            issues: The complete finding list for this publish; empty
                means "this scope is clean now".
            scope: Which half of the protocol produced them.
        """
        # Per-entity view — always overwrite; an empty list signals
        # "entity is clean now", otherwise DevTools can never show the
        # fix propagating.
        self._by_entity.setdefault(entity_id, {})[scope] = list(issues)
        for i in issues:
            self._recent.append(i)
        if issues:
            self._notify(issues)

    def subscribe(self, callback_fn: Callable[[list[ValidationIssue]], None]) -> Callable[[], None]:
        """Subscribe to validation bursts (one call per publish with issues)."""
        self._subscribers.add(callback_fn)

        def unsub() -> None:
            self._subscribers.discard(callback_fn)

        return unsub

    def _notify(self, issues: list[ValidationIssue]) -> None:
        for cb in list(self._subscribers):
            try:
                cb(issues)
            except (RuntimeError, ValueError, TypeError, AttributeError):
                _LOGGER.exception("ValidationCollector subscriber raised")

    def record_publish_payload(
        self,
        payload: str | dict[str, Any],
        *,
        categories: dict[str, str] | None = None,
        declared_features: Mapping[str, Iterable[str]] | None = None,
        check_completeness: bool = False,
    ) -> dict[str, list[ValidationIssue]]:
        """Parse a full Sber publish payload and record per-device issues.

        Accepts **both** publish shapes and tells them apart by the type of
        ``devices``: a dict is a status publish (states per device id), a
        list is a config publish (device descriptors).  Until 1.49.x only
        the dict form was understood, so on a live bridge the whole class
        of "the device model is wrong" was never checked — it only ever
        surfaced in the offline test suite.

        Args:
            payload: JSON string or already-parsed dict.
            categories: Optional mapping ``entity_id → sber_category``.
                Entities without a known category skip spec checks.
                Ignored for a config payload, which states the category of
                every device itself.
            declared_features: Optional mapping ``entity_id → features``
                (as published in the config).  Enables the
                ``not_declared`` check, and — together with
                ``check_completeness`` — the ``declared_not_published``
                one.  Ignored for a config payload, for the same reason.
            check_completeness: Whether this payload is a **full** snapshot
                of every entity in it.  Off by default because the same
                collector also sees the command echo, which deliberately
                drops keys the command made irrelevant
                (``sanitize_echo_states``): demanding completeness there
                turns every ordinary command into a
                ``declared_not_published`` warning about a healthy device.
                Only a caller that builds the whole snapshot itself may
                pass ``True``.  Ignored for a config payload, which
                carries no states to be complete about.

        Returns:
            ``entity_id → [issues]`` — empty list for clean devices.
            Malformed input returns an empty dict without raising.
        """
        if isinstance(payload, str):
            try:
                data = json.loads(payload)
            except (ValueError, TypeError):
                return {}
        else:
            data = payload
        devices = data.get("devices") if isinstance(data, dict) else None
        if isinstance(devices, list):
            return self._record_config_devices(devices)
        if not isinstance(devices, dict):
            return {}

        result: dict[str, list[ValidationIssue]] = {}
        categories = categories or {}
        declared_features = declared_features or {}
        for eid, body in devices.items():
            if not isinstance(body, dict):
                continue
            states = body.get("states")
            if not isinstance(states, list):
                continue
            issues = validate_publish(
                entity_id=eid,
                category=categories.get(eid),
                states=states,
                declared_features=declared_features.get(eid),
                check_completeness=check_completeness,
            )
            self.record(eid, issues)
            result[eid] = issues
        return result

    def _record_config_devices(self, devices: list[Any]) -> dict[str, list[ValidationIssue]]:
        """Validate and record the *model* half of a config publish.

        Each entry carries its own ``model.category`` and
        ``model.features``, so this needs none of the caller-supplied maps
        the status path relies on — it validates exactly what went on the
        wire.  Only model-scope checks run; there are no states here, and
        demanding them would report every device as silent.

        Args:
            devices: The ``devices`` list from a config payload.

        Returns:
            ``device_id → [issues]``.  Entries that are not device
            descriptors are skipped rather than reported: a malformed
            payload is the payload builder's bug, not the user's.
        """
        result: dict[str, list[ValidationIssue]] = {}
        for body in devices:
            if not isinstance(body, dict):
                continue
            device_id = body.get("id")
            if not isinstance(device_id, str) or not device_id:
                continue
            # A descriptor without an inline ``model`` is deliberately let
            # through: it is legal (Sber's either/or with ``model_id``) and
            # :func:`validate_device_descriptor` has the checks for it.
            # Filtering it out here would leave those checks reachable only
            # from tests.
            issues = validate_device_descriptor(body)
            self.record(device_id, issues, scope="model")
            result[device_id] = issues
        return result
