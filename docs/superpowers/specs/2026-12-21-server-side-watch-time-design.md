# Server-side watch-time counting — design

- **Date:** 2026-12-21
- **Base commit:** `65e3cc7` (v1.33.0). All line numbers below refer to it.
- **Status:** approved by Peter, 2026-12-21. Amended the same day after the
  implementation review: see [Amendments](#amendments-after-the-implementation-review)
  at the end, which replace rules R9 and R12, lift one non-goal, add one
  index (A4) and raise the check-in rate limit to 300 a minute (A6). Where an
  amendment and the text above it disagree, the amendment is what was built.
- **Size:** medium. About 90 lines of server code, about 120 lines of player JavaScript changed, about 200 lines of tests. No database change as designed; the amendments add one index.

## How to use this document

This is a self-contained brief for whoever implements the change. Every product
decision is already made and stated here. Anything deliberately left open is
listed under [Left to the builder](#left-to-the-builder). You do not need the
conversation that produced it.

## Why

BrainRotGuard promises daily time limits and scheduled hours. Today the amount
of time watched is counted by JavaScript in the child's browser and reported to
the server, which adds whatever number arrives. Four faults follow, all
confirmed by reading the code:

1. **Dropped reports are free time.** `sendHeartbeat()` zeroes its counter
   before the request resolves, and failures are swallowed
   (`web/templates/watch.html:494-500`, `:526-545`). Any response other than
   403 is ignored, so a 400, 401, 429, 5xx or network error leaves the video
   playing uncounted.
2. **Two tabs defeat it.** `/watch/{id}` stores the video in the cookie session
   (`session["watching"]`, `web/routers/watch.py:127`), which every tab shares.
   Opening a second video makes the server reject the first tab's reports with
   400 `not_watching` (`watch.py:169`), which the page ignores. The first video
   then plays uncounted, past the limit and past the schedule.
3. **Videos with no limit are never counted or cut off.** The per-second
   counter runs only when the video has a time limit (`tickCountdown`,
   `watch.html:422-425`, started at `:298` only `if (hasTimeLimit)`), and
   reports are skipped while the counter is zero (`:495`). A video in an
   unlimited category, or any video when no limits are set, logs no watch time
   at all: it is missing from `/watch`, `/logs` and the activity page. And
   because the schedule cutoff reaches the page only in a report's response
   (`watch.py:181-183`), such a video keeps playing after the schedule closes.
4. **Pausing erases time.** A report arriving less than 8 seconds after the
   previous one is credited as 0 (`watch.py:191-192`). Each pause loses the
   seconds since the last 10-second report, and pausing every few seconds
   counts almost nothing.

## Goals

- **G1.** The server measures watch time from its own clock. No number supplied
  by the browser is ever added to the watch log.
- **G2.** Fail closed. If the player cannot get a check-in accepted for 25
  seconds, playback pauses until it can.
- **G3.** Every video that plays is counted, and is stopped mid-play by the
  schedule closing, the limit running out, or the parent revoking it, whether
  or not it has a time limit.
- **G4.** Each open player is counted on its own. Opening another video never
  switches off counting for the first.
- **G5.** Counted time is within about a second per play/pause cycle in normal
  use, and is never over-counted by more than 30 seconds per interruption.

## Non-goals

- Defending against a child who rewrites the page with developer tools or opens
  the embed URL directly. See [the constraint](#constraint-what-the-server-can-know).
- Any database schema change. `watch_log` stays the ledger, with its current
  columns.
- Any change to how limits, schedules, bonus time or per-day overrides are
  resolved (`web/helpers.py:178-304`), or to Telegram messages.
- A one-screen-at-a-time rule, a "watching now" view, or a remote stop button.
- A JavaScript test harness. The repo has none; the player is checked by hand.
- A version bump. Leave `version.py` alone.

## Anti-goals

These would make the change a failure even if the goals are met:

- A brief network blip (under 25 seconds) interrupts the child or costs them
  time they did not watch.
- A child is charged for time the video was paused, buffering, or the tablet
  was asleep, beyond the 30-second bound in G5.
- A page that was already open during the upgrade breaks. Old pages must keep
  working until they are reloaded.
- A server restart mid-video ejects the child from the video.

## Constraint: what the server can know

The video streams straight from YouTube to the tablet inside a cross-origin
iframe. The server never sees playback; it knows only what the page tells it.
"Server-side counting" therefore means two things working together: the server
times the gaps between check-ins from a page that says it is playing, and the
page stops itself when check-ins are not accepted.

A child who edits the page's JavaScript, or loads the embed URL in another
browser, can still watch unmetered. That is inherent to playing YouTube embeds
in a browser and is what device lockdown is for (`docs/setup.md`, step 5). This
change targets the ways time goes uncounted without any tampering: flaky
networks, second tabs, pausing, unlimited categories, server restarts.

## Approaches considered

| | Approach | Trade-off |
|---|---|---|
| A | **Patch the browser's counter.** Keep client-reported seconds; stop dropping failed reports; count without a limit; stop on rejection. | Smallest change (about 60 lines). The browser stays the source of truth, so G1 is not met, and faults 2 and 4 need separate workarounds. |
| **B** | **Server clock with a fail-closed player.** The page reports only `playing` / `paused` / `ended`; the server credits wall-clock time between check-ins; the page pauses when check-ins fail. State is one small in-memory map. | **Chosen.** Meets all five goals with no schema change. State is lost on restart, which costs at most one 10-second interval. |
| C | **Play sessions in the database.** As B, but each play is a row with start and stop times, and totals are derived from sessions. | Survives restarts exactly and would support "watching now" and a remote stop later. Needs a migration and changes to all five report queries that read `watch_log`. Too much for the faults being fixed; B does not block doing it later. |

Also rejected: a WebSocket or server-sent-events presence channel (more moving
parts and worse on old tablets than polling, which the app already uses for the
pending page); and proxying or downloading video through the server (a
different product; see upstream issue #40).

Peter handed over the how; B is the author's pick.

## Design

### Overview

The existing endpoint `POST /api/watch-heartbeat` is kept, with a new meaning.
Call each request a **check-in**.

```
player page                                   server
-----------                                   ------
video starts  ── check-in {state: playing} ─▶ remember (profile, video): playing at T0; credit 0
every 10 s    ── check-in {state: playing} ─▶ credit (now − last), remember now
                                              then check schedule and limit
              ◀─ 200 {remaining: 1740} ─────
pause         ── check-in {state: paused}  ─▶ credit (now − last), remember: not playing
no 200 for 25 s while playing → page pauses the video and shows "Connection lost"
```

### Timing constants

| Name | Value | Side | Meaning |
|---|---|---|---|
| `CHECKIN_INTERVAL` | 10 s | page | cadence while playing (unchanged from today) |
| `CHECKIN_TIMEOUT` | 8 s | page | abort a hung request so it counts as a failure |
| `WATCHDOG` | 25 s | page | pause if no accepted check-in for this long while playing |
| `RETRY_INTERVAL` | 5 s | page | cadence while the "Connection lost" cover is up |
| `MAX_CREDIT_GAP` | 30 s | server | most time credited for one gap between check-ins |
| `STALE_AFTER` | 120 s | server | a previous check-in older than this is ignored |

They must keep this order: `CHECKIN_TIMEOUT < CHECKIN_INTERVAL < WATCHDOG <
MAX_CREDIT_GAP < STALE_AFTER`. Two failed check-ins in a row (at 10 s and 20 s)
are invisible to the child; the watchdog trips at 25 s. `MAX_CREDIT_GAP` sits
just above `WATCHDOG` so that everything actually watched during a blackout is
credited when the connection returns, with 5 seconds of slack for latency.

### Server: `WatchMeter` (new file `web/watch_meter.py`)

A small class with no I/O and no clock of its own, so it can be unit-tested
with explicit times.

```python
MAX_CREDIT_GAP = 30.0
STALE_AFTER = 120.0

class WatchMeter:
    def check_in(self, profile_id: str, video_id: str, playing: bool, now: float) -> int:
        """Record a check-in; return whole seconds to add to the watch log."""
```

Rules for `check_in`, keyed on `(profile_id, video_id)`:

1. Look up the previous entry: `last_seen`, `playing`, `carry` (a float of
   fractional seconds not yet returned).
2. If there is no previous entry, or `now - last_seen > STALE_AFTER`, credit 0
   and start with `carry = 0.0`.
3. Otherwise, if the previous entry was `playing`, add
   `min(max(now - last_seen, 0.0), MAX_CREDIT_GAP)` to `carry`. If it was not
   playing, add nothing.
4. Return `int(carry)` and keep the remainder in `carry`.
5. Store `(last_seen=now, playing=playing, carry=remainder)`.
6. At most once every `STALE_AFTER` seconds, delete entries whose `last_seen`
   is older than `STALE_AFTER`, so the map cannot grow without bound.

No lock is needed: the only caller is an `async def` route, which runs on the
event loop.

### Server: wiring (`web/cache.py`)

In `init_app_state` replace the two heartbeat lines (`web/cache.py:93-95`,
`state.last_heartbeat` and `state.heartbeat_last_cleanup`) with:

```python
state.watch_meter = WatchMeter()
state.watch_clock = time.monotonic   # injectable so tests can control time
```

The route must read the clock as `state.watch_clock()`. Tests replace
`app.state.watch_clock`. Do not have tests monkeypatch `time.monotonic`
itself: the asyncio event loop uses it, and the test client runs one.

### Server: request model (`web/helpers.py:47-50`)

```python
class HeartbeatRequest(BaseModel):
    video_id: str
    state: Literal["playing", "paused", "ended"] = "playing"
    position_seconds: Optional[int] = Field(None, ge=0, le=86400)
    profile_id: Optional[str] = Field(None, max_length=64)
```

- `seconds` is removed. Pages opened before the upgrade still send it;
  Pydantic ignores unknown fields by default, so they keep validating. Do not
  set `extra="forbid"`.
- `state` defaults to `playing` so those old pages, which send no `state`, are
  still counted. An old page may be over-counted by up to 30 seconds per pause
  until it is reloaded; that is accepted.
- Delete `_HEARTBEAT_MIN_INTERVAL` and `_HEARTBEAT_EVICT_AGE`
  (`web/helpers.py:42-44`) and their import in `web/routers/watch.py:12`.

### Server: the endpoint (`web/routers/watch.py:158-224`)

Rewrite `watch_heartbeat` to do the following, in this order:

1. `VIDEO_ID_RE` fails → 400 `{"error": "invalid"}`.
2. `cs = get_child_store(request)`. If `body.profile_id` is set and differs
   from `cs.profile_id` → 403 `{"error": "profile_changed"}`. Nothing is
   credited. (The session cookie is shared across tabs, so a profile switch in
   another tab would otherwise bill this tab's viewing to the other child. It
   is the same trap as fault 2.)
3. `video = cs.get_video(vid)`. Missing or not `approved` → 400
   `{"error": "not_approved"}`. Nothing is credited and the meter is not
   touched.
4. `credit = state.watch_meter.check_in(cs.profile_id, vid,
   playing=(body.state == "playing"), now=state.watch_clock())`.
5. If `credit > 0`: `cs.record_watch_seconds(vid, credit)`.
6. If `body.position_seconds is not None`:
   `cs.update_playback_position(vid, body.position_seconds)`.
7. Schedule: if `get_schedule_info(...)` says not allowed → 403
   `{"error": "outside_schedule"}`. Note this now comes **after** crediting,
   so time watched up to the cutoff is counted. Today it comes before.
8. Limits: keep the existing logic at `watch.py:207-222` unchanged, including
   the `time_limit_cb` calls (the bot already de-duplicates them once per day
   per category per profile, `bot/timelimits.py:47-50`).
9. Respond 200 `{"remaining": <seconds, or -1 for no limit>}`. A reached limit
   is still a 200 with `remaining: 0`, as today, so old pages handle it.

Other changes in the same file and nearby:

- Remove the `session["watching"]` check (`watch.py:168-170`), the write at
  `watch.py:127`, and the `pop` at `web/routers/auth.py:135`. It is the cause
  of fault 2 and nothing else reads it. A forged check-in can now only cost
  the sender time, so binding it to a page load protects nothing.
- Raise the rate limit on this route from `30/minute` to `60/minute`
  (**superseded: now `300/minute`, see amendment A6**)
  (`watch.py:159`). Normal traffic is 6 per minute plus one per play or pause,
  and 12 per minute while reconnecting; the limiter key is the client IP
  (`web/shared.py:23-33`), which devices behind one proxy can share.
- Remove the unused `import time` if nothing else in the file needs it.

### Player page (`web/templates/watch.html`)

The page stops counting seconds and instead reports state. Behaviour, as rules:

**Sending check-ins**

- R1. Every check-in body is
  `{video_id, state, profile_id, position_seconds}`. `profile_id` is the
  existing `profileId` variable (`watch.html:86`). Send `position_seconds`
  only when the current position is 1 or more; otherwise omit it, so the first
  check-in of a play does not reset the saved position to 0.
- R2. When the player enters `PLAYING`: send `playing` at once, then every
  `CHECKIN_INTERVAL` while it stays playing.
- R3. On a transition **from** playing to any other state: send `ended` if the
  new state is `ENDED`, otherwise `paused` (this covers `PAUSED`,
  `BUFFERING`, and the rest), and stop the interval. Send nothing on
  transitions between two non-playing states. Buffering must not be charged.
- R4. On `visibilitychange` to hidden: send one check-in with the current
  state, using `navigator.sendBeacon` with a JSON `Blob` as today
  (`watch.html:510-516`), falling back to `fetch(..., {keepalive: true})`.
  Do not pause the video.
- R5. On `pagehide`: send `paused` the same way.
- R6. Each `fetch` check-in is aborted after `CHECKIN_TIMEOUT` with an
  `AbortController` where the browser has one.

**Handling the response**

- R7. **200** is the only *accepted* outcome. Record the time
  (`performance.now()`). If `remaining` is a number ≥ 0: set
  `hasTimeLimit = true`, set `remainingSeconds`, refresh the display, and call
  `timesUp()` if it is 0. Note `hasTimeLimit` can become true mid-video if the
  parent sets a limit while it plays.
- R8. **403 with `outside_schedule`** → `timesUp()` (existing overlay, then
  home after 3 seconds).
- R9. **401** → pause and go to `/login`. **Any other 4xx except 429** (that
  is 400 `not_approved`, 403 `profile_changed`) → pause and go to `/` at once.
- R10. **Everything else** (network error, timeout, 429, 5xx) is a failure:
  do nothing, and let the watchdog decide.

**Watchdog and the "Connection lost" cover**

- R11. A one-second timer runs while playing. It does two things: if
  `hasTimeLimit`, decrement `remainingSeconds` and refresh the display, calling
  `timesUp()` at 0 (display only; the server's number overrides it on every
  accepted check-in); and check the watchdog.
- R12. Watchdog: if the player is playing and more than `WATCHDOG` has passed
  since the later of (the last accepted check-in, the moment this stretch of
  playing began), enter **reconnecting**: pause the player, show the cover,
  and send a `paused` check-in every `RETRY_INTERVAL`.
- R13. While reconnecting, if the player enters `PLAYING` for any reason (the
  child taps the play button on the pause overlay), pause it again
  immediately. Without this, tapping play every 25 seconds watches for free.
- R14. On the first accepted check-in while reconnecting: hide the cover,
  leave reconnecting, and call `player.playVideo()`. If the browser blocks
  that, the existing pause overlay with its play button is what the child
  sees, which is fine.
- R15. After `timesUp()` or any R9 stop, send no further check-ins and ignore
  late responses.

**Markup**

- R16. Move the `#time-overlay` block (`watch.html:55-61`) outside
  `{% if time_info %}` so it exists for videos with no limit; R8 needs it.
- R17. Add a second full-page overlay, `#reconnect-overlay`, reusing the
  `.time-overlay` and `.time-overlay-content` classes (`style.css:1141-1168`),
  hidden by default, also outside the `if`. Heading and body are the two new
  strings below. No new CSS should be needed.

**Removals**

- `playSeconds`, `sendHeartbeat`, `doHeartbeat`, `flushWatchProgressOnExit`
  and the comment at `watch.html:74-75` go. The `localStorage` position
  saving (`:93-146`), the pause and end overlays, fullscreen handling and
  autoplay logic are untouched.

### Strings (`i18n/locales/nb.py`)

English source strings are the keys; `en.py` needs no entry. Add to `nb.py`:

| Key | Norwegian |
|---|---|
| `Connection lost` | `Mistet forbindelsen` |
| `The video will continue when the connection is back.` | `Videoen fortsetter når forbindelsen er tilbake.` |

The Norwegian is the author's translation, not a native speaker's.

### Service worker

No change. It ignores non-GET requests and never caches navigations
(`web/static/service-worker.js:41-43`, `:60-63`), and this change adds no
static asset, so the cache version stays as it is.

### Docs

- `SECURITY.md:52`: replace the "Session-bound playback" bullet with:
  "**Server-timed playback** — watch time is measured by the server between
  player check-ins; the browser cannot report a number of its own, and the
  player pauses when check-ins fail".
- `CHANGELOG.md`: add a `## Unreleased` section at the top (the `/changelog`
  bot command already skips it, `bot/commands.py:605`) with **Fixed** entries
  for the four faults and a **Changed** entry for the behaviour changes below.

## Behaviour the family will notice

1. If the tablet cannot reach the BrainRotGuard server for 25 seconds, the
   video pauses under a "Connection lost" cover and carries on by itself when
   the server is reachable again.
2. Videos in a category with no limit now appear in `/watch`, `/logs` and the
   activity page. Reported totals will be higher than before, because that
   time was never recorded.
3. A video stops within about 10 seconds when the schedule closes or the
   parent taps Revoke, even if it has no time limit.
4. Two players open on one profile each use up the time budget.

## Tests

### New file `tests/test_watch_meter.py` (unit, explicit `now` values)

Each case lists the value returned by every call, in order.

1. First check-in, `playing` → 0.
2. `playing` at 0, `playing` at 10 → 0, 10.
3. `playing` at 0, `paused` at 4, `playing` at 300 → 0, 4, 0 (stale, and it
   was paused).
4. `playing` at 0, `paused` at 4, `playing` at 20, `playing` at 30
   → 0, 4, 0, 10.
5. `playing` at 0, `playing` at 45 → 0, 30 (`MAX_CREDIT_GAP`).
6. `playing` at 0, `playing` at 500 → 0, 0 (`STALE_AFTER`).
7. Fractions carry: `playing` at 0, 10.4, 20.8, 31.2 → 0, 10, 10, 11.
8. Keys are independent: two videos on one profile, and one video on two
   profiles, are each credited separately.
9. Entries older than `STALE_AFTER` are removed by the sweep.
10. `now` earlier than `last_seen` credits 0 and does not raise.

### Additions to `tests/test_web_integration.py`, class `TestWatchPage`

Use the existing `auth_client` and `store` fixtures. No existing web test sets
a limit or a schedule, so here is how:

- **Time:** `auth_client.app.state.watch_clock = lambda: fake["now"]`, then
  change `fake["now"]` between requests. Advance in steps of 30 s or less;
  longer gaps are capped by design.
- **A limit:** `ChildStore(store, "default").set_setting("daily_limit_minutes", "1")`
  (or `fun_limit_minutes` / `edu_limit_minutes` for category mode).
- **A closed schedule:** the schedule check reads the real wall clock, so do
  not set real schedule times. Instead
  `monkeypatch.setattr("web.routers.watch.get_schedule_info", lambda **kw: {"allowed": False, "unlock_time": "", "start": "", "end": ""})`.
  For test 16, make the first check-in before applying the patch.

11. Two check-ins `playing` 10 seconds apart → `watch_log` total for the video
    is 10 (`cs.get_video_watch_minutes`), and the response `remaining` fell
    accordingly when a limit is set.
12. **Two-tab regression:** approve videos A and B; `GET /watch/A`; check in A
    `playing`; `GET /watch/B`; advance 10 s; check in A `playing` → 200 and 10
    seconds credited to A.
13. A body carrying `"seconds": 9999` credits only the elapsed time.
14. No limits configured: check-ins are credited and `remaining == -1`.
15. Limit reached → 200 with `remaining == 0`, and
    `state.time_limit_notify_cb` was awaited.
16. Outside the schedule → 403 `outside_schedule`, **and** the elapsed seconds
    up to that check-in were credited.
17. Video not approved → 400 `not_approved`, nothing in `watch_log`.
18. `profile_id` in the body different from the session's → 403
    `profile_changed`, nothing in `watch_log`.
19. `state: "paused"` then a later `playing` → the paused gap is not credited.
20. A check-in with no prior `GET /watch/...` is accepted (the session binding
    is gone).
21. The two existing heartbeat tests (`test_watch_heartbeat_updates_playback_position`
    at `:692` and `test_history_progress_prefers_saved_playback_position` at
    `:845`) must pass **unmodified**. They send the old payload and so prove
    old pages still work.

All 321 existing tests pass on the base commit; they must still pass.

## Manual checks (player page)

Run the app, set a short limit and a schedule, and confirm on a real browser:

- Play 60 s, pause 60 s, play 30 s → activity shows about 1.5 minutes.
- Open a second video in a new tab → both are counted.
- Stop the server (or block it) while playing → video pauses under the cover
  within about 25 s; tapping play does not get past it; restart → it resumes.
- Restart the server quickly (under 20 s) mid-video → no cover, no ejection.
- A video in an unlimited category shows up in the activity page.
- Let the schedule end mid-video on an unlimited video → "Time's Up" and home.
- Revoke the video in Telegram mid-play → the page goes home within 10 s.
- Reload-free upgrade: with a page open from the base commit, deploy the
  change → the old page keeps playing and is still counted.

## Left to the builder

- The exact structure of the player JavaScript, provided rules R1–R17 hold.
- Naming of private helpers and of the meter's internal entry type.
- Whether the new integration tests live in `TestWatchPage` or a new class
  beside it.
- Wording of the changelog entries.

## Later, not now

- A remote "stop now" button and a "watching now" line in Telegram: the
  check-in response is the natural place to carry a stop signal.
- Approach C's database sessions, if exact accounting across restarts is ever
  wanted.

## Amendments after the implementation review

Approved by Peter on 2026-12-21 ("Make all three"). The change was built on
branch `server-side-watch-time` (four commits, ending `58f6a9a`); its final
review found three problems that sit in this document's own rules. Each
amendment below overrides the text it names. Line numbers in this section
refer to the branch at `58f6a9a`, not the base commit.

### A1. Replaces R9: stop only on replies that mean "stop"

**Problem.** R9 stops playback and navigates away on any 4xx except 429. A
reverse proxy can answer for the app while it restarts (Traefik's Docker
provider returns `404 page not found`), so a routine restart sends the child
to an error page. That breaks the anti-goal "a server restart mid-video
ejects the child".

**New rule R9.** Apart from a 401, the page stops only when the reply is
recognisably the app's own. Parse the body as JSON (a body that does not
parse is "no match"):

| Status | Body | Action |
|---|---|---|
| 401 | anything | pause, go to `/login` (a 401 means "not signed in" whether the app or a sign-in proxy sent it, and loading a page is how either one asks for sign-in) |
| 403 | `error == "outside_schedule"` | `timesUp()` (this was R8, unchanged) |
| 403 | `error == "profile_changed"` | pause, go to `/` |
| 400 | `error == "not_approved"` or `"invalid"` | pause, go to `/` |
| 422 | has a `detail` field (FastAPI's validation reply) | pause, go to `/` |

Every other non-200 reply, including a 4xx with any other body (a proxy's
404, 403 or 405, a captive portal) is a failure under R10: do nothing and let
the watchdog decide. A 200 still counts as accepted only when its JSON carries
a numeric `remaining`, as already implemented.

### A2. Replaces R12: the watchdog counts unconfirmed playing time

**Problem.** R12 measures from "the later of the last accepted check-in and
the moment this stretch of playing began", so every new `PLAYING` event grants
a fresh 25 seconds. While the server is unreachable but YouTube is not (the
tablet on a phone hotspot, say), pausing and playing or seeking every 20
seconds keeps the video going with nothing recorded. The reviewer's harness
got 287 seconds of play out of 300.

**New rule R12.** Keep `unconfirmedMs`: the time the player has spent playing
since the last accepted check-in.

- Each `tick()` while playing adds
  `min(nowMs() - lastTickAt, TICK_CREDIT_CAP_MS)` and then sets `lastTickAt`.
  `TICK_CREDIT_CAP_MS = 5000`. The cap means time the page spent frozen (a
  sleeping tablet) is not counted, so waking up does not flash the cover.
- Set `lastTickAt = nowMs()` whenever a stretch of playing begins.
- An accepted check-in (R7) sets `unconfirmedMs = 0`. **Nothing else resets
  it**: not pausing, playing, seeking or buffering.
- When `unconfirmedMs > WATCHDOG_MS`, enter reconnecting exactly as before
  (pause, cover, `paused` check-in every `RETRY_INTERVAL`).
- `playingSince` is no longer needed; remove it.

Resuming after a long pause still gets the full 25 seconds, because the
`paused` check-in sent at the moment of pausing was accepted and reset the
count. If that check-in failed, the outage had already begun and the child
rightly gets only what was left.

### A3. Lifts a non-goal: one rule for a watched video's category

**Problem.** The check-in endpoint and the usage totals disagree about a
video's category. The endpoint uses `resolve_video_category`
(`web/helpers.py`), which looks the channel up **by name**. The totals
(`get_daily_watch_by_category` and `get_daily_watch_breakdown` in
`data/video_store.py`) join the channel **by `channel_id`** only, and an
unresolved category counts as entertainment. So for a video with no category
of its own, on an educational channel whose row has no `channel_id` yet (the
hourly backfill has not run), the endpoint says "educational, no limit" while
the seconds are added to the entertainment total. Before this change such
videos were never counted, so the bug was invisible; now unlimited educational
viewing can use up the entertainment budget. The reviewer reproduced it.

The original non-goal "any change to how limits … are resolved" is lifted for
this one thing only. Limits, schedules, bonus time and per-day overrides stay
untouched.

**The rule.** A watched video's category is the first of these that exists:

1. the video's own `category`;
2. the category of the profile's channel row whose `channel_id` equals the
   video's `channel_id`, when the video's is non-empty and that row has a
   category;
3. the category of the profile's channel row whose `channel_name` equals the
   video's `channel_name` (case-insensitive), when that row has a category;
4. none, which callers treat as entertainment, as today.

**Where it applies.**

- `data/video_store.py`, `get_daily_watch_by_category` and
  `get_daily_watch_breakdown`: replace `COALESCE(v.category, c.category)` and
  the `LEFT JOIN channels` with scalar subqueries for steps 1–3, each
  `LIMIT 1`, so a video can never match two channel rows and be counted
  twice. Both queries share one SQL fragment (a module-level constant). The
  fragment below was run against the six usage cases in the tests and gives
  the expected result for each; use it or an equivalent. Note the bound
  parameters drop from five to four, because the channel join and its
  `profile_id` parameter go away.

  ```python
  _WATCHED_CATEGORY_SQL = (
      "COALESCE("
      " NULLIF(v.category, ''),"
      " (SELECT c.category FROM channels c WHERE c.profile_id = v.profile_id"
      "   AND v.channel_id IS NOT NULL AND v.channel_id != ''"
      "   AND c.channel_id = v.channel_id"
      "   AND c.category IS NOT NULL AND c.category != '' LIMIT 1),"
      " (SELECT c.category FROM channels c WHERE c.profile_id = v.profile_id"
      "   AND c.channel_name = v.channel_name COLLATE NOCASE"
      "   AND c.category IS NOT NULL AND c.category != '' LIMIT 1))"
  )
  ```

  A category that is NULL or an empty string counts as absent at every step.
  The name comparison carries an explicit `COLLATE NOCASE`: the endpoint's
  lookup already ignores case, and the totals must agree with it.
- `data/video_store.py`, `get_channel_category`: new signature
  `get_channel_category(self, channel_name: str, profile_id: str = "default", channel_id: str = "") -> Optional[str]`,
  doing step 2 when `channel_id` is non-empty, then step 3. Existing
  positional callers keep working.
- `data/child_store.py`: `get_channel_category(self, channel_name, channel_id="")`
  passes it through.
- `web/helpers.py`, `resolve_video_category`: pass the video's `channel_id`,
  and look the channel up when either the name or the id is present.

**Left alone on purpose.** `annotate_categories` (`web/helpers.py`) labels
video cards and the activity page. It already tries the channel id and then
the name, but puts the channel's category ahead of the video's own, the
reverse of the rule above. That only affects a label, never a limit or a
total, and changing it would alter what every card shows. It stays as it is.

**Tests.** New class `TestCategoryResolution` in `tests/test_video_store.py`:

```python
class TestCategoryResolution:
    def _today(self):
        from datetime import datetime, timezone
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def test_usage_follows_channel_matched_by_name_when_row_has_no_id(self, video_store):
        video_store.add_channel("Edu Channel", "allowed", category="edu")
        video_store.add_video("catres00001", "V", "Edu Channel", channel_id="UCedu")
        video_store.record_watch_seconds("catres00001", 60)
        assert video_store.get_daily_watch_by_category(self._today()) == {"edu": 1.0}

    def test_usage_follows_channel_matched_by_id_when_name_differs(self, video_store):
        video_store.add_channel("Old Name", "allowed", channel_id="UCedu", category="edu")
        video_store.add_video("catres00002", "V", "New Name", channel_id="UCedu")
        video_store.record_watch_seconds("catres00002", 60)
        assert video_store.get_daily_watch_by_category(self._today()) == {"edu": 1.0}

    def test_video_category_beats_channel_category(self, video_store):
        video_store.add_channel("Edu Channel", "allowed", channel_id="UCedu", category="edu")
        video_store.add_video("catres00003", "V", "Edu Channel", channel_id="UCedu")
        video_store.set_video_category("catres00003", "fun")
        video_store.record_watch_seconds("catres00003", 60)
        assert video_store.get_daily_watch_by_category(self._today()) == {"fun": 1.0}

    def test_id_match_beats_name_match_and_time_is_counted_once(self, video_store):
        video_store.add_channel("Shared Name", "allowed", category="edu")
        video_store.add_channel("Other Row", "allowed", channel_id="UCfun", category="fun")
        video_store.add_video("catres00004", "V", "Shared Name", channel_id="UCfun")
        video_store.record_watch_seconds("catres00004", 60)
        assert video_store.get_daily_watch_by_category(self._today()) == {"fun": 1.0}

    def test_no_channel_row_leaves_category_unset(self, video_store):
        video_store.add_video("catres00005", "V", "Nobody")
        video_store.record_watch_seconds("catres00005", 60)
        assert video_store.get_daily_watch_by_category(self._today()) == {None: 1.0}

    def test_breakdown_uses_the_same_rule(self, video_store):
        video_store.add_channel("Edu Channel", "allowed", category="edu")
        video_store.add_video("catres00001", "V", "Edu Channel", channel_id="UCedu")
        video_store.record_watch_seconds("catres00001", 60)
        rows = video_store.get_daily_watch_breakdown(self._today())
        assert [(r["video_id"], r["category"]) for r in rows] == [("catres00001", "edu")]

    def test_get_channel_category_by_id_then_name(self, video_store):
        video_store.add_channel("Old Name", "allowed", channel_id="UCedu", category="edu")
        video_store.add_channel("Named", "allowed", category="fun")
        assert video_store.get_channel_category("New Name", channel_id="UCedu") == "edu"
        assert video_store.get_channel_category("Named", channel_id="UCnone") == "fun"
        assert video_store.get_channel_category("Nobody", channel_id="UCnone") is None
        assert video_store.get_channel_category("Named") == "fun"

    def test_name_match_ignores_case(self, video_store):
        video_store.add_channel("Edu Channel", "allowed", category="edu")
        video_store.add_video("catres00006", "V", "EDU CHANNEL")
        video_store.record_watch_seconds("catres00006", 60)
        assert video_store.get_daily_watch_by_category(self._today()) == {"edu": 1.0}
```

Added to class `TestWatchCheckIn` in `tests/test_web_integration.py`:

```python
    def test_unlimited_edu_from_a_name_only_channel_does_not_drain_fun(self, auth_client, store):
        cs = ChildStore(store, "default")
        cs.add_channel("Edu Channel", "allowed", category="edu")   # no channel_id yet
        cs.add_video(video_id="chkin00000N", title="Edu", channel_name="Edu Channel",
                     duration=600, channel_id="UCedu")
        cs.update_status("chkin00000N", "approved")
        _approved(store, "chkin00000F")
        cs.set_setting("fun_limit_minutes", "5")
        clock = _fake_clock(auth_client)
        _check_in(auth_client, "chkin00000N")
        clock["now"] += 30
        assert _check_in(auth_client, "chkin00000N").json() == {"remaining": -1}
        assert _check_in(auth_client, "chkin00000F").json() == {"remaining": 300}

    def test_resolve_video_category_matches_channel_by_id(self, store):
        from web.helpers import resolve_video_category
        cs = ChildStore(store, "default")
        cs.add_channel("Old Name", "allowed", channel_id="UCedu", category="edu")
        video = {"category": None, "channel_name": "New Name", "channel_id": "UCedu"}
        assert resolve_video_category(video, store=cs) == "edu"
```

These were run against the branch at `58f6a9a` before any fix: the first,
sixth, seventh and eighth store tests and both integration tests fail (the
first integration test reports `{'remaining': 270}` where 300 is expected);
the other four store tests already pass and pin behaviour that must not
change.

### Checks for A1 and A2

There is still no JavaScript test harness, so:

- Extend the existing page test
  (`test_watch_page_has_overlays_and_check_in_code_without_a_limit`) with
  `assert "TICK_CREDIT_CAP_MS = 5000" in resp.text`,
  `assert "unconfirmedMs" in resp.text` and
  `assert "playingSince" not in resp.text`.
- By hand or in a scratch harness that is not committed: a 404 reply to a
  check-in causes no navigation, and the cover appears about 25 seconds later;
  with the server unreachable, pausing and playing every 20 seconds is stopped
  by the cover after about 25 seconds of total play (the reviewer's 287-of-300
  case).

### Commits and totals

Two more commits on the same branch, staged by path, not pushed:

1. `Player: stop only on the app's own error replies; watchdog counts unconfirmed playing time`
   (`web/templates/watch.html`, `tests/test_web_integration.py`).
2. `Resolve a watched video's category the same way for limits and usage totals`
   (`data/video_store.py`, `data/child_store.py`, `web/helpers.py`,
   `tests/test_video_store.py`, `tests/test_web_integration.py`,
   `CHANGELOG.md`: one more **Fixed** line under `## Unreleased`).

Expected afterwards: `360 passed` (350 + 8 + 2), and `git diff main --stat`
touches fifteen files: the original twelve plus `data/video_store.py`,
`data/child_store.py` and `tests/test_video_store.py`.

### A4. An index for the channel lookup (added after A3's review)

A3's category lookup runs once per watch-log row and, with no index on
`channels.channel_id`, read the whole channels table each time. With 450
channels and 3,000 of today's watch rows the daily-totals query went from
1.7 ms before A3 to 32 ms, on every check-in in category mode. The
implementing session added an index for it. Commit `b65920a` creates
`idx_channels_profile_channel_id` on `channels(profile_id, channel_id)` at
startup, after the profile migration (which rebuilds the table and would drop
it), with two tests that read the query plan on a fresh and on a pre-profiles
database. Measured afterwards: 2.2 ms. This is the one database change in the
whole piece of work; it adds no column and alters no data. The suite gave
`362 passed` at this commit.

If the totals ever need to be faster still: summing watch time per video
first, and resolving the category once per video instead of once per row,
measured 0.5 ms on the same data with no index at all.

### A5. Two of the review's Minors, fixed afterwards

- **Part-seconds of play (commit `da74c56`).** Up to a second of play was not
  counted towards the 25 seconds each time playing stopped, so seeking every
  couple of seconds during an outage delayed the cover to about 30–35 seconds,
  and bursts shorter than a second were never counted. Now the play since the
  last tick is added when a stretch of playing ends, and the 25-second test
  also runs when a stretch begins. Nothing is tested when playing ends, so a
  video that finishes during an outage does not enter the reconnecting state
  and cannot restart by itself.
- **Fixed lookup order (commit `cc6f46d`).** Every category lookup now takes
  the first-added matching channel row (`ORDER BY id`), so two rows sharing a
  channel ID with different categories resolve the same way for the limit
  check and the totals. One test fails if the order is removed from any
  lookup.

The suite gave `363 passed` at these commits.

### A6. Check-in rate limit raised from 60 to 300 a minute

This design set the endpoint's limit at 60 a minute, and that was too low.
Each pause or seek costs two check-ins, a refused one (429) counts as a failed
one, and 25 seconds of play without an accepted check-in brings up the cover.
A child scrubbing about thirty times in a minute therefore got a false
"Connection lost" cover until the minute's window reset, with the server
healthy. The limit is counted per client address, so tablets behind one proxy
that does not forward addresses share it.

Commit `22e92b8` sets the route to `300/minute`, with a test that the 300th
check-in in a minute is accepted and the 301st refused. More check-ins can
never earn uncounted time, because time is measured by the server's clock. A
refused check-in stays a failure: accepting it would let a child use up the
limit on purpose and watch uncounted. The heaviest case tried in the scratch
harness, seeking every half-second for five minutes, is about 240 check-ins a
minute from one tablet; two tablets sharing an address and both doing that
could still reach the limit.

The suite gives `364 passed`. `git diff main --stat` touches fifteen files,
not counting these documents.

### Known small leftovers (not fixed)

- After an outage in which a pause pushed the count past 25 seconds, pressing
  play once the network is back shows the cover for about one round trip
  before the video resumes by itself. A grace period would reopen the gap A2
  and A5 closed, so it stays.
- The changelog's "cannot reach BrainRotGuard for 25 seconds" would be more
  exact as "for 25 seconds of playing".
- A limit set mid-video on a page that loaded without one counts down with no
  visible counter; the child sees only "Time's Up".
