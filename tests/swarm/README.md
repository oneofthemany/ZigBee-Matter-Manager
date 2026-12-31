# Swarm Intelligence tests

    python3 tests/swarm/run_all.py

Plain scripts, no framework — matching `tests/fuel`. Each module exposes `run()`
returning a `Checker`; `run_all.py` drives them and exits non-zero on failure.

| Module | Covers |
|---|---|
| `test_resolver.py` | One device reduced to offers: capability folding across the three legacy vocabularies, sniffing, contact polarity, boolean coercion, command gating |
| `test_network.py` | The whole swarm: room indexing, coverage counts, and the ranked wiring between devices |
| `test_virtual.py` | The house-scope inputs that are not devices: the computed flags, and that a missing reading is dropped rather than published as zero |
| `test_stigmergy.py` | Pattern schema and validation, plus a check that every shipped pattern references a real offer |
| `test_suggestions.py` | Matching, condition-vs-prerequisite placement, parameter overrides, what varies, and wiring-based deduplication |
| `test_offers.py` | The `offer` step: validation, the accept/decline lifecycle, expiry, the double-tap, and the cap |
| `test_multi_source.py` | Conditions naming their own device, joined by Match ALL/ANY — validation, evaluation, zones, and the swarm code that walks them |
| `test_sustain_and_groups.py` | Sustain re-check timers, and one-level condition groups |
| `test_cooldown_deferral.py` | A change inside the cooldown re-read when it ends, rather than dropped |
| `test_run_modes.py` | restart / single / queued / parallel, including the restart race |
| `test_change_and_offline.py` | Change and trend operators, and the offline condition — minutes, the hub's verdict, and negation |
| `test_templates_and_repeat.py` | Live values in message text, and the repeat step |
| `test_final_gaps.py` | Run now, webhooks, startup, snapshot/restore, dates, persisted rule state, single-rule import |
| `test_swarm_expansion.py` | The swarm using the whole engine: trend, silence and hub offers; collect, exclude, sustain, run modes and literal markers; every shipped pattern built, validated and saved through a real engine against a larger house; several run end to end |
| `test_swarm_workers.py` | Workers as offers, templates and proposals, the hub's clock and sun, the uncapped house-wide trigger, parallel collected actions; suggestions applied through a real engine and worker manager, and through the API with rollback |
| `test_real_house.py` | Every device shape from a live household, including the binding-cluster artefacts that made door sensors switches and motion sensors lights |
| `test_daylight_lights.py` | Lights at dusk with no lux sensor: the daylight estimate, the pattern, and the rule through the engine |
| `test_alike_targets.py` | Alike lights as one suggestion, and a group standing for them |
| `test_light_targets.py` | Light suggestions naming lights only, and brightness on each target's own scale |
| `test_diagnostics.py` | Every finding the triage report can raise, and the per-pattern explain trace |
| `test_own_light.py` | A rule's own light not failing its darkness check, and the rules that hold leaves alone |
| `test_api.py` | The HTTP surface, driven through Starlette's `TestClient`, including the applying path |
| `js/test_sentence.js` | The shared humanizer — contact polarity, outlets, zones, commands, sequences, and a whole rule as one block |
| `js/test_editor.js` | The rule editor's crowding fixes: attribute option labels, and the zone note landing on one step rather than every one |
| `js/test_swarm_suggest.js` | The chooser's browser code, sliced out of the shipped `.js`: pairing-to-rule conversion, escaping, and the source-device guard |
| `js/test_swarm_suggestions.js` | The Suggested sub-tab: filters, grouping, parameter coercion and fields (numbers, colours, times, month-days), card escaping |

`test_api.py` is skipped where fastapi is not installed, and the `js/` tests where
node is not; the others need nothing beyond the standard library. `test_api.py` covers the one mutating route, so it
is worth installing fastapi into a scratch venv rather than leaving it skipped:

    python3 -m venv /tmp/venv && /tmp/venv/bin/pip install fastapi httpx
    /tmp/venv/bin/python tests/swarm/run_all.py

No test touches the network, a database,
or a real radio — `harness.py` builds fake devices in the four shapes the
resolver has to cope with (Zigbee capabilities object, Matter list accessor,
duck-typed provider, presence user).

## What the fake network is for

`harness.sample_network()` is a small house — a hallway with a radar, a light
and a door contact; a lounge with a plug and a TRV; a Nuki lock; two people. It
exists so the ranking and matching assertions mean something: the tests check
that the pairing everyone would choose by hand is the one that comes out on top,
and that the hallway radar produces the hallway rule, without either being
written down anywhere in the source.
