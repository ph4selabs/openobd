# Quick Start Guide

## 1. Connect the adapter

1. Park the vehicle and plug the ELM327 adapter into the OBD-II port with the ignition off.
2. Turn the ignition ON. For live engine data, start the engine.
3. **Bluetooth:** choose **Find Bluetooth ELM327**, pick your adapter by name, and select **Connect and record**. Enter the adapter PIN if asked.
4. **USB serial:** choose **Use USB ELM327** and select the adapter's serial port.
5. Pick a polling scope: **Core** is faster, **Wide** adds more supported channels. The vehicle profile can stay on **Automatic · standard OBD-II**.

## 2. Take a snapshot

OpenOBD saves an initial snapshot automatically: trouble codes, freeze frame, readiness monitors, Mode 06 results and VIN. Use **Codes** to take another snapshot while connected. Read the codes before clearing anything with another tool, so the freeze frame and readiness data are kept.

## 3. Read live data

Watch the live dashboard for fuel trims and sensor readings under steady conditions, such as a warm idle or a steady cruise. Use the **Fuel trends** page to compare trims across engine speed and load. Add timestamped observations, and mark a **New ignition segment** when conditions change, so you can compare periods later.

## 4. Run guided read-only checks

The **Tests** tab has read-only observation exercises and a guided test suite. They only read standard data; you do any physical step yourself, and each result cites the values it measured. Stop safely and follow the on-screen safety notes.

## 5. Export session data

Use **Sessions** to reopen recordings, compare segments, and export the full record as NDJSON or fuel trends as CSV. Exports can include the VIN and your notes, so share them carefully.
