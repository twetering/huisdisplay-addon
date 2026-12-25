# Changelog

## 0.12.0
- Christmas morning (25 December 2026, 10:00): two wrapped presents appear with sleigh bells and Santa.
  Any button opens them: first the lids fly off, then the gift. OK plays it again, the other
  buttons page on; until midnight the page "Kerst" stays in the rotation.
  Own sounds: `kerst_aankomst`, `kerst_openen`, `kerst_cadeau` (without them, synth bells play).

## 0.11.1
- New moment `papa`: at 08:05 on collection days, "Papa! GFT moet aan de straat!" in the announcer's
  voice, with the right kind (GFT, papier, restafval, PMD; two on one day: "GFT en papier moeten ...").
  Silent on other days. Which kinds count, the text and the time are set in the settings screen.
  New tune `piep`: a bin lorry reversing.

## 0.11.0
- Settings screen for the moments (panel → **Momenten instellen**): per moment on/off, time, days, voice,
  tune(s), volume, hall reverb, and the text or the instruction to Claude. **Luister hier** plays a moment
  in your browser; **Op het display** sends it to the display. Saved in /data/moments.json; the option
  `moments` only seeds the first configuration.
- The kids' moments are now one short line in the announcer's voice with some hall ("Thoooomas...
  filmpjestijd!"). Speech that is the same every day is cached, so it costs nothing after the first time.
- Upload any audio file (mp3, wav, m4a) as a tune: the browser trims, fades and converts it. Several files
  per sound ("als variant") rotate per day. New sounds can get their own name and be picked for any moment.
- Shower announcements at most once a day. The waste moment is gone.
- Football: tunes for goal, goal against and full time, a crowd bed under the reporter.
- Every moment is capped (default 20 s, with a fade) to keep the house quiet.

## 0.10.0
- Audio moments: small radio items with a fixed tune of their own, at set times or when something happens.
  Turn them on with the new option `moments`, e.g.
  `ochtend|08:00|werkdagen, school|08:15|schooldagen, filmpje|16:30, schermtijd|17:30, bedtijd|19:15, afval|19:30, beursflits|17:45|werkdagen, bui, voetbal`.
  - ochtend: morning bulletin (weather, agenda, waste, countdowns), written fresh by Claude every day.
  - school / filmpje / schermtijd / bedtijd: for the kids, a fixed core sentence with today's data around it
    (which coat, gym bag, countdowns, dinner) and alternative phrasings per day.
  - afval: the evening before collection, a Langs de lijn-style dialogue from the pavement.
  - beursflits: your stocks as a cycling flash (who attacks, who gets dropped).
  - bui: station-style announcement a few minutes before a shower.
  - voetbal: goal and full-time flashes for `football_team` (Eredivisie, cup, Europe).
  - eten: "dinner is served" in the announcer's voice, on request only (panel, or `{"moment": "eten"}`).
- `schooldagen` skips weekends, public holidays, school holidays in `school_region` (Rijksoverheid
  open data) and all-day agenda items with "studiedag" or "vrij".
- Every tune can be replaced by your own WAV (panel → Momenten, or /share/huisdisplay/sounds/<name>.wav).
- New voice options `voice_kids`, `voice_studio`, `voice_reporter`, `voice_flits`; `kid_name`.
- Battery displays wake for each timed moment, and every 5 min while your team plays.

## 0.9.1 (firmware 0.1.8)
- Fix: the display still stayed awake on battery after 0.9.0. Its "charge complete" pin also reads
  active without a charger, so it kept claiming USB. That pin now only counts at a full cell (>= 4.1 V),
  and the hub decides from the raw pins (firmware >= 0.1.7) instead of the display's own verdict.

## 0.9.0 (firmware 0.1.7)
- Battery lasts weeks instead of ~1.5 days. The display could think it was on USB after being unplugged
  from a computer, so it never slept; firmware 0.1.7 checks the USB host properly, and the hub tells a
  display to sleep when its battery drains while it claims USB.
- Smart wake schedule on battery: every 30 min (on the clock), every 5 min around your trains on weekdays,
  every 15 min when rain is coming, asleep 22:00-06:00. New options `battery_interval`, `battery_train_interval`.
- On battery a timed wake goes straight back to sleep (no 30 s idle, no extra downloads), wifi reconnects
  without scanning, and the display returns to 'Nu' after 10 minutes without a button.
- Removed the news page and podcasts (options `news_feed`, `podcasts`).

## 0.8.1
- The hub no longer freezes for seconds: heavy libraries load at startup (the first voice question after a
  restart used to block everything for ~6 s), the calendar is parsed in a worker thread.
- Agenda always shows the full week (the 'Nu' page could limit it to 3 days).

## 0.8.0 (firmware 0.1.6)
- Much faster paging: pages only read the cache (stale-while-revalidate); a background warmer keeps every
  source fresh, so no page waits on the internet. A never-fetched source waits at most 2.5 s.
- News page 100x faster (text fitting was quadratic on long summaries); dither fills and art generation
  no longer block the hub (cached, art in a worker thread).
- Firmware 0.1.6: buttons are read by a separate task, so presses during loading are never lost; several
  quick presses jump several pages in one refresh. Shorter network timeout.
- Measurements: render time per page, the display's fetch/draw time, event-loop blocks and memory in the
  panel ("Snelheid"), at /api/perf and in `sensor.huisdisplay_render`; slow renders are logged.

## 0.7.0
- Beurs page: price, day change and a one-month mini chart per stock (option `stocks`, Yahoo Finance symbols).
- Ask the assistant about your stocks (prices and movement, never buy/sell advice).

## 0.6.5
- Air alert goes above the countdown; shorter air messages; card text stays clear of the sticker.

## 0.6.4
- Announcer watches only your trains (`announce_trains`), from `announce_lead` minutes before departure, checking every `announce_interval` minutes.
- No more extra wake-ups on battery.

## 0.6.3
- Announcer runs in the background: NS is checked every minute on weekday mornings (06-10),
  whatever page the display shows; USB displays speak within ~70 s of NS knowing the delay,
  battery displays wake every 3 minutes in that window.
- Platform changes are announced too.
- All spoken text spells numbers out in Dutch ("8:28" -> "acht uur achtentwintig").

## 0.6.2
- Announcer voice settings: stability and similarity (defaults 0.2 / 0.95, good for cloned voices).

## 0.6.1
- Upload your own announcement jingle (WAV) from the panel.

## 0.6.0
- Chess position of the day: openings, traps and mini-games to set up and play from.
- Air-quality alert on the home page with a soft chime (fine dust, humidity, or the air-quality sensor).
- Sunrise and sunset on the weather page.
- Intercom form and quick buttons in the Huisdisplay panel, plus an announcer demo button.
- Announcer: every delay from 1 minute (setting), own jingle from /share/huisdisplay/jingle.wav, broadcaster voice.

## 0.5.0
- Intercom: `hassio.addon_stdin` (or `/api/say`) makes the display speak a message.
- Station announcer: gong + announcement for morning train delays and cancellations.
- New pages: Nieuws (NOS headlines + newest podcast episodes), Kunst (generative art of the day),
  Pokémon of the day (dithered artwork and a Dutch fact for kids).
- On USB the display checks every 10 seconds.

## 0.4.1
- Spoken answers kept to two short sentences.

## 0.4.0
- Display firmware 0.1.5: chimes, the green LED only lights during updates, hold DOWN to switch off also on USB.
- Chimes for rain coming, reminders, waste tonight, party mornings and automation cards (`"chime": "alert"`), with quiet hours.
- Answers are spoken out loud (ElevenLabs); switch off with `speak_answers`.
- On battery the display sleeps through the night and wakes fresh for the morning.

## 0.3.0
- Huisdisplay panel in the Home Assistant sidebar: display status, data sources, live previews.
- Home Assistant entities for online state, battery, last seen, page and firmware.
- New card blocks: countdown, bars, quote, progress, sticker, emoji_row; emoji everywhere (Noto Emoji).
- Countdowns (pakjesavond, Kerst, birthdays) on the home page; a party on the day itself.
- Little touches: cat ears while listening, paw prints while thinking, seasonal marks in the header.
- Security: previews and automation API only for Home Assistant; voice questions rate-limited.

## 0.2.2
- Fix voice questions (numpy was missing).
- No more request URLs in the log (the calendar address is secret).

## 0.2.1
- Display firmware 0.1.4: hubs can hand a display over to another hub, and it never downgrades.
- House page skips unavailable devices.

## 0.2.0
- First add-on release: time-of-day home page, rain only when it rains,
  trains, calendar, house, waste, reminders, packages, Strava, voice with Claude.
