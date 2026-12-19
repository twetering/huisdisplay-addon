# Huisdisplay

The hub talks to Home Assistant through the Supervisor, so no token is needed.
Leave a setting empty to switch that part off.

| Setting | What it does |
|---|---|
| `anthropic_api_key` | Claude, for voice questions and answer cards |
| `stt_provider` | Speech to text: `elevenlabs` (Scribe) or `openai` |
| `elevenlabs_api_key` / `openai_api_key` | Key for the chosen speech provider |
| `ns_api_key` | NS Reisinformatie key (free at apiportal.ns.nl) |
| `ns_station` | Departure station code, e.g. `UT` |
| `ns_station_name`, `ns_to` | Labels on the screen, e.g. `Utrecht` and `Amsterdam Centraal` |
| `ns_toward` | Only show trains whose direction or route contains one of these (comma separated) |
| `gcal_ics` | Secret iCal address(es) of Google Calendar, comma separated |
| `postcode`, `housenumber` | Waste collection calendar (Mijn Afvalwijzer) |
| `place` | Town name, used by the assistant and web search |
| `weather_entity` | Weather entity for forecasts |
| `shopping_list`, `reminders_list` | To-do lists for groceries and dated reminders |
| `dinner_auto`, `dinner_prefs` | Let Claude suggest a recipe every afternoon, and for whom |
| `strava_client_id`, `strava_client_secret` | Optional Strava app (callback domain: your Home Assistant IP); connect from the Huisdisplay panel |
| `birthdays` | `Name|YYYY-MM-DD`, comma separated: countdown 30 days before, a party on the day |
| `chime_volume` | Sound for important moments, 0 (off) to 3 (loud): rain coming, a reminder due, waste tonight, a party morning, or a card from an automation with `"chime": "alert"` |
| `quiet_start`, `quiet_end` | No chimes in between (alerts from automations still sound) |
| `speak_answers`, `tts_voice` | Say answers out loud (ElevenLabs voice id) |
| `announce_delays`, `announcer_voice`, `announce_min_delay` | Weekday mornings: a jingle and an announcement when a train within 45 minutes is late (from `announce_min_delay` minutes) or cancelled. Put your own jingle at `/share/huisdisplay/jingle.wav` (16-bit WAV) |
| `announce_trains` | Only these departures, e.g. `07:58, 08:28, 08:58, 09:28` (empty: every train 06:00-10:00) |
| `announce_lead`, `announce_interval` | Start watching this many minutes before each train; check NS every n minutes |
| `battery_interval` | Minutes between wakes on battery (default 30). Night 22:00-06:00 the display sleeps through |
| `battery_train_interval` | Minutes between wakes around your trains (`announce_trains`) on weekdays (default 5) |
| `stocks` | `Name|Yahoo-symbol`, comma separated, max 8 shown: the Beurs page (e.g. `Tesla|TSLA, ASML|ASML.AS, All-World|VWRL.AS`). Prices ~15 min delayed |
| `countdowns` | `emoji Name|MM-DD|days`, comma separated: e.g. `🎁 Pakjesavond|12-05|21` |
| `moments` | First setup of the audio moments (`name|HH:MM|days`, comma separated); after that use the settings screen. See **Audio moments** below |
| `kid_name` | Who the kids' moments talk to (default: the youngest in `birthdays`) |
| `school_region` | `noord`, `midden` or `zuid`: school holidays for `schooldagen` |
| `football_team` | Team for the `voetbal` moment, as ESPN names it (e.g. `Ajax`, `PSV`, `Feyenoord`) |
| `voice_kids`, `voice_studio`, `voice_reporter`, `voice_flits` | ElevenLabs voice ids for the moments (kids' moments; morning and studio; reporter on location; the stock flash) |

The rain radar uses the home location from Home Assistant.

The **Huisdisplay** panel in the sidebar shows the display's status, every data source, and live previews of all pages and card types. Previews and the automation API (`/api/card`, `/api/page`) only answer Home Assistant itself; the display needs nothing but its frame, voice and firmware endpoints.

The add-on also keeps `binary_sensor.huisdisplay_online`, `sensor.huisdisplay_battery`, `sensor.huisdisplay_last_seen`, `sensor.huisdisplay_page`, `sensor.huisdisplay_firmware` and `sensor.huisdisplay_render` (slowest page render in ms, with per-page hub and display timings, memory and event-loop blocking as attributes) up to date, for dashboards and automations. The panel's "Snelheid" table shows the same; slow renders are logged. Firmware updates for the display
are served from this add-on: the display installs them by itself.

## Intercom

Let the display say something from anywhere in Home Assistant (a script, an automation, a dashboard button):

```yaml
action: hassio.addon_stdin
data:
  addon: 0cda7abf_huisdisplay
  input:
    say: "Het eten is klaar!"
    from: zolder        # optional, shown on the card
    chime: ding         # optional: ding, soft, alert, party
```

`input` can also carry `card` (a card like the assistant makes) or `page`. On USB the display
checks every 10 seconds; on battery the message waits until it wakes.

## Audio moments

Short radio items with a tune of their own. Set them up in the panel: **Huisdisplay → Momenten instellen**.
Per moment you choose on/off, time, days, voice, tune(s), volume and hall reverb, and you edit the text
(placeholders like `{naam_lang}`, `{tijd}`, `{aftellen}`) or, for the radio items, the instruction to Claude.
**Luister hier** plays it in your browser without anyone at home hearing it.

| moment | what you hear |
|---|---|
| `ochtend` | morning tune, then a bulletin written by Claude: weather, the main agenda item, waste, countdowns |
| `school`, `filmpje`, `schermtijd`, `bedtijd` | a tune and one short line in the announcer's voice ("Thoooomas... filmpjestijd!") |
| `papa` | on collection days at 08:05: "Papa! GFT moet aan de straat!" with the right kind of waste |
| `beursflits` | your `stocks` as a cycling flash, over a motorbike |
| `eten` | "dinner is served" in the announcer's voice (on request, or at a time) |
| `bui` | announcement 4-40 min before a shower, at most once a day, not during quiet hours |
| `voetbal` | goal, goal-against and full-time flashes for your club (not during quiet hours) |

Days: `dagelijks`, `werkdagen`, `weekend`, `schooldagen` (no weekends, public holidays, school holidays in
your region, or all-day agenda items with "studiedag" or "vrij"), or day names like `ma wo vr`.

Sounds: every tune has a built-in default. Upload any audio file in the settings screen: the browser trims,
fades and converts it. Several files for one sound rotate per day. You can also add sounds with a new name
and pick them for any moment. Files live in /data/sounds (or /share/huisdisplay/sounds).

Play a moment from Home Assistant:

```yaml
action: hassio.addon_stdin
data:
  addon: 0cda7abf_huisdisplay
  input:
    moment: eten
```

The option `moments` (`name|HH:MM|days, ...`) only seeds the first configuration; after you save in the
settings screen, that screen is leading.
