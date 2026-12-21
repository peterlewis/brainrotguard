# Server-Side Watch-Time Counting Implementation Plan

> **Status: carried out.** This plan was executed on branch `server-side-watch-time`. Later changes made after review (rules R9 and R12, the category rule, one index, the check-in rate limit) are recorded in the spec's "Amendments after the implementation review" section, not here.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the server, not the child's browser, measure how long videos are watched, and make the player pause when it cannot check in.

**Architecture:** The player page reports only its state (`playing` / `paused` / `ended`) to the existing `POST /api/watch-heartbeat` endpoint. A small in-memory `WatchMeter` credits wall-clock time between check-ins per (profile, video) and the endpoint writes that to `watch_log`. The page runs a watchdog that pauses playback under a "Connection lost" cover when no check-in has been accepted for 25 seconds.

**Tech Stack:** Python 3.11+, FastAPI, Pydantic, SQLite (unchanged schema), Jinja2 template with inline ES5 JavaScript, pytest.

**Spec:** `docs/superpowers/specs/2026-12-21-server-side-watch-time-design.md`. Read it first. It holds the reasons, the endpoint's step order, and player rules R1–R17 that this plan refers to by number. Line numbers in both documents refer to base commit `65e3cc7`.

## Global Constraints

- No database schema change. `watch_log` keeps its columns.
- Do not change limit, schedule, bonus or per-day resolution (`web/helpers.py:178-304`) or any Telegram message.
- No version bump: `version.py` stays `1.33.0`.
- No new dependencies, no JavaScript test harness, no new CSS, no service-worker change.
- The endpoint stays `POST /api/watch-heartbeat`. A reached limit stays `200 {"remaining": 0}`.
- Pages opened before the upgrade must keep working: the request model must ignore unknown fields, and the two existing heartbeat tests (`tests/test_web_integration.py:692` and `:845`) must pass **unmodified**.
- Timing constants, exact values: page `CHECKIN_INTERVAL` 10 s, `CHECKIN_TIMEOUT` 8 s, `WATCHDOG` 25 s, `RETRY_INTERVAL` 5 s; server `MAX_CREDIT_GAP` 30 s, `STALE_AFTER` 120 s.
- New strings, exact: `Connection lost` → nb `Mistet forbindelsen`; `The video will continue when the connection is back.` → nb `Videoen fortsetter når forbindelsen er tilbake.`
- JavaScript in `web/templates/watch.html` stays in the file's existing ES5 style (`var`, `function`, no arrow functions, no `const`/`let`), and feature-detects `AbortController` and `performance.now`. The app targets old tablets.
- Work on a branch named `server-side-watch-time`, never on `main`. Stage files by path. Do not commit anything under `docs/superpowers/`, and do not push.
- Test command: `.venv/bin/python -m pytest -q`. Baseline on the base commit: `321 passed`.

## Review Focus

Conditions the spec implies that are most likely to bite a family, each pinned by a test in the task named:

1. **One category unlimited, the other limited** (the README's own example: educational unlimited, entertainment capped). The unlimited video is still credited and answers `remaining: -1`; the limited one counts down. → Task 2, `test_unlimited_category_is_counted_beside_a_limited_one`.
2. **Two check-ins at the same instant** (the hide beacon landing together with a 10-second tick). The second credits nothing. → Task 1, `test_duplicate_check_in_does_not_double_count`.
3. **A check-in with no position** (the first one of every play). The saved resume position is left alone. → Task 2, `test_check_in_without_position_keeps_saved_position`.
4. **Unknown `state` or a malformed body.** 422, nothing credited, nothing tracked. → Task 2, `test_unknown_state_is_rejected_and_not_tracked`.
5. **Login expired mid-video.** The endpoint answers JSON 401, not a redirect, so the page can send the child to `/login`. → Task 2, `test_logged_out_check_in_gets_json_401`.

## File Structure

| File | Change | Responsibility |
|---|---|---|
| `web/watch_meter.py` | create | `WatchMeter`: pure time-crediting logic, no I/O, no clock |
| `tests/test_watch_meter.py` | create | unit tests for `WatchMeter` |
| `web/cache.py` | modify `:93-95` | put the meter and its clock on `app.state` |
| `web/helpers.py` | modify `:42-50` | request model; drop old heartbeat constants |
| `web/routers/watch.py` | modify `:12`, `:127`, `:158-224` | the check-in endpoint |
| `web/routers/auth.py` | modify `:135` | drop the `watching` session key |
| `SECURITY.md` | modify `:52` | describe the new property |
| `web/templates/watch.html` | modify | player reports state, watchdog, overlays |
| `i18n/locales/nb.py` | modify | two Norwegian strings |
| `tests/test_web_integration.py` | modify | new class `TestWatchCheckIn` |
| `tests/test_i18n.py` | modify | new class `TestReconnectStrings` |
| `CHANGELOG.md` | modify | `## Unreleased` section |

---

### Task 1: `WatchMeter`

**Files:**
- Create: `web/watch_meter.py`
- Test: `tests/test_watch_meter.py`

**Interfaces:**
- Consumes: nothing.
- Produces, in `web/watch_meter.py`:
  - `MAX_CREDIT_GAP: float = 30.0`, `STALE_AFTER: float = 120.0`
  - `class WatchMeter` with `__init__(self) -> None`,
    `check_in(self, profile_id: str, video_id: str, playing: bool, now: float) -> int`
    (whole seconds to add to the watch log), and `__len__(self) -> int`
    (number of tracked entries).

- [ ] **Step 1: Set up the branch and the test environment**

```bash
git switch -c server-side-watch-time
python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt pytest pytest-asyncio
.venv/bin/python -m pytest -q
```

Expected: `321 passed`. (`.venv/` is already in `.gitignore`.)

- [ ] **Step 2: Write the failing tests**

Create `tests/test_watch_meter.py`:

```python
"""Unit tests for the server-side watch clock."""

from web.watch_meter import WatchMeter, MAX_CREDIT_GAP, STALE_AFTER


def _run(meter, calls, profile="p", video="vid00000001"):
    """calls: list of (now, playing). Returns the credit from each call."""
    return [meter.check_in(profile, video, playing, now) for now, playing in calls]


class TestWatchMeter:
    def test_constants(self):
        assert MAX_CREDIT_GAP == 30.0
        assert STALE_AFTER == 120.0

    def test_first_check_in_credits_nothing(self):
        assert _run(WatchMeter(), [(0, True)]) == [0]

    def test_playing_gap_is_credited(self):
        assert _run(WatchMeter(), [(0, True), (10, True)]) == [0, 10]

    def test_paused_gap_is_not_credited(self):
        assert _run(WatchMeter(), [(0, True), (4, False), (20, True), (30, True)]) == [0, 4, 0, 10]

    def test_stale_after_pause(self):
        assert _run(WatchMeter(), [(0, True), (4, False), (300, True)]) == [0, 4, 0]

    def test_long_gap_is_capped(self):
        assert _run(WatchMeter(), [(0, True), (45, True)]) == [0, 30]

    def test_gap_exactly_at_cap_is_fully_credited(self):
        assert _run(WatchMeter(), [(0, True), (30, True)]) == [0, 30]

    def test_stale_gap_credits_nothing(self):
        assert _run(WatchMeter(), [(0, True), (500, True)]) == [0, 0]

    def test_gap_exactly_at_stale_boundary_is_capped_not_dropped(self):
        assert _run(WatchMeter(), [(0, True), (120, True)]) == [0, 30]

    def test_fractions_carry_over(self):
        calls = [(0, True), (10.4, True), (20.8, True), (31.2, True)]
        assert _run(WatchMeter(), calls) == [0, 10, 10, 11]

    def test_duplicate_check_in_does_not_double_count(self):
        calls = [(0, True), (10, True), (10, True), (10, False)]
        assert _run(WatchMeter(), calls) == [0, 10, 0, 0]

    def test_clock_going_backwards_credits_nothing(self):
        assert _run(WatchMeter(), [(100, True), (90, True)]) == [0, 0]

    def test_keys_are_independent(self):
        m = WatchMeter()
        assert m.check_in("p1", "vidA0000001", True, 0) == 0
        assert m.check_in("p1", "vidB0000001", True, 5) == 0
        assert m.check_in("p2", "vidA0000001", True, 7) == 0
        assert m.check_in("p1", "vidA0000001", True, 10) == 10
        assert m.check_in("p1", "vidB0000001", True, 10) == 5
        assert m.check_in("p2", "vidA0000001", True, 10) == 3

    def test_sweep_drops_stale_entries_and_keeps_recent_ones(self):
        m = WatchMeter()
        m.check_in("p", "old00000001", True, 0)
        m.check_in("p", "new00000001", True, 0)
        m.check_in("p", "new00000001", True, 100)
        m.check_in("p", "other000001", True, 121)  # > STALE_AFTER since the first call
        assert len(m) == 2
        assert m.check_in("p", "new00000001", True, 130) == 30
```

- [ ] **Step 3: Run them to make sure they fail**

Run: `.venv/bin/python -m pytest tests/test_watch_meter.py -q`
Expected: collection error, `ModuleNotFoundError: No module named 'web.watch_meter'`.

- [ ] **Step 4: Implement `WatchMeter` in `web/watch_meter.py`**

Follow the six rules in the spec section "Server: `WatchMeter`". Decisions the
rules leave open:

- Keep one private entry per `(profile_id, video_id)` holding `last_seen`,
  `playing` and `carry`.
- "Stale" means strictly greater than `STALE_AFTER`; a gap of exactly 120 is
  still capped and credited.
- Sweep: remember the time of the first call as the last sweep. On a later
  call, **after** storing the current entry, if `now - last_sweep > STALE_AFTER`
  delete every entry with `now - last_seen > STALE_AFTER` and set the last
  sweep to `now`.
- No lock, no logging, no imports from `web.*`.

- [ ] **Step 5: Run the tests**

Run: `.venv/bin/python -m pytest tests/test_watch_meter.py -q`
Expected: `14 passed`.

- [ ] **Step 6: Commit**

```bash
git add web/watch_meter.py tests/test_watch_meter.py
git commit -m "Add WatchMeter: server-side clock for crediting watch time"
```

---

### Task 2: The check-in endpoint

**Files:**
- Modify: `web/cache.py:93-95`, `web/helpers.py:42-50`, `web/routers/watch.py`, `web/routers/auth.py:135`, `SECURITY.md:52`
- Test: `tests/test_web_integration.py`

**Interfaces:**
- Consumes: `WatchMeter.check_in(profile_id, video_id, playing, now) -> int` and `len(meter)` from Task 1.
- Produces:
  - `app.state.watch_meter: WatchMeter` and `app.state.watch_clock: Callable[[], float]` (default `time.monotonic`), both set in `init_app_state`.
  - `HeartbeatRequest` fields: `video_id: str`, `state: Literal["playing", "paused", "ended"] = "playing"`, `position_seconds: Optional[int]` (0–86400), `profile_id: Optional[str]` (max length 64).
  - The HTTP contract Task 3 relies on:

| Condition, checked in this order | Status | Body |
|---|---|---|
| not logged in (existing middleware) | 401 | `{"error": "unauthorized"}` |
| body fails validation | 422 | FastAPI default |
| `video_id` fails `VIDEO_ID_RE` | 400 | `{"error": "invalid"}` |
| `profile_id` sent and ≠ session profile | 403 | `{"error": "profile_changed"}` |
| video missing or not approved | 400 | `{"error": "not_approved"}` |
| *(time is credited and position saved here)* | | |
| schedule closed | 403 | `{"error": "outside_schedule"}` |
| otherwise | 200 | `{"remaining": <int>}`; `-1` = no limit, `0` = limit reached |

- [ ] **Step 1: Write the failing tests**

In `tests/test_web_integration.py`, insert before the `# No-PIN mode` comment
block (line 717):

```python
# ---------------------------------------------------------------------------
# Watch check-ins (server-side time counting)
# ---------------------------------------------------------------------------

def _approved(store, video_id, category=None):
    cs = ChildStore(store, "default")
    cs.add_video(video_id=video_id, title="Check-in Video",
                 channel_name="Test Channel", duration=600)
    cs.update_status(video_id, "approved")
    if category:
        cs.set_video_category(video_id, category)
    return cs


def _fake_clock(client, start=1000.0):
    fake = {"now": start}
    client.app.state.watch_clock = lambda: fake["now"]
    return fake


def _check_in(client, video_id, state="playing", **extra):
    return client.post("/api/watch-heartbeat",
                       json={"video_id": video_id, "state": state, **extra})


class TestWatchCheckIn:
    def test_elapsed_time_is_credited_without_loading_the_page(self, auth_client, store):
        cs = _approved(store, "chkin00000A")
        cs.set_setting("daily_limit_minutes", "5")
        clock = _fake_clock(auth_client)
        first = _check_in(auth_client, "chkin00000A")
        assert first.status_code == 200
        assert first.json() == {"remaining": 300}
        clock["now"] += 15
        assert _check_in(auth_client, "chkin00000A").json() == {"remaining": 285}
        assert cs.get_video_watch_minutes("chkin00000A") == 0.25

    def test_second_tab_does_not_stop_counting_the_first(self, auth_client, store):
        cs = _approved(store, "chkin00000A")
        _approved(store, "chkin00000B")
        clock = _fake_clock(auth_client)
        assert auth_client.get("/watch/chkin00000A").status_code == 200
        assert _check_in(auth_client, "chkin00000A").status_code == 200
        assert auth_client.get("/watch/chkin00000B").status_code == 200
        clock["now"] += 15
        assert _check_in(auth_client, "chkin00000A").status_code == 200
        assert cs.get_video_watch_minutes("chkin00000A") == 0.25

    def test_client_supplied_seconds_are_ignored(self, auth_client, store):
        cs = _approved(store, "chkin00000A")
        clock = _fake_clock(auth_client)
        _check_in(auth_client, "chkin00000A", seconds=9999)
        clock["now"] += 15
        _check_in(auth_client, "chkin00000A", seconds=9999)
        assert cs.get_video_watch_minutes("chkin00000A") == 0.25

    def test_no_limit_is_still_counted(self, auth_client, store):
        cs = _approved(store, "chkin00000A")
        clock = _fake_clock(auth_client)
        _check_in(auth_client, "chkin00000A")
        clock["now"] += 15
        assert _check_in(auth_client, "chkin00000A").json() == {"remaining": -1}
        assert cs.get_video_watch_minutes("chkin00000A") == 0.25

    def test_unlimited_category_is_counted_beside_a_limited_one(self, auth_client, store):
        edu = _approved(store, "chkin00000E", category="edu")
        _approved(store, "chkin00000F")
        edu.set_setting("fun_limit_minutes", "5")
        clock = _fake_clock(auth_client)
        _check_in(auth_client, "chkin00000E")
        _check_in(auth_client, "chkin00000F")
        clock["now"] += 15
        assert _check_in(auth_client, "chkin00000E").json() == {"remaining": -1}
        assert _check_in(auth_client, "chkin00000F").json() == {"remaining": 285}
        assert edu.get_video_watch_minutes("chkin00000E") == 0.25

    def test_limit_reached_returns_zero_and_notifies(self, auth_client, store):
        cs = _approved(store, "chkin00000A")
        cs.set_setting("daily_limit_minutes", "1")
        clock = _fake_clock(auth_client)
        _check_in(auth_client, "chkin00000A")
        clock["now"] += 30
        assert _check_in(auth_client, "chkin00000A").json() == {"remaining": 30}
        clock["now"] += 30
        resp = _check_in(auth_client, "chkin00000A")
        assert resp.status_code == 200
        assert resp.json() == {"remaining": 0}
        auth_client.app.state.time_limit_notify_cb.assert_awaited()

    def test_schedule_closing_credits_then_refuses(self, auth_client, store, monkeypatch):
        cs = _approved(store, "chkin00000A")
        clock = _fake_clock(auth_client)
        assert _check_in(auth_client, "chkin00000A").status_code == 200
        monkeypatch.setattr(
            "web.routers.watch.get_schedule_info",
            lambda **kw: {"allowed": False, "unlock_time": "", "start": "", "end": ""},
        )
        clock["now"] += 15
        resp = _check_in(auth_client, "chkin00000A")
        assert resp.status_code == 403
        assert resp.json() == {"error": "outside_schedule"}
        assert cs.get_video_watch_minutes("chkin00000A") == 0.25

    def test_unapproved_video_is_refused_and_not_tracked(self, auth_client, store):
        cs = ChildStore(store, "default")
        cs.add_video(video_id="chkin00000P", title="Pending",
                     channel_name="Test Channel", duration=600)
        resp = _check_in(auth_client, "chkin00000P")
        assert resp.status_code == 400
        assert resp.json() == {"error": "not_approved"}
        assert len(auth_client.app.state.watch_meter) == 0

    def test_profile_mismatch_is_refused_and_credits_nothing(self, auth_client, store):
        cs = _approved(store, "chkin00000A")
        clock = _fake_clock(auth_client)
        assert _check_in(auth_client, "chkin00000A", profile_id="default").status_code == 200
        clock["now"] += 15
        resp = _check_in(auth_client, "chkin00000A", profile_id="someone-else")
        assert resp.status_code == 403
        assert resp.json() == {"error": "profile_changed"}
        assert cs.get_video_watch_minutes("chkin00000A") == 0

    def test_paused_gap_is_not_credited(self, auth_client, store):
        cs = _approved(store, "chkin00000A")
        clock = _fake_clock(auth_client)
        _check_in(auth_client, "chkin00000A")
        clock["now"] += 15
        _check_in(auth_client, "chkin00000A", state="paused")
        clock["now"] += 30
        _check_in(auth_client, "chkin00000A")
        assert cs.get_video_watch_minutes("chkin00000A") == 0.25
        clock["now"] += 15
        _check_in(auth_client, "chkin00000A", state="ended")
        assert cs.get_video_watch_minutes("chkin00000A") == 0.5

    def test_check_in_without_position_keeps_saved_position(self, auth_client, store):
        cs = _approved(store, "chkin00000A")
        cs.update_playback_position("chkin00000A", 90)
        assert _check_in(auth_client, "chkin00000A").status_code == 200
        assert cs.get_video("chkin00000A")["resume_seconds"] == 90

    def test_unknown_state_is_rejected_and_not_tracked(self, auth_client, store):
        _approved(store, "chkin00000A")
        resp = _check_in(auth_client, "chkin00000A", state="buffering")
        assert resp.status_code == 422
        assert len(auth_client.app.state.watch_meter) == 0

    def test_logged_out_check_in_gets_json_401(self, client, store):
        _approved(store, "chkin00000A")
        resp = _check_in(client, "chkin00000A")
        assert resp.status_code == 401
        assert resp.json() == {"error": "unauthorized"}
```

Video ids must be exactly 11 characters (`VIDEO_ID_RE`); the ones above are.

- [ ] **Step 2: Run them to make sure they fail**

Run: `.venv/bin/python -m pytest tests/test_web_integration.py -k TestWatchCheckIn -q`
Expected: `12 failed, 1 passed`. `test_logged_out_check_in_gets_json_401`
already passes; it pins existing middleware behaviour the player will rely on.
The others fail with 422 (the old model requires `seconds`), 400
`not_watching`, or `AttributeError: ... 'watch_meter'`.

- [ ] **Step 3: Wire the meter into app state (`web/cache.py:93-95`)**

Replace the `# Heartbeat dedup` block (`state.last_heartbeat`,
`state.heartbeat_last_cleanup`) with `state.watch_meter = WatchMeter()` and
`state.watch_clock = time.monotonic`. Import `WatchMeter` from
`web.watch_meter`; `time` is already imported.

- [ ] **Step 4: Change the request model (`web/helpers.py:42-50`)**

Give `HeartbeatRequest` exactly the four fields in the Interfaces block above.
Remove `seconds`; do not set `extra="forbid"`. Delete
`_HEARTBEAT_MIN_INTERVAL` and `_HEARTBEAT_EVICT_AGE` and their comment.

- [ ] **Step 5: Rewrite `watch_heartbeat` (`web/routers/watch.py:158-224`)**

Implement the nine ordered steps in the spec section "Server: the endpoint".
Points that are easy to get wrong:

- Read the time as `state.watch_clock()`, never `time.monotonic()` directly.
  Remove `import time` from this file.
- The profile check and the approved check both return **before** the meter
  is touched.
- Crediting and saving the position happen **before** the schedule check.
- Call `cs.record_watch_seconds` only when the credit is greater than 0.
- Keep the limit block (`:207-222`) as it is, including both
  `time_limit_cb` calls.
- Change the decorator to `@limiter.limit("60/minute")`.
  (Raised to `300/minute` after the review; see amendment A6 in the spec.)

- [ ] **Step 6: Remove the `watching` session key**

Delete `request.session["watching"] = video_id` (`web/routers/watch.py:127`)
and `request.session.pop("watching", None)` (`web/routers/auth.py:135`).
Remove the now-unused heartbeat names from the import at
`web/routers/watch.py:12`.

- [ ] **Step 7: Run the new tests, the two legacy tests, then everything**

```bash
.venv/bin/python -m pytest tests/test_web_integration.py -k TestWatchCheckIn -q
.venv/bin/python -m pytest tests/test_web_integration.py -q -k "heartbeat_updates_playback_position or prefers_saved_playback_position"
.venv/bin/python -m pytest -q
grep -rn "last_heartbeat\|_HEARTBEAT_\|\"watching\"" web/ ; echo "exit=$?"
```

Expected: `13 passed`; `2 passed` with those two tests unmodified;
`348 passed` (321 + 14 + 13); and the `grep` prints nothing, `exit=1`.

- [ ] **Step 8: Update `SECURITY.md:52`**

Replace the "Session-bound playback" bullet with the exact sentence given in
the spec section "Docs".

- [ ] **Step 9: Commit**

```bash
git add web/cache.py web/helpers.py web/routers/watch.py web/routers/auth.py SECURITY.md tests/test_web_integration.py
git commit -m "Count watch time on the server between player check-ins"
```

---

### Task 3: The player page

**Files:**
- Modify: `web/templates/watch.html`, `i18n/locales/nb.py`, `CHANGELOG.md`
- Test: `tests/test_web_integration.py`, `tests/test_i18n.py`

**Interfaces:**
- Consumes: the HTTP contract table in Task 2.
- Produces, as names inside the `<script>` in `watch.html` (a reviewer checks
  the rules against these):
  - Constants: `CHECKIN_INTERVAL_MS = 10000`, `CHECKIN_TIMEOUT_MS = 8000`, `WATCHDOG_MS = 25000`, `RETRY_INTERVAL_MS = 5000`.
  - State: `lastAcceptedAt`, `playingSince`, `reconnecting`, `stopped`, `checkinInterval`, `tickInterval`, `retryInterval`. The existing `isPlaying` is the "was playing" flag for R3.
  - `nowMs()` → `performance.now()` if available, else `Date.now()`.
  - `checkInBody(state)` → JSON string per R1.
  - `checkIn(state)` → `fetch` with timeout, then dispatch per R6–R10. Does nothing when `stopped`.
  - `beaconCheckIn(state)` → `sendBeacon` / keepalive `fetch` per R4–R5. Does nothing when `stopped`.
  - `onCheckInAccepted(data)` → R7 and R14.
  - `tick()` → R11 and R12. Replaces `tickCountdown`.
  - `beginReconnect()`, `endReconnect()` → R12–R14.
  - `stopAndLeave(url)` → pause, set `stopped`, clear all intervals, navigate (R9, R15).
  - `timesUp()` keeps its name and overlay; it now also sets `stopped` (R8, R15).
  - Element ids: `time-overlay` (existing), `reconnect-overlay` (new).

- [ ] **Step 1: Write the failing tests**

Add to class `TestWatchCheckIn` in `tests/test_web_integration.py`:

```python
    def test_watch_page_has_overlays_and_check_in_code_without_a_limit(self, auth_client, store):
        _approved(store, "chkin00000A")
        resp = auth_client.get("/watch/chkin00000A")
        assert resp.status_code == 200
        assert 'id="time-overlay"' in resp.text
        assert 'id="reconnect-overlay"' in resp.text
        assert "Connection lost" in resp.text
        assert "The video will continue when the connection is back." in resp.text
        for gone in ("playSeconds", "sendHeartbeat", "doHeartbeat", "flushWatchProgressOnExit"):
            assert gone not in resp.text
        for needed in ("CHECKIN_INTERVAL_MS = 10000", "CHECKIN_TIMEOUT_MS = 8000",
                       "WATCHDOG_MS = 25000", "RETRY_INTERVAL_MS = 5000"):
            assert needed in resp.text
```

Add to `tests/test_i18n.py` (and add `t` to its `from i18n import ...` line):

```python
class TestReconnectStrings:
    def test_norwegian(self):
        assert t("nb", "Connection lost") == "Mistet forbindelsen"
        assert (t("nb", "The video will continue when the connection is back.")
                == "Videoen fortsetter når forbindelsen er tilbake.")
```

- [ ] **Step 2: Run them to make sure they fail**

Run: `.venv/bin/python -m pytest -q -k "overlays_and_check_in_code or TestReconnectStrings"`
Expected: `2 failed`.

- [ ] **Step 3: Markup and strings (R16, R17)**

In `watch.html`, move the `#time-overlay` block (`:55-61`) out of
`{% if time_info %}` and add `#reconnect-overlay` beside it: same two classes,
`style="display:none;"`, an `<h2>` with `{{ t("Connection lost") }}` and a
`<p>` with the second string. The `time-warning` and `time-critical` blocks
stay inside the `if`. Add the two entries to `TRANSLATIONS` in
`i18n/locales/nb.py`.

- [ ] **Step 4: Replace second-counting with state check-ins (R1–R10)**

Remove `playSeconds`, `sendHeartbeat`, `doHeartbeat`,
`flushWatchProgressOnExit`, `heartbeatInterval`, `countdownInterval`,
`exitFlushSent` (including its assignments at `:157`, `:290`, `:552` and
`:561`) and the comment at `:74-75`. Add the constants, state and
functions listed under Interfaces. Rewrite `onPlayerStateChange` so that
entering `PLAYING` checks in and starts `checkinInterval` and `tickInterval`,
and leaving it sends `paused` or `ended` once and stops both. Point the
`pagehide` and `visibilitychange` handlers at `beaconCheckIn`. Leave position
saving, the pause and end overlays, fullscreen and autoplay code as they are.

Points that are easy to get wrong:

- R1: omit `position_seconds` when the position is under 1.
- R3: send nothing on a transition between two non-playing states.
- R7: an accepted response can turn `hasTimeLimit` on mid-video.
- R10: a 429 is a failure, not a stop.

- [ ] **Step 5: Add the watchdog and the cover (R11–R15)**

Points that are easy to get wrong:

- R12: measure from the later of `lastAcceptedAt` and `playingSince`, so
  resuming after a long pause gets a fresh 25 seconds.
- R13: while `reconnecting`, a `PLAYING` state is paused again at once.
- R14: leave `reconnecting` **before** calling `player.playVideo()`.
- R15: after `timesUp()` or `stopAndLeave()`, late responses are ignored.

- [ ] **Step 6: Run the tests**

Run: `.venv/bin/python -m pytest -q`
Expected: `350 passed` (348 + 2).

- [ ] **Step 7: Check the player by hand**

Start a local server with a throwaway database (the app runs without Telegram
settings; both paths below are git-ignored):

```bash
.venv/bin/python - <<'EOF'
from data.video_store import VideoStore
from data.child_store import ChildStore
vs = VideoStore(db_path="db/manual-test.db")
vs.create_profile("default", "Tester")
cs = ChildStore(vs, "default")
for vid, title in [("dQw4w9WgXcQ", "Manual test A"), ("jNQXAC9IVRw", "Manual test B")]:
    cs.add_video(video_id=vid, title=title, channel_name="Manual", duration=212)
    cs.update_status(vid, "approved")
cs.set_setting("daily_limit_minutes", "3")
vs.close()
EOF
BRG_DB_PATH=db/manual-test.db BRG_WEB_HOST=127.0.0.1 BRG_WEB_PORT=8099 .venv/bin/python main.py
```

Open `http://127.0.0.1:8099/watch/dQw4w9WgXcQ` and work through the spec
section "Manual checks (player page)". If you have no browser to drive, do
not claim these were done: list them as outstanding in your final report.
Delete `db/manual-test.db*` afterwards.

- [ ] **Step 8: Changelog**

Add a `## Unreleased` section at the top of `CHANGELOG.md`, in the file's
existing style (`**Fixed**` and `**Changed**` lists). **Fixed** names the four
faults from the spec's "Why"; **Changed** names the four items from
"Behaviour the family will notice".

- [ ] **Step 9: Commit**

```bash
git add web/templates/watch.html i18n/locales/nb.py CHANGELOG.md tests/test_web_integration.py tests/test_i18n.py
git commit -m "Player: report state instead of seconds, pause when check-ins fail"
```

---

## Done when

- `.venv/bin/python -m pytest -q` reports `350 passed`.
- `git diff main --stat` touches only the twelve files in File Structure.
- The final report says which manual checks were run and which were not.
