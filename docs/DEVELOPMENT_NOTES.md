# Development Notes

Traps this repository sets, and what was measured about each. Every entry here
cost real debugging time to find; none of it is guesswork. Read this before
changing the test harness, the layout, or anything that touches the vendor dump.

## Running the tests

There are two environments, and they collect different numbers:

```bash
# CI's environment: pytest + aiohttp + paho + crcmod only.
# Home Assistant is absent, so the end-to-end test skips.
python -m pytest tests/ -q     # 101 passed, 6 skipped

# The real end-to-end harness: a virtualenv with Home Assistant and
# pytest-homeassistant-custom-component installed.  The interpreter path is
# local to the author's machine -- point this at your own environment.
"<venv>/Scripts/python.exe" -m pytest tests/ -q   # 107 passed
```

The end-to-end test (`tests/test_e2e_mqtt_to_entity.py`) **skips**, it does not
fail, when Home Assistant is missing. That is deliberate: it means `pytest
tests/` on a bare interpreter still passes, and CI stays green without carrying
a full Home Assistant install.

## `content_in_root: true` breaks Home Assistant's loader

`hacs.json` sets `content_in_root: true`, so the repository root *is* the
`lumentree` package and there is no `custom_components/lumentree/` directory.
HA's `Integration.resolve_from_root` looks for
`custom_components/lumentree/manifest.json`, finds nothing, and the integration
is invisible to it.

The end-to-end test works around this by building
`homeassistant.loader.Integration` directly from the real `manifest.json` and
registering it in `hass.data[loader.DATA_INTEGRATIONS]["lumentree"]`.

The same layout is why hassfest reports `[MANIFEST] Domain does not match dir
name` and always will: hassfest compares `manifest["domain"]` against the
directory name it discovered, and for a root layout that name is the checkout
directory. There is no `content_in_root` exemption in hassfest
(home-assistant/core#152942 was closed `not_planned`). CI works around it by
checking out into `custom_components/lumentree` — see `.github/workflows/ci.yml`.

## Things that look like bugs but are not

**Entities with no state.** Seven entities ship `entity_registry_enabled_default
= False`. Home Assistant registers those but deliberately creates **no state**
until a user enables them, so `hass.states.get(entity_id)` returns `None`.
A test that asserts every registered entity has state will fail on a healthy
integration. Iterate `entity_registry`, skip entries whose `disabled_by` is not
`None`, and keep their keys in a separate set if a drift check needs to count
them.

**A corrupted vendor dump.** `mqtt_discovery.json` holds ~4,350 captured MQTT
payloads and looks like a ready-made frame fixture. It is not usable: its
non-ASCII bytes have been flattened to U+FFFD, so the frames cannot be
re-encoded and **zero** of them pass CRC. Build frames with the `_crc16` /
`build_frame` helpers in `tests/test_realtime_parser.py` instead, and say so in
the test — a comment claiming a frame was "captured" when it was constructed is
worse than no comment.

## Home Assistant test harness gotchas

**`asyncio.create_task` is invisible to `async_block_till_done()`.** The MQTT
client's `_queue_update` coalesces frames into a 100 ms `asyncio.create_task`
that HA never tracked, so `await hass.async_block_till_done()` returns before it
runs. A test that delivers a frame and immediately asserts on entity state will
see `unknown`. Sleep past the coalescing window first, then block:

```python
await asyncio.sleep(0.15)
await hass.async_block_till_done()
```

**`verify_cleanup` fails on lingering timers.** HA's autouse fixture fails the
test if any `async_track_time_interval` or `async_call_later` job is still
pending at teardown. Setup arms a 5 s poll timer and a nightly timer, so the
config-entry fixture must unload the entry — and the fixture must be **async**,
because `hass.config_entries.async_unload` returns a coroutine. A sync fixture
calling it without `await` silently does nothing and the test still fails.

The same hazard runs the other way: if a test stubs `disconnect` to a no-op, it
also blocks the `_cancel_offline_timer()` call inside it and leaks a 12.5 s
`async_call_later`. Stub only `connect`, and let the real `disconnect` run — with
no `_mqtt_client` behind it, its body is just the cancel calls.

**`aioclient_mock`'s responses have no `.ok`.** `aiohttp.ClientResponse.ok` is
what `api_client._request` reads, and HA's mocker produces a response object
with `.status` but not `.ok`. Wrap `aioclient_mock.match_request` to derive it,
keeping the shim at the mock boundary instead of changing shipping code to
accommodate a test double. Note also that `respx` does **not** intercept HA's
session — only `aioclient_mock` does.

**Windows needs a `SelectorEventLoop`, and the policy setter is disabled.**
`aiodns` raises outright on a `ProactorEventLoop`, which is the Windows
default, so any test that lets the integration build its own session dies
inside setup. The policy cannot simply be replaced:
`pytest_homeassistant_custom_component` installs `HassEventLoopPolicy` at plugin
import and then hard-disables `asyncio.set_event_loop_policy` with a lambda.
Patch `_loop_factory` on the existing policy instead — see the top of
`tests/conftest.py`. Linux and CI are unaffected.

**pytest-socket blocks event-loop construction on Windows.** HA's autouse
fixtures call `pytest_socket.disable_socket(allow_unix_socket=True)`, which
replaces `socket.socket` with a guard. Every Windows event loop builds its
self-pipe through `socket.socketpair()`, and the fallback implementation uses
the module-level `socket.socket` name — so the network ban blocks *loop
construction* and every test errors during fixture setup. `allow_unix_socket`
cannot help; Windows has no `AF_UNIX`. `tests/conftest.py` re-exposes the real
constructor for that one stdlib-internal call site.

## Landmines in the build

**`_STAGGER_DELAY_SECONDS`.** `__init__.py` waits ten seconds between warming
the daily coordinator and the stats coordinators, so a backfill can land. It is
a module-level constant so the test can shrink it to 0.01; leaving it inline as
a literal `asyncio.sleep(10)` made the end-to-end suite take 61 seconds instead
of 1.3.

**`asyncio.timeout` requires Python 3.11+**, which is why the integration
declares that floor.

**The Home Assistant floor is 2024.4.** `config_flow.py` does a runtime `from
homeassistant.config_entries import ConfigFlowResult`, and that symbol first
appears in HA 2024.4 — checked directly against the `homeassistant/core` tree at
`2024.1.0`, `2024.2.0`, `2024.3.0` and `2024.4.0`, because a secondary source
claimed `2024.2` and the repository's own prose disagreed with it. Both
`hacs.json` and the README now declare `2024.4.0`. Until 5.2.0 `hacs.json` said
`2023.1.0`, which is worse than a cosmetic mismatch: HACS gates *installation*
on that key, so it let users on 2023.1–2024.3 install a version that then failed
at setup — an install error rather than a "needs a newer HA" message.

A version floor written down twice drifts the same way the version number did.
If you change one, change `hacs.json` and the README together.

**A metadata fix on `main` does not reach HACS users until it is in a tag.**
HACS reads `hacs.json` *at the version it is considering*, not from the default
branch: `version_to_download()` resolves to the latest release tag and
`async_get_hacs_json()` fetches the file at that ref. Correcting `main` alone
changes nothing for anyone — `raw.githubusercontent.com/.../main/hacs.json` and
`.../v5.2.0/hacs.json` can disagree, and HACS only ever reads the second. Ship a
patch release with the corrected metadata; raising `manifest.json` in the same
release is what makes the existing install look stale enough to update.

## A non-finite vendor number is not a reading

`json.loads` accepts the bare `NaN` / `Infinity` / `-Infinity` literals, so a
truncated or malformed response body reaches the mapping helpers **without
raising**, and `float("nan")` then succeeds. Every guard downstream of that
point was written for `None`, and NaN slips past all of them: `_drop_none_scalars`
keeps it (NaN is not None), the coordinator's `or 0.0` keeps it (NaN is truthy),
and an `all(abs(v) < 1e-6 ...)` emptiness check reads False for it, so the day is
not treated as empty. The value then lands in the year cache and is summed into
the monthly, yearly and total rollups, where a later poll will not correct it.

`core/api_client.py::_finite_or_none` is the one place that decides what a usable
vendor number is; every coercion of a wire value goes through it, and a
non-finite result is treated exactly like an unparsable one — absent.

`OverflowError` belongs in that handler's caught tuple. `json.loads` returns an
arbitrary-precision `int` for an integer literal of any magnitude, so a body
carrying `10000…0` parses cleanly and only fails at `float()`. `OverflowError` is
an `ArithmeticError`, **not** a `ValueError`, so a handler listing only the latter
lets it escape every caller. On the `getYearData` path that is not a dropped
sample: `get_year_data` re-raises from its own `except Exception`, the aggregator
returns `None`, and the yearly coordinator silently falls back to the cache,
discarding the whole API-supplied year array over one unreadable literal.

## A hole in a series must keep its position

The day series are published twice over: as slot-keyed frames internally, and as
flat lists (`*_series_5min_w`) on the sensor attributes. The frames may hold a
hole — an unreported or unreadable slot simply has no entry — and each shape
needs the hole handled differently.

`_series_hour_kwh` folds by `slot // 12`, so a hole is harmless there.

The flat lists are not: `entities/sensor.py` copies `battery_series_5min_w`
straight onto the sensors, and every dashboard turns an array index into a clock
time with `Math.floor(index / 12)`. A hole published as a gap therefore plots
every later sample earlier in the day than it was reported. `_values` fills the
gap with `0.0` up to the frame's own last slot, making index == slot. It does
**not** pad to a fixed 288: a day in progress has not reported the rest of it,
and padding would draw readings the device never sent. An empty frame still
publishes no series at all, which is how "no battery data" stays distinguishable
from "a battery that sat at zero".

## A partial combined day response suppresses the legacy fallback

`get_daily_stats` falls back to the three legacy endpoints only when the
combined `getAllDayData` response is *entirely* unusable. A response carrying
some metrics is returned as it stands, and the endpoints are not consulted for
the metrics it omitted. The vendor documents that shape — a metric with nothing
to report can be absent from `data` while still listed in `titleParams` — and
the branch's own capture shows it for `batF`, which is normalised.

What is not normalised is the same shape on pv/grid/homeload. The coordinator
reads each total back with `float(... or 0.0)`, so an omitted `grid_in_today`
becomes a published `0.0`, `is_empty` is False because the other metrics are
non-zero, and the day is persisted into the year cache, where a later poll does
not rewrite it. That is a durable wrong zero with no error logged.

Deliberate, and the trigger is not widened for it. Widening it to a metric set
would pay for the three legacy calls on every poll whose combined response is
missing any one metric — including the permanently-absent `batF` shape — which
is exactly the request count this change removes. Two things bound the
residual: no payload in this repo shows pv/grid/homeload going absent while
others are present, so the shape is unmeasured for them; and the legacy path
collapses an omitted metric to 0.0 by the same `or 0.0` route, which predates
this change. What the change removes is the second chance, not the zero.

The batF substitution and this one are the same class of decision — an absent
metric becomes a durable zero — and `_merge_all_day_payload` records them
together. Neither is fixed here; both are recorded.

## A vendor day total can fall, a published one cannot

The vendor's `tableValue` day totals are not monotonic: one 0.1 kWh step down
and back up between polls is routine (issue #11 shows Grid Input Today going
0.2 → 0.1 → 0.2 several times in a day). Every day-total sensor is
`total_increasing`, and Home Assistant's statistics take a drop of more than
10% as a meter reset and count the next cycle from zero, so each flicker added
the whole day total again — 3.7 kWh of grid import in the Energy dashboard on a
day that read 0.4 kWh at most.

`coordinators/daily_coordinator.py::hold_day_peaks` keeps each day total at the
highest value already published for that date, and the coordinator empties that
memory when the date changes. Two limits are deliberate. A metric missing from
a poll stays missing (unavailable) rather than being filled with the held peak.
The memory is in-process, so the first poll after a Home Assistant restart is
taken as it comes; a dip landing on exactly that poll is still one reset. The
midnight finaliser and the backfill read the vendor's own figures, not the held
ones, so the year cache is unaffected.

**The version number has exactly one home.** `diagnostics.py` restated it by
hand, comment and all — `"version": "5.1.0",  # Keep in sync with manifest.json`
— and by the 5.2.0 release it was two versions stale, so a diagnostics dump
under-reported the running build. A comment cannot keep two copies of a value in
sync. It now reads `manifest.json` at import (HA runs module import in an
executor, so the file read stays off the event loop) and returns `"unknown"` if
the read or the parse fails. If you need the version anywhere else, read the
manifest — do not restate it.

## Git and history

`main` on GitHub has been rewritten more than once during this project's
cleaning passes. Before treating any local commit as "unmerged", check whether
its *content* already landed via a different commit — a stale local `main` can
sit 14 behind and 3 "ahead" while every one of those three commits is already
present upstream under another hash.

## Secret handling

The vendor MQTT credentials (`MQTT_USERNAME` / `MQTT_PASSWORD` in `const.py`)
are masked rather than removed. They ship in plaintext inside the vendor's own
Android app, so they are public by construction and no client-side scheme can
keep them secret — the masking only stops them turning up in a text search of
this repository. See the `_unmask` docstring, which says exactly that.

Two older credential values from the discovery work (a request-signing salt and
a suspected AES key) are absent from the current tree, but they do remain in
older commits that are already public on GitHub. They were left alone
deliberately: rewriting public history to remove a value that is already
mirrored and cached causes more damage than it prevents. Do not reintroduce
them into new files.

Rules for anything placed under `docs/`:

- `token`, `uid`, `nickname`, `phone` are redacted to `<redacted>`.
- Probe records must not carry a live token. The ones committed here were
  scanned for JWTs, `uid`/`nickname`/`phone` fields, and IP addresses; all
  clean.
- `tools/` is gitignored and contains `emqx_clients.json` (128 MB of vendor
  MQTT client records plus EMQX admin credentials). It must never be committed.
