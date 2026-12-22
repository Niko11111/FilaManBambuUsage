# 05 - Sources and evidence

Research as of **2026-08-19**. Every claim in the other documents can be traced
back to a file here. Doubt a claim, check it here rather than researching it
again.

---

## 1. Projects

| Project | Repository | License | Role here |
|---|---|---|---|
| FilaMan | `Fire-Devils/filaman-system` | MIT | target platform |
| Bambu Lab driver | `Fire-Devils/filaman-bambulab-plugin` | **no LICENSE** | read as a structural reference only |
| Spoolman API plugin | `Fire-Devils/filaman-spoolmanapi-plugin` | **no LICENSE** | reference for integration plugins |
| Bambuddy plugin | `Fire-Devils/filaman-bambuddy-plugin` | **no LICENSE** | read for comparison |
| OpenSpoolMan | `drndos/openspoolman` | MIT, (c) 2024 Filip Bednarik | origin of the consumption logic |
| Bambuddy | `bambuddy.cool` | AGPL-3.0 | alternative, not used |
| bambulabs_api | `BambuTools/bambulabs_api` | MIT, (c) 2023 Chris Ioannidis | MQTT and FTPS |
| BambuStudio | `bambulab/BambuStudio` | AGPL-3.0 | read to settle what `used_g` counts, nothing taken |

Without a LICENSE file, copyright applies undiminished and the code is all
rights reserved. **Reading is allowed, copying is not.** See `NOTICE`.

Open item: ask Fire-Devils whether the plugin repositories can get a license.

## 2. Evidence in FilaMan

Paths relative to `backend/` in `Fire-Devils/filaman-system`. The rows on the
lifecycle, the authentication dependencies and `record_consumption()` were
re-read against the source on 2026-08-20, the rest on 2026-08-18.

| Claim | Location |
|---|---|
| ZIP allow list without image formats, 10 MB limit | `app/services/plugin_service.py`, `ALLOWED_EXTENSIONS`, `MAX_ZIP_SIZE` |
| 1 MB per single file, and no hidden file at all | `app/services/plugin_service.py`, `_validate_contents()`, error codes `file_too_large` and `hidden_file` |
| Required manifest fields, required files | `app/services/plugin_service.py`, `REQUIRED_MANIFEST_FIELDS`, `_validate_structure()` |
| `plugin_type` is `driver`, `import`, `integration` | `app/services/plugin_service.py`, `VALID_PLUGIN_TYPES` |
| `plugin_key` regex, semver | `app/services/plugin_service.py`, `PLUGIN_KEY_PATTERN`, `SEMVER_PATTERN` |
| Dependencies through uv, falling back to pip | `app/services/plugin_service.py`, `_install_dependencies()` |
| Subdirectories inside the package survive installation | `app/services/plugin_service.py`, `_extract_zip()` inspects only the top ZIP level, install uses `shutil.copytree` |
| Plugins live under `/app/data/plugins/<key>/` | `app/plugins/manager.py`, namespace comment at the top |
| Drivers are imported as `app.plugins.<key>.driver` | `app/plugins/manager.py`, `load_driver()` |
| Plugin routers are mounted at **module import time**, not in the lifespan | `app/main.py`, `mount_deferred_plugin_routers(app)` on the last lines of the file |
| An integration plugin exposes only `router` and `admin_router` | `app/api/v1/router.py`, `_mount_plugin_routers()` |
| A custom lifespan makes router `on_startup` handlers inert | `app/main.py`, `FastAPI(..., lifespan=lifespan)` |
| An import error in a plugin's `router.py` only logs a warning | `app/api/v1/router.py`, `_mount_plugin_routers()`, `except Exception` |
| `DBSession`, `PrincipalDep`, `RequirePermission(key)` returning `Depends(...)` | `app/api/deps.py` |
| CSRF is enforced for writes **only below `/api/v1/`** and for `/auth/logout` | `app/core/middleware.py`, `CsrfMiddleware.dispatch()` |
| A plugin's `admin_router` is mounted with `prefix="/api/v1"` | `app/api/v1/router.py`, `mount_deferred_plugin_routers()` |
| Four worker processes, so module state exists four times | `Dockerfile`, `CMD ["gunicorn", "-w", "4", ...]`; confirmed on the test instance, 38 of 100 health calls from a worker without its own setup |
| `AuthMiddleware` runs for every path, not only for `/api/`, and fills `request.state.principal` from the `session_id` cookie | `app/core/middleware.py`, `AuthMiddleware.dispatch()` |
| Permission keys read `<entity>:<action>` and are resolved against seeded roles | `app/api/v1/printers.py` and `spools.py`, `RequirePermission("printers:update")`; `app/api/deps.py`, `resolve_user_permissions()` |
| SQLite runs with `PRAGMA foreign_keys=ON`, so declared cascades fire | `app/core/database.py`, `_set_sqlite_pragmas()` |
| `record_consumption(spool, delta_weight_g, event_at, principal=None, source="ui", note=None)` | `app/services/spool_service.py` |
| The page is resolved at request time | `app/main.py`, `@app.get("/plugin-page/{plugin_slug:path}")` |
| `show_in_nav` only lists the plugin in the drawer | `app/api/v1/system.py`, `plugin_nav()`; `frontend/src/layouts/Layout.astro`, `loadPluginNav()`; in FilaMan since 1.1.6, `frontend/src/changelog.json` |
| The frontend is a static build, so a plugin cannot add a page to it | `frontend/astro.config.mjs`, `BUILD_MODE`; `nginx.conf`, `root /app/static` with `try_files` |
| The shell is `#fm-page` with `aside.fm-sidebar` and `main`, plus `#fm-confirm-overlay` and the layout module next to it | `frontend/src/layouts/Layout.astro`; re-read against the running instance on 2026-08-22 |
| FilaMan translates every element carrying its own `data-i18n` and falls back to showing the key | `frontend/src/lib/i18n.ts`, `translatePage()` and `t()` |
| Embedding a FilaMan page in an iframe is already allowed | `app/main.py`, `allow_iframe_embedding` |
| Only drivers get a lifecycle | `app/main.py`, `plugin_manager.start_all()`; `app/plugins/manager.py`, `start_printer()` |
| Several workers, startup guarded by an exclusive `fcntl.flock`, with watchdog takeover | `app/main.py`, `_STARTUP_LOCK_PATH`, `lifespan()`, `_watchdog_try_takeover()` |
| The `BaseDriver` interface | `app/plugins/base.py` |
| The event bus carries thin notifications only | `app/core/event_bus.py`; `app/plugins/manager.py`, `event_bus.publish({"event": "slots_update", ...})` |
| `Printer.driver_config` holds the credentials | `app/models/printer.py` |
| `PrinterSlot.custom_fields["slot_index"]` | `app/models/printer.py`; `app/plugins/manager.py`, slot upsert |
| `PrinterSlotAssignment.spool_id` | `app/models/printer.py` |
| A slot assignment can only be **written** by the driver, never by an API call | `app/api/v1/printers.py`: the only slots route is `GET /{printer_id}/slots`; `POST /{printer_id}/driver/action` calls a driver method and returns its result without touching the database |
| The assignment reaches the database when the printer reports the tray back | `app/plugins/manager.py`, the slot upsert fed by the driver's emitter |
| The Bambu Lab driver names LAN-only mode and Developer Mode as conditions for assigning a spool, and one attempt on the test instance was refused | the driver's own description in FilaMan's plugin list; observed on 2026-08-20 as `{"error":{"address":"/printers/1/driver/action","description":"unauthorized user","type":1}}`, which is the printer's error format, not FilaMan's |
| `record_consumption()` flips the sign, aggregates, clamps at 0 | `app/services/spool_service.py`, `record_consumption()` |
| The Spoolman layer can write today, `/use` included | `app/plugins/spoolmanapi/service.py`, `use_spool()`, `measure_spool()`, `update_spool()` |
| `get_all_settings()` returns `currency` only | `app/plugins/spoolmanapi/service.py`, `get_all_settings()` |
| `get_extra_fields()` and `add_extra_field()` are stubs | `app/plugins/spoolmanapi/service.py` |

### FilaMan's i18n contract

| Claim | Location |
|---|---|
| Language lives in `localStorage['lang']`, falls back to `en` | `frontend/src/lib/i18n.ts`, `initI18n()` |
| Synchronised from the user profile after `/api/v1/me` | `frontend/src/lib/i18n.ts`, `syncLangFromUser()` |
| Nested JSON, dotted keys, `{name}` interpolation | `frontend/src/lib/i18n.ts`, `resolve()` and `t()` |
| DOM translated through `data-i18n`, `data-i18n-placeholder`, `data-i18n-title` | `frontend/src/lib/i18n.ts`, `translatePage()` |
| Dictionaries as one JSON file per language | `frontend/src/i18n/en.json`, `de.json`, 22 top level namespaces |

This is the contract `bambu_usage/locales/` and `page.html` mirror, so the
plugin page follows the language selected in FilaMan without a switch of its
own.

### Reference plugin filaman-spoolmanapi-plugin

| Claim | Location |
|---|---|
| Integration manifest with `page_url` and `mount_prefix` | `spoolmanapi/plugin.json` |
| The page is a single HTML file, everything inline | `spoolmanapi/page.html`, about 22 KB, one `<style>`, two `<script>`, externally only `/favicon.png` and Google Fonts |
| Two routers side by side, one of them authenticated | `spoolmanapi/router.py` |
| An own table with private `MetaData`, `create(checkfirst=True)` | `spoolmanapi/settings.py` |
| Hard wired to German, no i18n | `spoolmanapi/page.html`, `lang="de"` and literal strings |

## 2b. Evidence in bambulabs_api

Read as of 2026-08-20, MIT.

| Claim | Location |
|---|---|
| `PrinterMQTTClient(hostname, access, serial)` sets up implicit TLS, credentials and the subscription to `device/<serial>/report` | `bambulabs_api/mqtt_client.py`, `__init__` and `_on_connect` |
| `on_message_handler` hands out the **raw** paho message, so no second MQTT library is needed | `bambulabs_api/mqtt_client.py`, `_on_message` |
| A `pushall` is sent on connect, which is what makes a printer report its full state instead of only the next change | `bambulabs_api/mqtt_client.py`, `_on_connect` |
| That request on connect is a bundle of `pushall`, `get_version` and `upgrade.get_history`, sent unless `pushall_on_connect=False` (2.6.0 to 2.6.6). Firmware with Authorization Control answers the bundle with HMS_0500-0500-0001-0007; the plugin therefore switches it off and sends a lone `pushall` itself (1.1.3, as the Bambu Lab driver since 2.12.1, FilaMan issue #258) | `bambulabs_api/mqtt_client.py`, `__init__` and `_on_connect` |
| `download_file()` buffers the whole archive in a `BytesIO` | `bambulabs_api/ftp_client.py` |
| `connect_and_run` catches every exception, logs it and returns `None`, so a refused connection looks like an empty file | `bambulabs_api/ftp_client.py` |
| The FTPS socket timeout is left unset, which means block forever | `bambulabs_api/ftp_client.py`, `connect_and_run` |

## 3. Evidence in OpenSpoolMan

| Claim | Location |
|---|---|
| Network print detected by `command == "project_file"` and `url` | `mqtt_bambulab.py`, `processMessage()` |
| Local print detected by `PREPARE` to `RUNNING`, 3MF from `gcode_file` | `mqtt_bambulab.py`, `processMessage()` |
| On a local print `ams_mapping` is empty | same file, `PENDING_PRINT_METADATA["ams_mapping"] = []` |
| The mapping is reconstructed from filament changes | `mqtt_bambulab.py`, `map_filament()` |
| Change detection over `stg_cur`, `mc_print_sub_stage`, `tray_tar` | `mqtt_bambulab.py`, the condition guarding the call to `map_filament()` |
| Deduction happens **at the start**, once the mapping is complete | `mqtt_bambulab.py`, `spendFilaments(PENDING_PRINT_METADATA)` on `complete` |
| Tray number to AMS and tray, `n // 4` | `spoolman_service.py`, `spendFilaments()`, `getAMSFromTray()` |
| External spool is AMS 255, tray 254 | `config.py`, `EXTERNAL_SPOOL_AMS_ID`, `EXTERNAL_SPOOL_ID` |
| 3MF over FTPS with pycurl, user `bblp` | `tools_3mf.py`, `download3mfFromFTP()`, `setupPycurlConnection()` |
| Only the file name is used, path components discarded | `tools_3mf.py`, comment "Pull just filename" |
| `file://`, `ftp://` and `ftps://` URLs are fetched over FTPS by file name, only `http` is downloaded | `tools_3mf.py`, `getMetaDataFrom3mf()` |
| `slice_info.config`, `plate_<N>.png`, `plate_<N>.gcode` | `tools_3mf.py`, `getMetaDataFrom3mf()` |
| Filament number is 1-based, `ams_mapping` 0-based | `spoolman_service.py`, `ams_mapping[filamentId - 1]` |
| History across `prints`, `filament_usage`, `print_layer_tracking` | `print_history.py`, `create_database()` |
| Configuration through environment variables only, no interface | `config.env.template`, `config.py` |
| Mutable module level state driven from MQTT callbacks | `mqtt_bambulab.py`, `PRINTER_STATE`, `PENDING_PRINT_METADATA`; `spoolman_service.py`, `SPOOLS`, `SPOOLMAN_SETTINGS` |
| Spoolman endpoints used | `spoolman_client.py`: `fetchSpoolList`, `getSpoolById`, `patchExtraTags`, `consumeSpool`, `fetchSettings` |

The second to last row is the reason for the rule against module level mutable
state in `CONTRIBUTING.md`. It is not a hypothetical concern.

## 3b. Evidence in Bambuddy

Read as of 2026-11-24, revision `47604e5a0` (2026-10-06), AGPL-3.0. Facts about
the printers only, no code taken.

| Claim | Location |
|---|---|
| `file:///userdata/model/history/<name>` is a print started again from the printer's history or the app, and port 990 does not serve `/userdata` | `backend/app/services/print_storage.py`, `_INTERNAL_FILE_PREFIXES` and `REASON_INTERNAL_HISTORY` |
| A touchscreen start announces itself with an unsolicited `project_file` on the report topic carrying that URL | `backend/app/services/bambu_mqtt.py`, `_capture_report_project_file()` |
| The print's URL and captured mapping belong to the running print and are cleared when it ends; 18 % of the print starts in one bundle of reports had no dispatch on the request topic (touchscreen reprints, restart recovery) | `bambu_mqtt.py`, comment on `current_project_url` and the end of a print clearing `_captured_ams_mapping` |
| `file:///media/usb0/<name>` was listable and downloadable over FTPS, measured on an H2D | `print_storage.py`, comment on `_LOCAL_FILE_SCHEME` |
| `brtc://emmc/<name>` is a dispatch to internal storage, and the H2D keeps a copy in `/cache/` | `print_storage.py`, `REASON_INTERNAL_STORAGE`, `_PROBE_DIRECTORIES` |
| A 3MF is looked for in `/` first, where A1 and P1 uploads land, then `/cache/` | `print_storage.py`, `_PROBE_DIRECTORIES`, `ftp_probe_paths()` |

## 3d. Ideas from HaspelSync

`Rdiger-36/HaspelSync`, read as of 2026-12-20 (commit `ab788c9`), **GPL-3.0**.
This plugin is MIT, so nothing of its code is taken over: only what it found
out, reimplemented here.

| Claim | Location there | Here |
|---|---|---|
| A print whose sliced file the printer does not serve can be filled in from the file exported in Bambu Studio and uploaded, checked against plate and layer count first, with a second click where it does not fit | `src/gcode.js`, `judgeUploadedSlicedFile`; route `POST /api/print/{printerId}/slicedfile` (`src/routes.js`) | `late_booking.py`, `service.fill_print`, 1.2.0 |
| The sliced file is looked for up to three times, 30 s apart, because a printer may still be writing it when the job is reported | CHANGELOG, issue #179 | `tracker.FETCH_ATTEMPTS`, 1.2.0 |
| After a start a P2S keeps reporting the previous job's last `layer_num` for some seconds | `src/mqtt.js`, lines 803-858 | not taken over: not seen on the X1C yet, and `mc_percent` may be just as stale there. Wants a log of a print cancelled in PREPARE first |

## 3c. Evidence from diagnostics reports and the Bambu Lab driver

Facts the plugin's own diagnostics text brought back from a user's H2C (two AMS
and an AMS HT, Bambu Studio, cloud mode, plugin 1.0.2) and from the X1C here,
and how FilaMan's driver names the slots they point at.

| Claim | Location |
|---|---|
| The flat `ams_mapping` reports the AMS HT slot as `16`, `ams_mapping2` as `{128, 0}` | diagnostics of 2026-12-01, print from AMS 1 slot 1 and the AMS HT |
| Unused filaments read `-1` in `ams_mapping` and `{255, 255}` in `ams_mapping2` | diagnostics of 2026-11-28 and 2026-12-01 |
| For an ordinary AMS both lists agree: `4` and `{1, 0}` | diagnostics of 2026-11-28 |
| An X1C with an AMS HT reports the same slot as `128` in `ams_mapping`, an H2C as `16`; both report `{128, 0}` in `ams_mapping2`, and 1.1.0 booked the X1C print to `128-0` | diagnostics of 2026-12-01, X1C, plugin 1.1.0 |
| The same H2C later reported the AMS HT as `128` in `ams_mapping`, not `16`, with `{128, 0}` in `ams_mapping2`, and lists two external holders `254` and `255` | diagnostics of 2026-12-02, plugin 1.1.0, FilaMan 3.2.0, print from AMS 1 slot 4 and the AMS HT |
| An X1C reports `tray_now` `255` while loading and `128` while printing from the AMS HT | `/bambu-usage/status` read every 20 s during print #30, 2026-12-02 |
| The driver addresses the AMS HT units 128 to 135 as bits `16 + ams_id - 128`, after the four-tray units' 0 to 15 | `bambulab/slots.py`, `_ams_tray_bit_index`, version 2.14.2 |
| With `sync_spool_weight` (default off) and the RFID auto import on, the driver sets `remaining_weight_g` of a Bambu RFID spool to `tray_weight * remain / 100`, at most once a minute per tray, which overwrites a booking | `bambulab/spool_sync.py` (`_auto_import_rfid_spools`), `slots.py` (`_estimated_remaining_weight`), `plugin.json`, version 2.14.2 |
| The driver names an AMS slot `f"{ams_id}-{tray_id}"`, the AMS HT `128-0`, the external holders `255-254` and `255-255` | `Fire-Devils/filaman-bambulab-plugin`, `bambulab/slots.py`, version 2.14.2 |

## 4. Side finding on the SpoolmanScale documentation

`SpoolmanScale/Notes/FilaMan_Integration_Status.md` (as of 2026-04-30) records
that FilaMan's Spoolman compatibility layer is "GET only, no PATCH, unusable".
**That no longer holds.** `spoolmanapi/service.py` provides full CRUD today,
including `PUT /spool/{id}/use` and a genuine merge of `extra` into
`custom_fields`.

Verified on 2026-08-19 against the actual instance, not just against the source
on GitHub:

```
GET  http://<filaman-host>/spoolman/api/v1/info     200
GET  http://<filaman-host>/spoolman/api/v1/health   200  {"status":"healthy"}
```

The OpenAPI schema of that same instance lists, among 176 paths:

```
PUT  /spoolman/api/v1/spool/{spool_id}/use
PUT  /spoolman/api/v1/spool/{spool_id}/measure
```

That settles the GET only claim empirically.

Corrected along the way: the note that preceded this one named the wrong host
for the test instance.

Practical consequence, independent of this plugin: an existing OpenSpoolMan
instance can be pointed at FilaMan with very little work. Four of the five
functions in `spoolman_client.py` work unchanged. Only `fetchSettings()` breaks,
because it expects `data["extra_fields_spool"]["value"]` while FilaMan's
`get_all_settings()` returns `currency` alone. Roughly ten lines of defensive
parsing cover it.

That is the fastest way to try consumption tracking with FilaMan **before** this
plugin is finished. It does not replace it: an OpenSpoolMan instance still
serves exactly one printer and has no settings interface.

## 5. Not established, still open

These are plausible from the source but **not demonstrated in practice**. Stage
2 has to settle them first.

- How many uvicorn workers this instance runs, and therefore how often a
  request driven bootstrap happens. That an integration plugin has **no** startup
  hook at all is settled from the source as of 2026-08-20, see
  `02_FilaMan_Plugin_API.md` section 4.
- Whether `dependencies` in the manifest are installed for an integration plugin
  the same way as for a driver.
- Whether a newly mounted router really needs a restart while the page appears
  immediately.
- How many concurrent MQTT clients a Bambu printer in LAN mode tolerates.
  Several already run in this setup, but no reliable upper bound is known.
- Baseline before installation, measured on 2026-08-19: both
  `/plugin-page/bambu-usage` and `/bambu-usage/health` answer with 404, and the
  page reports `{"detail":"Plugin page not found"}`. The catch-all is therefore
  working and simply finds no matching plugin. That is the comparison value for
  acceptance.
