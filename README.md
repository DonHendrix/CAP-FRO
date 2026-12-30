# CAP FRO flight board

A phone-friendly web page for the squadron Flight Release Officer. It shows whether squadron aircraft are airborne, where they are on a map, and raises alerts for takeoff, landing, lost signal, overdue return and emergency squawks.

- Data: the ADS-B feeds don't allow browsers to read them, so the background monitor (below) reads adsb.lol (adsb.fi as backup) and saves `state.json` on the `monitor-state` branch. The board reads that file through the GitHub API every minute. It's about 1 minute behind in flight and up to 5 to 10 minutes on the ground.
- Maps: Esri World Street Map and World Imagery.
- Settings and return times are saved in the browser on each device.
- Alerts work while the page is open. Add it to the phone's home screen for notifications.

Static site: served by GitHub Pages from the `main` branch root.

## Background email alerts

`.github/workflows/monitor.yml` runs `monitor/monitor.py` every 5 minutes. While an aircraft is airborne it checks every minute. It emails on takeoff, landing, probable landing (signal dropped while descending, within 3 nm of an airport and 1,000 ft of its elevation, then 3 min with no data; not urgent), signal lost (any other 10+ min with no data while airborne; urgent), overdue past the return time (repeats every 15 min, up to 5 emails) and squawk 7500/7600/7700.

Setup: in **Settings > Secrets and variables > Actions**, add these repository secrets:

| Secret | Value |
| --- | --- |
| `GMAIL_USER` | Gmail address that sends the alerts |
| `GMAIL_APP_PASSWORD` | A Google app password for that account (needs 2-Step Verification) |
| `ALERT_EMAILS` | Who receives alerts, comma separated |

Return times and "Confirm down safe" taps on the board reach the monitor through the ntfy.sh topic in `monitor/config.json`. Monitor state lives on the `monitor-state` branch.

The waits are `lost_minutes` (also `LOST_MIN` in `app.js`) and `landing_minutes` in `monitor/config.json`. The probable-landing limits are `landing_radius_nm` and `landing_height_ft` in `monitor/config.json`. Airport positions are in `monitor/airports.csv`, taken from [OurAirports](https://ourairports.com/data/) (public domain): US airports with 3-character FAA codes, which leaves out most private strips.

Notes: GitHub may delay scheduled runs by a few minutes at busy times. Tests: `python3 monitor/test_monitor.py`.
