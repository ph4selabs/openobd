# Vehicle-day workflow

## Preserve the pre-clear condition

If the check-engine light is flashing or there is a severe loss of power, use stationary tests or a qualified shop rather than driving to reproduce the event. Most owner's manuals direct a safe stop and shutdown for a flashing check-engine light. Mark an observed flash separately from the PCM's MIL status.

- **Identify and inspect:** Record VIN, mileage, trim, drive type, condition (cold soak, hot soak, after restart), recent fuel, as-found coolant level when cold and oil level. Obtain the maker's VIN-based recall, campaign and repair history and any prior shop diagnoses with measurements.
- **Snapshot first:** Connect the ELM327 with the ignition off, switch ignition ON (engine off), and let the app save the automatic snapshot (confirmed, pending and permanent codes, freeze frame, readiness, Mode 06, VIN) before anything else. Do not clear codes; this app never sends Mode 04.
- **Check identity:** Confirm the VIN the ECU reports matches the selected vehicle profile. The dashboard warns when the profile and VIN disagree; switch the profile before interpreting.
- **Linux capture:** Use one diagnostic adapter/tool at a time. Choose the proven Bluetooth Classic SPP or serial ELM path. Confirm a responding engine ECU and VIN/CALID where available. Save the automatic snapshot and note working/unavailable channels. Check live RPM, coolant, loop state, trims and rail pressure (PID 23 when advertised) under comparable conditions.
- **Observe safely:** Mark when rough operation starts and ends. Start a new segment at an ignition milestone; if the port loses power, reconnect using the same session only for the same vehicle. Keep the log running when communication is intermittent; the UI distinguishes unanswered polls and stale values.
- **Compare and export:** Save NDJSON before clearing, battery interruption, relearns or calibrations. Compare matched coolant/load/RPM and loop status. An unmatched cold-vs-warm change can be normal. Capture both symptom-present and symptom-absent observations.

## Tests and physical verification

Physical actuation is unavailable in this app. Guided exercises on the Tests tab only send standard read requests (Mode 01 and Mode 06); any active test must use the manufacturer's procedure on a tool that supports it. Confirm exact module, procedure and termination in the manufacturer's service information. The manual's Back/Exit actions describe tool navigation; they do not prove an actuator returned to normal. Dealer tools may provide other functions for the selected software and ECU. No vehicle-specific injector, contribution, pump or cam-timing routine is enabled in this app.

- **Cylinder contribution:** A verified OEM routine can isolate a weak cylinder. The result alone does not distinguish spark, fuel, sealing or valve lift. Pair with compression/relative compression, leak-down or targeted mechanical and ignition tests as indicated.
- **Injector balance/delivery:** Use only the exact factory-approved GDI procedure or qualified flow/leak verification. Shared rail pressure or electrical current does not measure individual delivered quantity. Do not improvise injector energization or open high-pressure lines outside the service procedure.
- **Fuel delivery and variable valve timing:** Compare command and feedback when the data source documents their meanings. Verify low-side delivery, high-side control and electrical conditions for a genuine pressure deficit. For variable valve timing, document oil supply, phase correlation, mechanical timing and actual lobe/rocker evidence as appropriate.
- **Before an external active procedure:** Establish permitted key/engine state, temperature/load or transmission constraints, stable voltage, ventilation, wheel restraint, time limit and exact OEM stop/return-to-normal check. Record the selected procedure and measurements. Follow the manufacturer's termination sequence if the conditions change or communications fail.

For optional external component-test observations, **Set up session → External instrument** opens an evidence log for measurements such as compression or a mechanical fuel gauge.
