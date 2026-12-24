# Power-limit mode Implementation Plan

**Goal:** implement ADR-0013.
**Spec:** `docs/superpowers/specs/2026-12-24-power-limit-design.md`

**Constraints:** `core/` untouched; `power_limit.py` HA-free; service
calls only; behaviour with the switch off is identical to today.

- [x] 1. `power_limit.py`: `PowerSample`, `LimitDecision`,
  `PowerLimiter.observe(sample)`, `.decide(planned)`,
  `.mark_command(net_charge_w)`. Tests: `tests/test_power_limit.py`.
- [x] 2. `driver.py`: `set_discharge_limit(watts)` on the driver, the
  fleet and the fake; compare-before-write. Tests: driver, fleet.
- [x] 3. `executor.py`: apply the limiter's decision inside a locked
  `tick`; restore the cap on the normal path. Tests: executor.
- [x] 4. HA wiring: subentry field, meter events, 10 s timer, switch,
  number, sensor, translations. Test: `tests/test_power_limit_mode.py`.
- [x] 5. Docs: CONTEXT, spec, README, bench checklist.

**Review focus:** stale battery reading after a command; load
oscillating around the limit; cap left low after switch-off or restart;
UPS on; sensor loss mid-support.
