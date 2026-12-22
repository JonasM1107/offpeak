# Savings: only what Offpeak adds, and the demo home on its real measurements

Approved by Jonas on 22 Dec 2026.

**Why.** The Savings page showed €664 saved in 90 days for the demo home. Two things were wrong:
the "usual" bill had a battery that charged but never gave power back, so the plan was credited
with what any solar battery does anyway; and the home was simulated with a heat pump and a
wallbox it does not have, while its real Fronius measurements were not used.

**Goal.** Saving = the same day, same tariff, same solar and battery, with the devices at better
hours. Solar power, directly or through the battery, never counts as an Offpeak saving.

**Approaches.** (1) Only the real house, small but true numbers: chosen. (2) The real house plus
an invented heat pump and wallbox: larger numbers, partly made up. (3) Compare a dynamic with a
fixed tariff: a different question (offpeak/home_tariffs.py), not a saving from planning.

**Design**
- Battery (home and business): at the usual times it covers whatever solar and wind do not. The
  charge carries over from day to day in a replay, so no day starts with free power.
- Home, without Offpeak: the measured day, billed on the measured grid power.
- Home, with Offpeak: a meter sees the whole house, so a device run is an hour of the day that
  stands out by about that device's power. Only runs found like this are moved. The saving is the
  difference of two calculated days that differ in nothing but the device hours.
- Periods: the last 30, 90 or 365 *measured* days, with their dates.
- Today and the coming days: the home's consumption comes from its forecast, or its last four
  measured weeks when the measurements are too old for a forecast; the sun from the weather.
- Default home: solar, battery, washing machine, dryer, base load. Heat pump and wallbox can
  still be added by hand.
- No measurements (no database, nothing uploaded): the page says it shows an example.

**Not included.** Charging the battery from the grid at cheap hours: Offpeak cannot steer the
inverter.
