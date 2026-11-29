# TMS Tracker (Chrome extension)

Brings vessel / voyage / ETA from the steamship lines' tracking pages back into TMS.
You click **Track** on the Broker Sheet as usual; when the line's page loads, the extension sends
the tracking data that page received to TMS. A note in the bottom-right corner of the line's page
says what TMS saved. Back on the Broker Sheet, the line's ETA shows next to the sheet's ETA
(green ✓ = same day, amber = different date) and the row drawer has the details.

It never opens pages or contacts the lines by itself: it only forwards what your own browser
already loaded, and only on the lines' sites listed in manifest.json.

## Install (Chrome)
1. On the Broker Sheet click **Install tracker** and download tms-tracker-<version>.zip, then unzip it
   to a folder you'll keep (e.g. Documents\tms-tracker, without the version so updates can go over
   it). Chrome loads it from there, so don't delete the folder.
2. Open `chrome://extensions`, turn on **Developer mode** (top right).
3. Click **Load unpacked** and pick the unzipped folder (the one containing manifest.json).
4. Open or reload TMS once while signed in, so the extension picks up your sign-in.

To update: unzip the new version over the same folder, then click the reload arrow on the
extension's card in `chrome://extensions`.

## Lines
- Maersk: read fully (vessel, voyage, ETA with first/previous ETA, departure, arrival, discharge).
- ONE, Evergreen, MSC, HMM, Hapag-Lloyd, COSCO, ZIM, Wan Hai, CMA CGM: captures are saved but not
  read yet. Readers are written on the server (api/tracking_api/parsers.py) from saved captures,
  then POST /api/tracking/reparse reads the old captures too. What gets captured per line comes from
  GET /api/tracking/rules, so it changes without reinstalling. Adding a new site does need a new
  version of the extension (its address must be in manifest.json).

## Releasing a new version
Bump "version" in manifest.json, then run `python3 scripts/build-tracker.py`. It writes
ui/tms-tracker-<version>.zip, removes the old zip and updates TRACKER_VERSION in ui/broker.html,
so people on an older version see "Update tracker".
