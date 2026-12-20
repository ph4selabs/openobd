# OBD-II Coverage

OpenOBD is a read-only tool for standard OBD-II (SAE J1979) on vehicles that use ISO 15765-4 CAN. It talks to an ELM327-compatible adapter over Bluetooth Classic or USB serial.

## What OpenOBD reads

- **Live sensor data:** values the engine computer reports while it runs, such as engine speed, vehicle speed, coolant and intake air temperature, engine load, throttle position, fuel trims, oxygen sensor readings and battery voltage. Only channels the vehicle says it supports are requested.
- **Trouble codes:** confirmed, pending and permanent diagnostic trouble codes, with generic SAE J2012 descriptions and general likely-cause lists for common codes.
- **Freeze frame:** the snapshot of sensor values the computer saved when a code was set.
- **Readiness monitors:** which emissions self-tests have completed since codes were cleared and during this drive cycle.
- **Mode 06 monitor results:** the detailed results and limits of the on-board monitor tests.
- **Vehicle and ECU information:** the VIN, calibration IDs and ECU names, where the vehicle reports them.

## Limits

- OpenOBD only reads. It never clears codes, resets learned values, runs active tests, or writes to any control module.
- It records what the adapter receives from standard OBD-II requests. It is not a passive CAN bus recorder.
- Manufacturer-specific modules (such as body, airbag or anti-lock brake modules), manufacturer-specific codes and data, and bidirectional or active tests need the vehicle maker's own scan tool or a professional tool that supports them.
- Readings depend on what the vehicle supports. A channel that is not supported or does not answer is shown as unavailable, not as zero.
