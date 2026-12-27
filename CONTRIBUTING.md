# Contributing to Sber Smart Home MQTT Bridge

## Development Setup

```bash
git clone https://github.com/dzerik/sber-mqtt-bridge.git
cd sber-mqtt-bridge
uv venv --python 3.14 .venv
source .venv/bin/activate
uv pip install --constraint=.github/workflows/constraints.txt -r pyproject.toml \
  "homeassistant==2026.4.4" "pytest-homeassistant-custom-component==0.13.325" \
  pytest pytest-asyncio pytest-cov pytest-xdist pytest-timeout syrupy ruff mypy
frontend=$(python -c 'import json, pathlib, homeassistant.components.frontend as f
print(json.loads(pathlib.Path(f.__file__).with_name("manifest.json").read_text())["requirements"][0])')
uv pip install "$frontend"
uv pip check
```

This example uses the baseline HA and test plugin pair in the
[CI matrix](.github/workflows/ci.yaml). The frontend version comes from
that HA release. The `-r pyproject.toml` option installs the runtime
dependencies. Tests import the component directly from this checkout.

## Running Tests

```bash
pytest tests/hacs/ -v -o asyncio_mode=auto
```

## Updating Salute packages

Home Assistant installs the runtime dependencies from
`custom_components/sber_mqtt_bridge/manifest.json`. Keep its `requirements`
in sync with `project.dependencies` in `pyproject.toml`. CI reads the latter.

- `salute-c2c-spec` supplies the models and reference tables. Its project owns
  documentation checks and code generation.
- `salute-mapper` supplies device profiles, units and command conversions.
- `salute-mqtt-client` supplies transport, subscriptions, publication guards
  and acknowledgements.

Choose releases that depend on the same C2C version. Update both files,
repeat the dependency installation above and run the full suite. For a
focused check, run `pytest tests/hacs/test_wheel_delivery.py tests/hacs/test_protocol_snapshots.py`.
These tests verify the installed distributions, shared types and MQTT payloads.
Only the private diagnostics modules are bundled with the component.

## Updating diagnostics

The `salute-diagnostics` wheel supplies the history, command observer, trace
collector and diagnostic rule evaluator. The bridge provides the current
catalogue of command-only features and the numerical tolerance for each entity.
From the bridge checkout run

```bash
wheel=../salute-diagnostics/dist/salute_diagnostics-0.2.2-py3-none-any.whl
python ../salute-diagnostics/scripts/sync_integrations.py "$wheel" --bridge .
python ../salute-diagnostics/scripts/sync_integrations.py "$wheel" --bridge . --check
```

## Linting

```bash
ruff check custom_components/
ruff format custom_components/
mypy custom_components/sber_mqtt_bridge/
```

CI runs all three and fails on any finding.  mypy is a ratchet: modules that
had type errors when the check was introduced are listed under
`[[tool.mypy.overrides]]` in `pyproject.toml`.  Remove a module from that list
once it is clean; never add one — new code must type-check.

## Adding a New Device Type

Choose the appropriate base class:

- **On/off devices** (switch, valve, socket): inherit from `OnOffEntity`
  - Override `process_cmd` to map Sber commands to HA service calls
  - `fill_by_ha_state`, `_create_features_list`, `to_sber_current_state`, `process_state_change` are provided

- **Read-only sensors** (temperature, humidity, motion, door, leak): inherit from `SimpleReadOnlySensor`
  - Set `_sber_value_key` and `_sber_value_type` class attributes
  - Implement `_get_sber_value()` and `fill_by_ha_state()`
  - `_create_features_list`, `to_sber_current_state`, `process_cmd`, `process_state_change` are provided

- **Complex devices** (climate, light, curtain): inherit from `BaseEntity`
  - Implement all abstract methods: `to_sber_current_state`, `process_cmd`

Steps:
1. Create a new class in `custom_components/sber_mqtt_bridge/devices/`
2. Add to factory in `sber_entity_map.py`
3. Write tests in `tests/hacs/`
4. Use `_LOGGER = logging.getLogger(__name__)` convention

## Commit Messages

Format: `type: description`

Types: `feat`, `fix`, `refactor`, `docs`, `chore`, `perf`, `test`

## MQTT client

The integration owns HA scheduling, selected entity IDs, descriptor conversion,
service calls and the user action that authorizes removing the final device.
Keep the full device list intact when reconnecting. Never test a partial
export on a real home.
