# Power-limit mode — design

Approved by the owner 2026-12-24, with one addition: charge when below
the limit. Behaviour, approaches and trade-offs are recorded in
[ADR-0013](../../adr/0013-power-limit-mode.md).

**Goal:** keep grid import at or under a chosen value, spending only the
excess from the battery and refilling it from the spare power.

**Non-goals:** changing the planner, guaranteeing against sub-10 s
spikes, enforcing a run-time SoC floor.

**What the user sees:** `Power limit mode` switch, `Power limit` number,
and a `Power limit support` sensor (W being covered) with `status`,
`house_load_w`, `limit_w`, `shortfall_w`.

**Builder's calls:** 60 s release window, 100 W minimum charge, 120 s
sensor timeout, 5 s ramp allowance.
