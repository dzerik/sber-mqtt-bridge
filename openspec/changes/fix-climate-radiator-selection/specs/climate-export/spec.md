## ADDED Requirements

### Requirement: Explicit heating category

The bridge SHALL offer unclassified climate entities for explicit radiator, heater and underfloor heating selection and honour the chosen category after reload.

#### Scenario: Thermostat without a device class
- **GIVEN** a climate entity with neither a class nor a class override
- **WHEN** the user lists radiators and adds the thermostat
- **THEN** the bridge exports it as a radiator and retains the selection after restart

#### Scenario: Incompatible entity
- **GIVEN** a non-climate entity or a climate entity with another declared heating class
- **WHEN** a client attempts to add it as a radiator
- **THEN** the wizard rejects the selection without changing options

### Requirement: Conservative automatic detection

The bridge SHALL distinguish heating valves from generic climate controllers using model and mode evidence while respecting user overrides.

#### Scenario: Automatic valve selection at restart
- **GIVEN** a TRV model with stored heating-only capabilities and no class
- **WHEN** the integration starts before its live state arrives
- **THEN** its automatic category is radiator

#### Scenario: Ambiguous device
- **GIVEN** an unclassified climate entity with cooling support or no valve model evidence
- **WHEN** automatic classification runs
- **THEN** the existing air conditioner fallback remains available and selected

### Requirement: Integer heating setpoints

The bridge SHALL report heating setpoints in whole degrees inside the HA range and the documented Sber range.

#### Scenario: Half-degree valve
- **GIVEN** a radiator with HA limits 5–30 °C and step 0.5 °C
- **WHEN** Sber requests its model
- **THEN** the setpoint interval is 5–30 °C with step 1 °C and an integer state

#### Scenario: Whole-degree increments
- **GIVEN** a heater with an integral step larger than one degree
- **WHEN** its model is exported
- **THEN** Sber receives the supported increment and compatible setpoints

### Requirement: Native heating commands

The bridge SHALL forward an unambiguous fractional heating setpoint unchanged when the feature is exposed, the request lies inside both ranges and the declared HA step permits it from the original HA minimum.

#### Scenario: An exact half-degree request
- **GIVEN** two valves with an HA step of 0.5 °C
- **WHEN** a request for 21.5 °C arrives for the second valve within its limits
- **THEN** only that valve receives a set temperature call for 21.5 °C
- **AND** the published model and reported target remain INTEGER

#### Scenario: A request the device cannot represent
- **GIVEN** a valve with a minimum of 5 °C and step of 0.5 °C
- **WHEN** a request for 21.25 °C arrives
- **THEN** the bridge makes no service call
