# Journeys — drive tracking

Drive tracking fed by the companion app's drive mode. While the phone is
connected to the car's Bluetooth, `DriveService` streams fixes tagged with a
`trip_id` (plus GPS speed and bearing). `modules/journeys.py` stores those
fixes, segments them into trips, and computes per-trip statistics: distance,
duration, and average / max / min / standard deviation of speed.

## Driving behaviour

Each fix may also carry an inertial summary of the interval that ended at it,
and any discrete events the phone detected within it — see the companion app's
`MotionSampler` for how those are produced. GPS answers where and how fast; the
accelerometer answers *how*, which is the part of a drive that position alone
cannot show. From it a closed trip gains harsh braking / acceleration /
cornering counts, peak longitudinal and lateral acceleration, road roughness,
and a smoothness score.

Everything inertial is optional at every level. A phone with no gyroscope
reports no cornering; one with no barometer falls back to GNSS altitude for
climb; one with no motion sensing at all still records a perfectly good
journey, and the behaviour columns stay NULL rather than zero — the distinction
between "smooth" and "not measured" has to survive into the UI, or a trip with
no data reads as a perfect drive.

## Storage

`data/journeys.duckdb` — a database dedicated to this module. DuckDB is
single-writer per file, so journeys must never share a `.duckdb` with any other
subsystem; all access goes through one dedicated worker thread that owns the
connection (one DB, one thread — the project convention). Async callers reach
it via `run_in_executor`.

`_SCHEMA` is split on semicolons by `_open`, so **no SQL comment in that string
may contain a semicolon.**

`_MIGRATIONS` exists because `CREATE TABLE IF NOT EXISTS` is a no-op on a
database that already has the table. A hub that recorded journeys before motion
sensing existed would otherwise keep the old, narrower tables forever and every
insert would fail. The migrations run on every open; `ADD COLUMN IF NOT EXISTS`
makes that idempotent and costs nothing on an already-current database.

## Trip lifecycle

- First fix with an unseen `trip_id` opens a trip.
- The phone stops streaming when the car's Bluetooth disconnects, or when
  activity recognition says it has left the vehicle; there is no explicit "trip ended" call (a network call in `onDestroy` is not reliable). A
  closer loop finalises any open trip whose last fix is older than
  `TRIP_CLOSE_GAP_S`.
- A restart of `DriveService` within that same gap (a head unit dropping its
  Bluetooth link for a moment) carries on with the same `trip_id`. Fixes the hub
  didn't accept are kept on the phone and sent, oldest first, once it does.
- Finalisation computes distance (haversine over consecutive fixes) and speed
  statistics in SQL, resolves start/end places, then marks the trip closed.
  Trips with fewer than `MIN_TRIP_FIXES` fixes are discarded as noise (a
  Bluetooth blip, a parked reconnect).

Speeds are stored and aggregated in m/s (the phone reports GPS doppler speed in
m/s); the UI converts for display. Where the phone sent no speed, a speed is
derived from consecutive fixes as a fallback.

### Reopening a prematurely closed trip

A fix arriving for a trip already marked closed means the closer called it
early: the phone went quiet for longer than `TRIP_CLOSE_GAP_S` — a tunnel, a
dead spot, a spell with no mobile data — and then came back mid-drive. Without
the reopen the trip stays closed forever, every later fix lands in `trip_fixes`
where nothing will ever aggregate it, and the summary is frozen on the handful
of fixes that beat the gap. That is a drive reported as three fixes and zero
miles while the rest of it sits in the table unread.

Reopening is enough to repair it. Finalisation recomputes distance, duration,
speed, behaviour and endpoints from every fix the trip has, so the next closer
pass produces the same answer it would have if the gap had never happened.
This is why the finalising `UPDATE` uses `COALESCE` on the attribution columns
rather than plain assignment — refinalising must not discard an attribution
someone made by hand in between.

A crash mid-drive leaves trips open with no more fixes coming; they are swept
by the first closer pass rather than special-cased, since "no fix for
`TRIP_CLOSE_GAP_S`" already covers it.

## Tuning constants

| Constant | Rationale |
| --- | --- |
| `DRIVE_FIX_INTERVAL_S = 10` | Cadence the hub asks journey-enabled phones to use. At 60 s a bendy road loses real distance and the speed distribution is undersampled; at 10 s both are honest. Served to the phone via `GET /api/presence/users/{id}` so retuning is a hub-side edit. |
| `TRIP_CLOSE_GAP_S = 300` | Comfortably larger than the fix interval so a tunnel or signal gap doesn't split one drive into two. |
| `MIN_TRIP_FIXES = 3` | One or two fixes is a Bluetooth blip or a parked engine-start, not a journey. |
| `TRACK_RETENTION_DAYS = 90` | Raw track points are deleted after this; summary rows are kept. |
| `MAX_PLAUSIBLE_SPEED_MPS = 90.0` | ~200 mph. Above this is a GPS glitch. Such fixes stay in the stored track but are excluded from statistics rather than allowed to poison max/stddev. |
| `STOPPED_SPEED_MPS = 0.5` | ~1.1 mph. GPS speed does not settle to exactly zero, so "stationary" needs a floor rather than a comparison with 0. |
| `MAX_IDLE_SEGMENT_S = 30.0` | Idle time only accrues across gaps no longer than this. A longer gap is lost signal — a tunnel, a multi-storey car park — and counting it as idling would invent minutes of stationary time that never happened. |
| `METRES_PER_HPA = 8.3` | The barometric relation is exponential, but over the few hundred metres a road covers the linear term is accurate to well under a metre, and the phone's sensor noise is larger than the error this discards. |
| `CLIMB_DEADBAND_HPA / _M` | Both sensors are noisy in a way that summing only positive deltas turns into phantom altitude gain — a flat motorway would otherwise "climb" tens of metres an hour. A real gradient clears both comfortably: 2% at 20 m/s is ~4 m (0.5 hPa) per fix interval. |
| `MIN_GRADIENT_SPEED_MPS = 5.0` | ~11 mph. Gradient is a vertical rate divided by a horizontal one, so the divisor shrinking towards zero turns barometer noise into a cliff face. Crawling traffic gets NULL, which the UI can show as unknown; it cannot show a number as wrong. |
| `MAX_GRADIENT_GAP_S = 30.0` | Wider than a fix interval to survive a dropped fix, short enough that the two pressures still describe one stretch of road. |
| `MAX_PLAUSIBLE_GRADIENT_PCT = 25.0` | Steeper is not a public road — the steepest in the country are around a third, and a motorway is under 4. Catches gross artefacts only. The barometer sits in the cabin, so a window or the HVAC opening steps the pressure in a way no hill does, and a step small enough to land inside this range still reads as a hill for one fix interval. A sustained gradient is the trustworthy signal; a single steep sample is not. |
| `MIN_SCORE_DISTANCE_M = 2000.0` | One firm brake on a 500 m drive is not a driving style, but per-distance normalisation would score it as if it were. |
| `SCORE_DECAY_EVENTS_PER_100KM = 100.0` | See [Smoothness score](#smoothness-score). |
| `MIN_LEADERBOARD_DISTANCE_M = 40000.0` | ~25 miles. See [Leaderboard](#leaderboard). |
| `COPRESENCE_*` | See [Co-presence](#co-presence). |

### `NON_VEHICLE_ACTIVITIES`

Activities that are certainly not the car moving. Fixes carrying one are kept
in the table but excluded from every aggregate and from the drawn track — the
walk from a parking space is otherwise distance the driver is credited with,
and the drift while sat in a parked car is a journey that never happened.

`"still"` is deliberately absent: a car at a red light reports it, and dropping
those fixes would delete the idling and stops being measured. Anything
unrecognised, and a NULL from a phone that cannot report at all, counts — the
fix is trusted unless the phone actively says otherwise.

## The SQL

`_FINALIZE_SQL` — distance + speed statistics for one trip, all in the engine.
Consecutive fixes are paired with `LAG`; each segment contributes haversine
metres; the speed sample is the GPS-reported speed, falling back to segment
distance over segment time when the phone sent none. Implausible samples are
excluded from the aggregates (not the table).

`_MOTION_SQL` — driving behaviour from the per-fix inertial summaries. Kept
separate from `_FINALIZE_SQL` rather than bolted onto it: that query is about
the track and this one about the sensors, they fail independently (a phone with
no accelerometer produces all-NULL here and a perfectly good trip there), and
one window function over ten columns is harder to read than two over five.

Roughness is the mean of the per-window RMS values. Averaging RMS values is not
the RMS of the whole trip, but the windows are equal-length by construction
(one fix interval each), which makes the two equal to within the rounding the
phone already applied.

Throughout the altitude maths: **pressure falls as the car climbs**, hence the
reversed subtractions. Descent is summed as a positive magnitude and kept
separate from climb rather than netted into it — a round trip nets to zero,
which says nothing about the road.

`_TRACK_SQL` — the track, with a signed road gradient per fix. Gradient is a
rate over a rate — metres climbed per metre travelled — so it needs no phone
orientation at all. That is the whole reason it is derived this way: gravity
cannot separate a cradle tilted 20 degrees from a hill of 20 degrees, and
asking the driver to mount the phone a particular way would trade away the one
property that makes the rest of this work anywhere.

Gradient is barometric only. GNSS altitude is good to tens of metres, which
over the few hundred metres between two fixes is larger than the height change
being measured; a gradient from it would be noise with a plausible unit
attached. Phones without a barometer get NULL, and the UI says unknown.

### Climb source selection

`_behaviour` prefers the barometer: over the few hundred metres a road covers
it resolves a metre where GNSS altitude is good to tens of them. GNSS is the
fallback for phones without one, and is why climb is reported at all rather
than only for the subset of devices with a barometer. Both directions take the
same source, so a trip cannot report barometric climb against GNSS descent and
appear to gain height it never lost.

## Smoothness score

Slope-weighted harsh events per 100 km, mapped to 0-100 by exponential decay. Exponential
rather than a linear penalty because the interesting difference is at the
smooth end: linear scoring compresses "one event" and "no events" into the same
couple of points while letting a bad enough drive go negative and need
clamping. Decay has neither problem — it is steepest exactly where the drives
being compared usually sit, and approaches zero without ever reaching it.

`SCORE_DECAY_EVENTS_PER_100KM` is calibrated against what the phone's 3.5 m/s²
threshold actually fires on: a motorway run produces almost nothing, an
ordinary urban drive one to four events in ten kilometres, and hard city
driving several times that. At 100 that maps to 90 / 75 / 55 / 25 across the
range, which keeps the resolution where the drives being compared sit. A
smaller constant looks sharper but pushes everyday driving into the fifties, at
which point the number stops distinguishing anything.

The score is a relative indicator of how smoothly a car was driven —
deliberately *not* an insurance-style risk rating, which would need speed
limits, road class and time of day this hub has no access to.

### Slope weighting

The phone reports how the car accelerated; the score is about how it was
driven. On a hill those differ by gravity's component along the road, `g ×
gradient` — about 1 m/s² on a 10% slope, against an event threshold of 3.5.
Brake on a climb with the pedal pressure that gives a gentle stop on the level
and the hill adds its share: the car decelerates past the threshold and an
event is logged that the driver did not make. The same holds for accelerating
on a descent.

`slope_weight` removes the hill's share. For a brake on a climb or an
acceleration on a descent the peak less `g × gradient` is what the driver did,
and the event counts by where that lands:

| Corrected peak | Weight |
|---|---|
| at or above `EVENT_THRESHOLD_MPS2` (3.5) | 1 — harsh without the hill's help |
| between | linear |
| `SLOPE_FORGIVE_BAND_MPS2` (1.0) or more below it | 0 |

The ramp rather than a cut-off at the threshold because the gradient is a
barometric estimate: a cliff would let a fraction of a percent of sensor noise
decide whether an event counts at all.

What it deliberately does not do:

- **Never weighs above 1.** Braking on a descent works against gravity, so the
  driver did more than was measured — but the events that would matter are the
  ones just under the threshold, which the phone never logged. Up-weighting only
  the logged ones would penalise by what happened to be recorded.
- **Unknown is not lenient.** No barometer, or no gradient near the event, is
  weight 1. So is anything inside `LEVEL_BAND_PCT`, which is noise.
- **Cornering and `"harsh"` events are untouched** — lateral acceleration has
  no component along the slope, and an unattributed event has no known
  direction to correct.

The gradient under an event is the mean over the fixes within
`MAX_GRADIENT_GAP_S` either side (`_EVENT_GRADIENT_SQL`), not the one fix it
fell in. A braking event usually ends below `MIN_GRADIENT_SPEED_MPS`, where
that fix has no gradient; and one sample is the least trustworthy form of it.

Each event row keeps its `gradient_pct` and `slope_weight`; the trip keeps
their sum as `weighted_event_count`, which is what `_score` takes. The
`harsh_*_count` columns stay raw — they report what happened, and the
leaderboard's events per 100 km is built from them.

`_rescore_unweighted` runs at open and weighs any closed trip scored before
this existed, so one leaderboard is not ranking two formulas. It can only reach
trips whose events survive the track purge; older ones keep their score, which
for a trip with no events is the same number either way.

`EVENT_THRESHOLD_MPS2` mirrors the phone's `EVENT_ENTER_MPS2`, as the map's red
band does — **change all three together.**

The `"harsh"` event kind is one the phone detected before it had learned the
car's forward axis. It counts toward the total — it was a real excursion — but
cannot be attributed to braking or cornering.

`max_brake` comes out of `MIN(long_peak)`, so it is negative or NULL. It is
reported as the magnitude it is spoken about as ("braked at 4 m/s²").

## Drivers and attribution

A trip is recorded by a phone, not by a person: `user_id` says whose phone was
in the car, which is only the same thing as who was driving when the owner
drove. Pooling every recording user's trips into one score, or crediting a
passenger's phone with the driving, both produce a number that describes
nobody. So attribution is a separate concept — a roster of drivers, one of whom
owns each trip.

A driver may be linked to a presence user, in which case that user's trips are
attributed to them automatically at close; the link is optional so a household
member who carries no tracked phone can still be scored on trips reassigned to
them. `driver_id` stays NULL until someone claims the trip, and unattributed
trips are counted separately rather than folded into whoever happened to be
carrying the phone.

Attribution is automatic where the evidence allows and records how it was
decided, because a guess presented as a fact is worse than no attribution:
`attribution` says which rule fired and `confidence` how far to trust it, so
the UI can mark a trip as needing confirmation rather than silently crediting
the wrong person.

| `attribution` | `confidence` | Set by |
| --- | --- | --- |
| `sole_phone` | `high` | Trip close, when exactly one phone recorded it. High until the co-presence pass finds another phone in the car, which is the only thing that can undermine it: one phone recording means one person known to have been there. |
| `sole_phone` | `medium` | Backfill when a driver is linked to a user. An inference over history rather than an observation of it: trips older than `COPRESENCE_LOOKBACK_S` were never checked for a second phone, so `high` would be claiming more than is known. |
| `copresence` | `low` | The co-presence pass. Several people were in the car and nothing the hub can see says which one drove. |
| `manual` | `high` | Someone who was there said so, which outranks every inference here — and is why the co-presence pass leaves manual attributions alone. |

`_claim_history` attributes a newly linked user's unclaimed trips to the new
driver. Without it a driver created today starts with an empty leaderboard row
while months of their own trips sit unattributed. Only NULL `driver_id` rows
are touched: linking a phone must never take a trip away from whoever is
already credited with it. The claimed count is over journeys only — a collapsed
duplicate is claimed too (it is still that phone's record) but it reaches no
aggregate, so reporting it would promise history that never appears in the
driver's totals.

Deleting a driver unattributes rather than cascades: the trips happened, and
deleting a driver is a statement about the roster, not about the history.

`car_bt_address` identifies the vehicle and never the driver. A household with
one car has every driver sharing that address, so the two facts are independent
by construction: the same car appears under every name on the leaderboard, and
a trip is attributed by who recorded it, not by what they drove. The column is
here for per-vehicle reporting and to key a future learned prior — which must
be conditioned on time and occupancy as well, never on the car alone.

## Co-presence

`trip_id` is minted on the phone, so two journey-enabled phones in one car
record the same physical drive as two unrelated trips. Left alone that
double-counts distance and averages one drive into the aggregate twice. A pass
over recently-closed trips pairs them up by time overlap and endpoints, keeps
one as the journey, and points the other at it through `primary_trip_id` —
duplicates stay in the table (they are that phone's own record) but are
excluded from every aggregate and from the trip list.

The pass runs *after* closing, not before: a pair is only detectable once both
phones' trips have distance and endpoints, and the second one may not have
closed until this same pass.

| Constant | Rationale |
| --- | --- |
| `COPRESENCE_LOOKBACK_S = 6h` | Both phones disconnect from the car within seconds of each other, so their trips close on the same pass or the next one. Six hours is slack for a hub that was down for the afternoon, while keeping the pairwise comparison over a handful of rows. |
| `COPRESENCE_MIN_OVERLAP = 0.6` | One car cannot carry two people along different roads, so a genuine pair overlaps almost entirely; the slack is for the phones starting and stopping their fixes at slightly different moments. |
| `COPRESENCE_ENDPOINT_M = 500.0` | Wide enough for two phones acquiring GPS at different moments as the car pulls away, tight enough that two cars leaving the same house for different places do not pair. |
| `COPRESENCE_DISTANCE_TOL = 0.25` | The same road measured by two phones differs by a few percent through fix timing alone; a quarter is generous and only rules out gross mismatches. Endpoints and timing agreeing while the distances do not means the two phones did not travel the same roads between them. |

Two trips from the *same* user that overlap are a recording fault, not two
occupants — the same phone cannot be a passenger in its own car — and
collapsing them would hide it.

Grouping (`_cluster_drives`) is by similarity to anything already in the group
rather than to a fixed representative, so three phones in one car land in one
group even where the first and last of them pair only through the middle one.
One journey is chosen per group, once: pairwise marking would let three phones
chain A→B→C, and A would resolve to a trip that is not itself a journey.

`_rank` decides which trip survives as the journey — the richer recording wins
(motion data first, then fix count), so the trip that is kept is the one that
can be scored at all. `trip_id` breaks a tie, only so that repeated passes
reach the same answer. A settled group keeps the primary it has: if a third
phone's trip closes later and outranks the current primary, promoting it would
leave the old primary's duplicates pointing at a trip that is no longer a
journey. Only trips still acting as journeys in their own right are candidates,
which is what keeps repeated passes from re-pairing a settled group.

## Leaderboard

`_LEADERBOARD_SQL` is deliberately a `LEFT JOIN` from `drivers`: a driver with
no trips yet is a row of nulls, not a missing name, because "registered but
hasn't driven" is a state worth showing. Duplicates are excluded here as
everywhere — the whole point of collapsing them is that one drive counts once,
for one driver.

Smoothness is distance-weighted (matching the single-driver figure in
`_user_stats`): a two-mile trip's score must not weigh as much as a fifty-mile
one when ranking how someone drives. Overall average speed is total distance
over total time for the same reason — a mean of per-trip means would overweight
short trips.

`MIN_LEADERBOARD_DISTANCE_M` gates ranking. The per-trip score is already
distance-normalised, so a single clean three-mile run scores as well as a
careful month of commuting and would take first place on a leaderboard that
ranked everyone. Drivers below the threshold are listed but unranked — held
back rather than hidden, because "not enough data yet" is the honest reading
and a missing name looks like a bug. Unranked drivers are ordered by how close
they are to qualifying rather than by an unearned score.

`events_per_100km` is shown alongside the score because "3 events in 60 miles"
is checkable in a way that a 0-100 number is not.

Unattributed totals are surfaced so the UI can say how much history is sitting
outside the table; a leaderboard that quietly omits half the driving invites
more trust than it has earned.

## Privacy

Recording is opt-in per presence user (`UserConfig.journeys_enabled`) — this
module persists movement history, which `presence_users.py` deliberately does
not. Raw track points and individual events are purged after
`TRACK_RETENTION_DAYS`; the per-trip summary rows (no coordinates) are kept
indefinitely.

Individual events go with the track rather than with the summary: each one is a
timestamped record of a moment, and the counts that make them worth keeping are
already denormalised onto the trip row.

Events carry no coordinates, so unlike the track they are not behind the admin
gate: "braked hard four minutes in" says how someone drove, which
`presence:read` already sees in aggregate, not where they were.

`_resolve_places` runs outside the DB thread because it consults the presence
and place managers; coordinates leave the database only long enough to be
turned into names, and only the names are written back.

## Drive tab (frontend)

`static/js/drive.js` renders the tab's sub-tabs: **Journeys**, recorded by the
companion app's drive mode; **Drivers**, the roster and leaderboard; **Fuel**, the
cheapest stations near home or a typed postcode; **Price History**, a chart drawn
from the snapshots `modules/fuel/history.py` records at every search (daily median
line over a min–max band); and **Apiary**, the apiary location.

It is an ES module — unlike `presence-settings.js` — because the chart goes
through the shared `chart-utils`/ECharts layer. It still exposes
`window.initDriveTab` for `main.js`'s tab listener.

### Acceleration RAG thresholds

Red is the phone's own event threshold (`MotionSampler.EVENT_ENTER_MPS2`, 3.5
m/s²): above it the sampler logged a discrete event, so the map agrees with the
event list by construction rather than by coincidence. Amber is the approach to
it — firm but not logged — which is the band worth showing a driver, because it
is where a habit is visible before it becomes an event.

**Change these together with the phone's constant, or the two stories stop
matching.**

### Map layers

The trip map colours the route by one quantity at a time, chosen from a picker
above it and remembered across trips (`localStorage`, `zbm-drive-map-layer`):

| Layer | Per-fix source | Scale |
|---|---|---|
| Style | `horiz_peak_mps2`, raised by any logged event | the RAG bands above |
| Speed | `speed_mps` | 0 to the trip's maximum, rounded up to 10 mph (30 minimum) |
| Road | `vert_rms_mps2` | 0 to 2 m/s², widened only if the trip exceeds it |
| Hills | `gradient_pct` | symmetric about level, ±10% widened in 5% steps |

The scales are fitted per trip and rounded out so that the legend has readable
ticks and no value falls off the end. The cost is that a colour is not
comparable between two journeys — the legend, redrawn for each, is what says
what it means. Road is the exception: its floor of 2 m/s² keeps a smooth trip
from being stretched across the whole ramp and reading as a rough one.

A missing value is grey on every layer and never the low end of a scale: no
speed is not a standstill, and no barometer is not a level road.

Under the map, a timeline plots the same quantity against minutes into the trip
in the same colours. Pointing at it marks that moment on the map. That listener
is on the chart's container rather than the ECharts instance, because
`chart-utils` re-creates the instance on a theme change.

Three groups of pin, each with a toggle that appears only when the group is
non-empty:

- **Harsh events** — as logged by the phone, placed at the nearest fix in time.
- **Peaks** — the fixes that set the trip's peak braking, acceleration and
  cornering figures. Shown however gentle: a smooth drive has no events to pin,
  and "where was my hardest stop" still has an answer.
- **Stops** — one per moving→stopped transition, with the idling that followed.

**Terrain.** Speed, braking and acceleration are read against the slope the
car was on, from the same per-fix `gradient_pct`. A fix is uphill or downhill
beyond `LEVEL_BAND_PCT` (2%) and level inside it — barometer noise alone
reaches a percent or so, and calling that a hill would put every flat road in
two classes at once.

- **By terrain**, under the timeline: average speed, distance, peak braking,
  peak acceleration and harsh-event count for each of uphill, level and
  downhill. Distance is speed × interval, the horizontal measure the gradient
  itself was derived from. Fixes with no gradient — below
  `MIN_GRADIENT_SPEED_MPS`, or no barometer — belong to no class, and the time
  left out is stated rather than folded into "level".
- **Shading** on the timeline behind every layer but Hills: sustained climbs
  and descents, so a drop in speed can be read against the hill under it. A run
  needs two consecutive fixes, for the reason given under
  `MAX_PLAUSIBLE_GRADIENT_PCT`: one steep sample is not a trustworthy hill.
- **Hover text and pins** carry the slope at that fix.

The figures shown are the car's own acceleration: the phone removes gravity
before it measures them (`MotionSampler`). How much of one the driver caused is
a separate question, answered for the score under *Slope weighting* above; an
event forgiven there says so on its badge and its pin.

The scales, stop detection and peak location live in `static/js/drive-track.js`,
which has no DOM dependency and is tested under node
(`tests/frontend/js/test_drive_track.mjs`). Its `STOPPED_SPEED_MPS`,
`MAX_IDLE_SEGMENT_S` and `MAX_PLAUSIBLE_SPEED_MPS` mirror `modules/journeys.py`
so the pin count equals the trip's `stop_count` — **change them together.**
Standing time before the first movement has no transition and so no pin, which
is why the pins' idling can sum to less than the trip's.

### Live view

A drive in progress shows above the journeys table as a **Driving now** card:
current speed, the road under the car (climb, descent or level), distance and
time so far — and, for an administrator, the same map, layers, pins, timeline
and terrain breakdown as a finished trip, drawn from the track so far with a
marker at the car and a **Follow** toggle that drops out when the map is
dragged.

`GET /api/journeys/live` lists open trips with their totals and the newest
fix's speed. It carries no coordinates, so it sits at `presence:read` with the
other aggregates; the track comes from `GET /api/journeys/{trip_id}`, which
serves an open trip as readily as a closed one and keeps its admin gate. The
"road now" gradient is the mean over the fixes of the last
`MAX_GRADIENT_GAP_S`, as for events: the newest fix has none in slow traffic,
and the hill has not gone because the car slowed on it. A trip under
`MIN_TRIP_FIXES` is not listed — the closer would discard it as a blip.

Polled every 10 s, not pushed: that is the phone's fix cadence, so a poll is as
live as the data, and there is no socket to re-establish when the hub restarts
mid-drive. Polling stops while the page or the Journeys pane is hidden. The
view is only as current as the phone's uplink — fixes spooled through a dead
spot arrive together when signal returns, and past 45 s without one the card
says so rather than showing a stale position as the present one.

Two phones in one car are one card, named for both occupants rather than for a
driver — the same position [Co-presence](#co-presence) takes at close, and by
the same test (`_same_drive`), applied to the drive so far. Two adjustments
make it hold mid-drive. The trips are compared as they stood at the moment
both have reached, so one phone's fixes arriving late does not read as its car
being a mile behind; that costs the distance check, which is only known for a
whole trip. And the phone the card follows is chosen by motion data then
earlier start, not fix count, which would swap phones from poll to poll. A
phone that joins far from where the other started fails the start-point test
and stays its own card, as it would stay its own trip.

Cards update in place, so the map keeps its zoom, layer and toggles between
polls; pins and the route are rebuilt from the whole track each time, because
a peak moves when a harder one is set. When a trip leaves the live list the
journeys are refetched and it appears in the table as a closed trip. Nothing
is scored while the drive is open: slope weights and the smoothness score are
computed at close.

### Interaction details

- The **driver picker** is present on every trip, not only low-confidence ones.
  Correcting a confident wrong guess is exactly the case where the score is most
  misleading, and hiding the control behind the hub's own certainty would make
  that the hardest one to fix.
- The **coaching note** gives one sentence on what to work on, from whichever
  event kind dominates. The counts alone say what happened; this says what to do
  about it, which is the point of showing them. It is withheld below three
  events — two hard stops on one trip is traffic, not a habit, and advice given
  on that evidence teaches drivers to distrust the rest of it.
- **Trip detail** is fetched once per trip per page load; the markup and Leaflet
  instance stay in place so collapsing and re-expanding a row costs nothing.
  Every trip map must be torn down before the host's `innerHTML` is replaced —
  Leaflet attaches listeners to `window` and `document`, not only to its
  container, so dropping the markup alone leaves those live.

## Fuel price history

`modules/fuel/history.py` persists what the fuel-price feeds said, and when we
asked.

The `uk-fuel-prices-api` package holds retailer data only in memory, and most
retailers publish just a daily number with no archive: once tomorrow's price
replaces today's, today's is gone. This module snapshots every station returned
by a Drive-tab query into DuckDB, so price trends — "is this station creeping
up?", "cheapest E10 seen this month" — become answerable.

**Storage.** `data/fuel_prices.duckdb`, a database dedicated to this module,
with all access through one dedicated worker thread that owns the connection.
DuckDB is single-writer per file, so this must never share journeys' or
telemetry's database.

**Dedupe.** Retailer feeds update roughly daily, but users may search many times
a day. One row per `(region, site_id, fuel, feed day)` — re-recording the same
feed value is a no-op, so history growth is bounded by stations × fuels × days
regardless of how often anyone searches.

**Region.** `region` is part of the key rather than a label beside it, because
site IDs are only unique within a feed: France, Spain, Italy and Germany all
number their stations, and a German site 4711 would otherwise overwrite a French
one. Each row also carries the `currency` it was recorded in, and every query is
scoped to a single region — a median taken across two currencies is not a number
that means anything. `/api/fuel/history/status` reports a per-region row count
alongside the active region's, so a region change that empties the trend chart
reads as a change of scope rather than as data loss.

A database written before regions existed is migrated on first open. The
project's usual convention is `ADD COLUMN IF NOT EXISTS` (see
`modules/journeys.py`), but that cannot change a primary key, and the key is
exactly what has to change — so this one rebuilds the table and copies the rows
across in a single transaction, stamping every existing row `GB` / `GBP`. Those
were the only sources this project ever had.

**Units.** Prices are stored the way a provider hands them over: in the region's
major currency unit, per litre or per US gallon. Whether that is how they are
*shown* is `display_scale` in the units block the API returns — the UK quotes
pence, so its rows are pounds and its display is `139.9p`. Nothing downstream
converts on its own; the one place a scale is decided is the provider.

**Privacy.** Rows describe petrol stations, not people. Where the user searched
from is deliberately **not** stored — only which stations came back, and their
prices.

## API and scopes

`routes/journey_routes.py` mirrors the presence scope model:

| Scope | Grants |
| --- | --- |
| `presence:read` | trip summaries, driving events, and aggregate stats — no coordinates |
| `admin` | additionally the raw track points, and deletion |

Track coordinates cross the same privacy boundary as the live presence map, so
they are gated the same way: `presence:read` tells you someone drove 12 miles at
an average of 31 mph; pinning the route to streets is an administrator's
capability.

**Driving events sit on the `presence:read` side of that line deliberately.**
They carry a time, a kind and a magnitude but no position, so they say how the
car was driven and not where — the same class of fact as the average speed and
harsh-event counts already in the summary, at finer resolution.

The driver roster and the leaderboard read at `presence:read` for the same
reason. *Editing* them is `admin`: attributing a drive to someone decides whose
record it lands on, which is a claim about a person rather than a view of one.

## Fuel prices

`modules/fuel/service.py` finds the cheapest fuel near a location from two
sources, tried in order.

**Fuel Finder** (`modules/fuel/providers/uk_fuel_finder.py`) is the government's statutory
service. The Motor Fuel Price (Open Data) Regulations 2025 require forecourts
to publish a price change within 30 minutes, which is both why it is preferred
and why the refresh interval is 30 minutes rather than a guess. It is an OAuth2
client-credentials API over two endpoints — `/api/v1/pfs` for sites and
`/api/v1/pfs/fuel-prices` for prices — joined on `node_id`. Neither documents a
geographic filter, so the snapshot is national and the radius is applied
locally; that is also why it is cached.

Two things about the token exchange are worth knowing, because the portal's
general "API Authentication" page describes neither and the published OpenAPI
spec is what the server implements. It is `POST
/api/v1/oauth/generate_access_token` with a **JSON** body of `client_id` and
`client_secret` — not a form-encoded `client_credentials` grant, and no scope —
and the token comes back **nested under `data`**, alongside a 48-hour refresh
token. Reading `access_token` off the top level yields nothing from a 200 that
plainly worked.

Both collections are paged by a required 1-indexed `batch-number`, 500 rows a
batch, returned as bare JSON arrays with no envelope, total or next link — so a
short batch is the only end-of-data signal there is.

Credentials are per-operator and never ship with this project. They are entered
in Settings → APIs → Fuel and stored in `config/secrets.yaml`
(git-ignored, chmod 600), or supplied as `ZMM_FUEL_FINDER_CLIENT_ID` /
`ZMM_FUEL_FINDER_CLIENT_SECRET`, which take precedence. They deliberately do
**not** live in `config.yaml`, which is tracked in git — a secret pasted there
is a secret pushed to the remote, and the client says so loudly if it finds one.
Nothing about them reaches the phone: the Android Auto screen asks its own hub,
never the API.

**The retailer open-data feeds** remain the fallback, reached via the
[`uk-fuel-prices-api`](https://www.gov.uk/guidance/access-fuel-price-data)
package when Fuel Finder is unconfigured, unreachable or empty. That package
fetches ~15 retailer JSON feeds (Asda, Tesco, BP, Shell, …) and
holds them in memory with an hour's cache; most retailers only refresh daily, so
that cadence loses nothing. `/api/fuel/status` reports which of the two actually
answered, because the two can disagree and "why is this price different" starts
there.

Both sources present the same station shape, so everything downstream is source
agnostic. This module wraps whichever is live with a refresh guard (one
refresh at a time, with callers sharing the result), place → coordinates via
the shared geocoder in `modules/geocode.py`, and "best nearby" queries: stations
within a radius selling the wanted fuel, sorted cheapest first, each with a
Google Maps link built from its brand and postcode (or address, where the feed
has no postcode) so a phone can navigate to the winner in one tap.

The geocoder replaced postcodes.io, which was UK-only and validated its input
as two to eight alphanumerics — a rule that rejects valid French and German
postcodes. It searches whatever postal datasets are installed locally before
falling back to OpenStreetMap, and is told the active region's country so a
short code resolves in the right one. That fallback is forced on for fuel
regardless of `geocode.online_fallback`: this lookup has always left the hub,
so honouring an opt-in written for the map picker would withhold a lookup the
user is explicitly asking for.

Prices are re-fetched on demand, but each query's results are also snapshotted
into [fuel price history](#fuel-price-history) — the feeds publish only today's
number with no archive, so anything not recorded at query time is gone tomorrow.

### Fuel API

Centre resolution, in order of preference:

1. an explicit `?q=` — a postcode or a place name, resolved by the geocoder.
   `?postcode=` is still accepted as an alias
2. an explicit `?lat=` and `?lon=`, which is what the car screen sends
3. the home's one position ([location.md](location.md))

Prices themselves are public open data; the location the query centres on is
not. That is why the fallback is the home location every household member
already knows, and why any authenticated user may query while nothing about who
asked is stored.

### Region

Which country's feed answers is `location.country` in config.yaml, with
`location.subdivision` for countries that publish fuel prices per state rather
than nationally. `modules/fuel/registry.py` maps a region key to a provider;
`modules/fuel/base.py` defines what a provider has to supply, and carries the
two shapes they come in — a national bulk download filtered locally, which is
what the UK sources are, and a per-location query, which is what an API with a
radius cap and a rate limit forces.

`location:` is deliberately not inside `fuel:`. The hub has one place, and a
second latitude in a second block is how two settings start disagreeing. The
home's position lives in `location:` and nowhere else; an older
`weather.latitude/longitude` is moved there on first boot
([location.md](location.md)).

### Regions available

| Region | Source | Shape | Key | Notes |
| --- | --- | --- | --- | --- |
| GB | Fuel Finder, then the retailer feeds | national download | yes | the original pair, unchanged |
| DE | Tankerkönig, over MTS-K | radius query | yes, free | 25 km cap, one request a minute |
| ES | Ministerio price register | national download | no | comma decimals throughout |
| FR | *flux instantané* | national download | no | no brand names in the dataset |
| IT | Osservaprezzi Carburanti | national download | no | two CSVs joined on `idImpianto` |
| AU-NSW | FuelCheck (also covers the ACT) | radius query | no | one request per grade, fetched together |
| AU-QLD | Fuel Price Reporting | national download | yes | prices in tenths of a cent |
| AU-WA | FuelWatch | national download | no | tomorrow's price is already fixed |
| US | EIA weekly retail prices | **area average** | yes | not a station list — see below |

Each carries its own grade codes, currency and attribution, so nothing above the
provider needs to know which country answered. The keyless feeds work the
moment the country (and, for Australia, the state) is set.

Three things the data forced, worth knowing before reading those adapters. Spain
writes decimals with a comma, and `1,599` read as an English number is silently
three orders of magnitude wrong — the kind of error that arrives looking like a
plausible price. France publishes coordinates as integers scaled by 100000 and
writes an absent price as the literal string `None`. Italy prices most fuels
twice, self-service and served, for about half its stations; the self-service
price is preferred, because showing the served one beside a competitor's
self-service price makes a station look dearer than it is.

Australia reports per state rather than nationally — fuel price reporting is
state law, and Victoria and South Australia run no scheme at all — so
`location.subdivision` picks between `AU-NSW`, `AU-QLD` and `AU-WA` and there is
no national key to fall back to. All three quote cents at the pump, which is why
they display in minor units the way the UK does.

Each has its own trap. Queensland publishes prices in *tenths* of a cent, and
uses `9999` in the price field to mean "unavailable" rather than "expensive".
Western Australia's 24-hour rule fixes tomorrow's price today and publishes
both; only today's is offered, because a cheapest-first list built from
tomorrow's numbers would send someone to a station that is dearer when they
arrive. New South Wales answers for one grade per request, so the grades are
fetched concurrently and merged, and it lists EV charging at a price of zero,
which would otherwise sort to the top as free petrol.

NSW is served by the `FuelCheckApp/v1` endpoint the official mobile app uses:
it needs no credentials, which is the whole reason it is preferred. The
supported alternative is `FuelCheck/v2` behind OAuth on the OneGov gateway, and
if the app endpoint is ever closed that is where to go — only `_fetch_nearby`
would change.

France also demonstrated why `BulkSnapshotProvider` rejects a shrunken snapshot:
one request during testing returned 930 stations instead of 9,677, with an HTTP
200. "Stale beats empty" does not catch that — a truncated body is not an empty
one — so a national feed that loses more than half its stations between polls
keeps the previous snapshot and logs why. Half a country reads to a user as "no
station near you", which is worse than data a few minutes old.

### Writing a provider

A region is one class in `modules/fuel/providers/`, registered in
`modules/fuel/registry.py`. It declares what it is and implements one method:

| Field | Meaning |
| --- | --- |
| `region`, `label` | the registry key (`GB`, `DE`, `AU-NSW`) and its display name |
| `grades`, `default_grade` | the region's own grade codes → labels; nothing maps them onto UK ones |
| `currency`, `currency_symbol` | ISO 4217 and how to show it |
| `volume_unit` | `L`, or `gal_us` for the United States |
| `distance_unit` | `km`, or `mi` where road signs are in miles |
| `display_scale`, `display_decimals` | `minor` (pence, cents) or `major` (euro, dollars) at the pump, and how many places |
| `station_level` | false where the source publishes an average, not stations |
| `needs_credentials`, `attribution` | whether it needs a key; the licence line the Drive tab shows |

`nearby(lat, lon, radius_km)` is the one abstract method. A national download
subclasses `BulkSnapshotProvider` and implements `_fetch_all()`: the base holds
a TTL-guarded snapshot under a lock, filters it by haversine, and keeps the
previous snapshot when a fetch returns less than half of it. A per-location API
subclasses `RadiusQueryProvider` and implements `_fetch_nearby()`: the base
caches by rounded coordinates, enforces a minimum interval between calls, and
clamps the radius to the class's `max_radius_km`.

Each provider normalises its own prices inside its fetch, to the major unit
per litre or gallon, because it knows its source's unit. Nothing infers a
scale from the numbers: the median-above-20 test that decides whether the UK
Fuel Finder feed is in pence (its spec does not say) is UK-shaped, would read
Australian cents as pence and American dollars as pounds, and stays in that
one adapter. The station dict is the same for every provider (`site_id`,
`brand`, `address`, `postcode`, `latitude`, `longitude`, `last_updated`, and a
key per grade), so the service and the history writer never know which
country answered.

A new adapter needs a captured upstream payload in `tests/fuel/fixtures/` and
a test asserting the normalised station dict: the grade mapping, the price in
major units, and a plausible magnitude for its volume unit (that bound is what
catches comma decimals and cents read as units). `tests/fuel/live_check.py
<REGION>` then proves it against the real service from a known coordinate, to
be spot-checked against the provider's own site. A provider that cannot reach
its host must leave the Drive tab on stale data or a clear "unavailable",
never an error page.

### The car screen

`android/.../car/FuelScreen.kt` renders whatever the hub tells it. `/api/fuel/nearby`
carries the units block, the region's whole grade list and `station_level`, so
the phone decides nothing about what a price means — it formats what it is
given. That matters more in a car than in a browser: a driver glancing at
"159.9p" when the pump says "1,599 €" has been told something false at exactly
the wrong moment.

The grade list rides along on the nearby response rather than being fetched
separately, and is cached in `Prefs`, because the head unit cycles grades with a
tap: the list has to be in hand before the first request of a drive. A grade
left over from a region change is swapped for one the new region sells instead
of failing every lookup until the driver taps past it.

A region with no station-level prices gets one line saying so rather than a pin
in the middle of a state. There is nowhere to navigate to.

The UK's `distance_unit` is miles, not kilometres — UK road signs are in miles,
and the Journeys pane on the same web tab always showed miles. Fuel showing
kilometres was the odd one out, and the car screen had been quietly overriding
it all along.

Tests for all of this live in `tests/fuel/` — `run_all.py` for the offline
suite, `live_check.py` to prove an adapter against the real service, and
`check_android.py` for what can be checked in the Kotlin without a JVM. See that
directory's README.

### The United States is not a station list

Every other region here rests on a law requiring retailers to publish their
prices. The United States has no such scheme, and no free station-level feed
exists as a result. What the EIA publishes instead is a **weekly average** — for
the nation, for each PADD region, for nine states and for ten cities.

So the US provider declares `station_level: False` and returns one record: the
average where you are. The Drive tab branches on that and shows a figure instead
of a cheapest-first table, drops the radius slider, and says plainly that there
is nowhere to navigate to and that the number can be a week old. Presenting an
average as though it were a forecourt would be a lie about what the number is.

Coverage thins as it gets local. Nine states have their own series; every other
state falls back to its PADD region — the Rocky Mountain district is six states
— and failing that, to the national figure. `area_for_state` is written as that
fallback chain because the honest answer for Wyoming is "the Rocky Mountains",
not "no data".

It is also the one region priced by the **US gallon** rather than the litre,
which is why `volume_unit` exists at all. The number is never converted, only
labelled — and it is why the tests' plausibility bounds follow the unit rather
than the currency: American diesel was $5.65 a gallon when this was written,
which a per-litre ceiling would have flagged as a parsing bug.

If a commercial station-level US feed is ever bought, it drops in beside this as
an ordinary provider and nothing else changes.

`GET /api/fuel/regions` lists what is available, what is configured, and a
`detected` country reverse-geocoded from the hub's coordinates. That last one is
only ever a suggestion: picking a country changes which currency prices are
quoted in, and a hub near a border would otherwise silently switch. Applying it
takes a deliberate `POST /api/fuel/region`, which writes through the
comment-preserving writer in `modules/config_yaml.py` and then resets the
cached service, because credentials and the region are read when a provider is
constructed.
