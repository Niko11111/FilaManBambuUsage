# 03 - Data sources on the Bambu printer

Reference for the two sources this plugin draws from: the MQTT state and the
3MF file. Read out of OpenSpoolMan's `mqtt_bambulab.py`, `tools_3mf.py` and
`spoolman_service.py` (MIT), and out of `bambulabs_api` (MIT).

---

## 1. Access

Everything runs over the local network, no Bambu cloud.

| | Value |
|---|---|
| MQTT | TLS, port 8883, user `bblp`, password is the access code |
| FTPS | port 990, explicit, user `bblp`, password is the access code |
| Topic | `device/<serial>/report` |

Host, serial and access code sit in `Printer.driver_config`, filled by the
Bambu Lab driver through its `config_schema` (`host`, `serial`, `access_code`,
`printer_model`). **The plugin does not ask for them again.**

### Why bambulabs_api and not pycurl

OpenSpoolMan builds its FTPS connection with pycurl (`FTP_SSL = FTPSSL_ALL`,
`FTPSSLAUTH = FTPAUTH_TLS`). pycurl is a C extension and needs a compiler and
`libcurl-dev` inside the container. Installed through `dependencies` in the
manifest, that would mean a build on every plugin installation, with the
failure modes that implies.

`bambulabs_api` (MIT, 2.6.6) depends only on `paho-mqtt` and `pillow`, both
available as wheels, and provides both halves:

```python
from bambulabs_api import Printer
p = Printer(ip_address, access_code, serial)
p.ftp_client          # PrinterFTPClient: listing, download, images
p.get_state()         # GcodeState
p.get_file_name()
p.get_percentage()
```

An additional benefit: FilaMan's Bambu Lab driver already declares
`bambulabs_api>=2.6.0` as a dependency. With both plugins installed, the library
is there regardless.

**Two things about `PrinterFTPClient` this plugin works around**, read out of
`bambulabs_api/ftp_client.py`:

- `download_file()` collects the whole archive into a `BytesIO`, so a 3MF of
  tens of megabytes lands in the worker's memory.
- Its `connect_and_run` decorator wraps the call in `except Exception`, logs the
  failure and returns `None`. A refused connection is therefore
  indistinguishable from an empty file, and a print would be booked at zero
  instead of recorded as `no_3mf`.

`threemf.py` uses the class for its implicit FTPS handshake, which is the part
worth having, and drives `connect`, `login` and `retrbinary` itself, streaming
to disk. It also sets the socket timeout the library leaves unset, which
otherwise means "block forever" on a silent printer.

## 2. MQTT state

The printer sends partial updates. The state has to be carried along and
merged, because a single message is rarely complete. OpenSpoolMan keeps
`PRINTER_STATE` and `PRINTER_STATE_LAST` for this and compares transitions.

> Note for our implementation: OpenSpoolMan keeps both as module level globals
> mutated from MQTT callbacks. That is exactly what this project forbids, see
> `CONTRIBUTING.md`. The same state belongs on the listener object.

### Relevant fields under `print`

| Field | Meaning | Needed for |
|---|---|---|
| `command` | `project_file` marks a submitted print job | print start, network print |
| `url` | where the 3MF is: a download on a cloud print, a file on the printer otherwise, see below | fetching the 3MF |
| `gcode_state` | `IDLE`, `PREPARE`, `RUNNING`, `PAUSE`, `FINISH`, `FAILED` | start and end |
| `print_type` | `local` or `cloud` | which path applies |
| `gcode_file` | path of the 3MF on the printer | fetching the 3MF over FTPS |
| `subtask_name` | job name | display |
| `subtask_id` | job identifier | making a print unique |
| `ams_mapping` | list, the global tray number per slicer filament | **the core of the mapping** |
| `ams_mapping2` | list, `{ams_id, slot_id}` per slicer filament, newer firmware | wins over `ams_mapping` where it names an AMS slot |
| `mc_percent` | progress in percent | display, later the abort proportion |
| `layer_num`, `total_layer_num` | layer progress | stage 4 |
| `ams.tray_now` | tray feeding now, numbered like `ams_mapping`; `255` while loading, an X1C's AMS HT `128` | display of the active slot, kept per print in the diagnostics |
| `ams.tray_tar` | target tray on a change, `254` external, `255` back into the AMS | stage 3 |
| `stg_cur`, `mc_print_sub_stage` | stage in the sequence, `4` is a filament change | stage 3 |
| `ams`, `vt_tray` | AMS slots and external spool | used by the Bambu Lab driver, not needed here |

### ams_mapping and the tray numbers

`ams_mapping` is a list over the slicer filaments. The value is a **global** tray
number across all AMS units, and `-1` means unused.

```
"ams_mapping": [1, 0, -1, -1, -1, 1, 0]
```

The conversion, as OpenSpoolMan does it in `spendFilaments()`
(`getAMSFromTray(n) = n // 4`):

```
ams_id  = tray // 4
tray_id = tray %  4
```

FilaMan stores the same thing as a string in
`PrinterSlot.custom_fields["slot_index"]`, formatted `"<ams_id>-<tray_id>"`.
That gives the bridge:

```python
EXTERNAL_SLOT_INDEX = "255-254"     # external spool, AMS 255, tray 254

def tray_to_slot_index(tray: int) -> str:
    if tray < 0:
        return EXTERNAL_SLOT_INDEX
    return f"{tray // 4}-{tray % 4}"
```

The constants `255` and `254` come from OpenSpoolMan's `config.py`
(`EXTERNAL_SPOOL_AMS_ID`, `EXTERNAL_SPOOL_ID`, marked "don't change" there) and
agree with what FilaMan's Bambu Lab driver checks for the external slot in
`health()`.

### ams_mapping2, where the arithmetic breaks

`tray // 4` only holds for ordinary AMS units. Newer firmware sends a second
list beside it, one entry per slicer filament, naming unit and slot apart. An
H2C with two AMS and an AMS HT, printing from AMS 1 slot 1 and from the AMS HT
(diagnostics of 2026-12-01):

```
"ams_mapping":  [0, -1, -1, -1, -1, -1, -1, -1, 16]
"ams_mapping2": [{"ams_id": 0,   "slot_id": 0},
                 {"ams_id": 255, "slot_id": 255},  ... seven of these ...
                 {"ams_id": 128, "slot_id": 0}]
```

The flat list calls the AMS HT `16`, which `tray // 4` turned into `"4-0"`, a
slot that does not exist. An X1C calls the same AMS HT slot `128`, which became
`"32-0"`, just as wrong. Both spellings have a rule behind them: the unit id
itself, or counted on after the four-tray units 0 to 3, so unit 128 is 16, which
is also how FilaMan's driver addresses the AMS HT (`slots.py`,
`_ams_tray_bit_index`, `16 + ams_id - 128`). Since 1.1.1 `tray_to_slot_index`
reads 128 to 135 and 16 to 23 as AMS HT units, which fixes the flat fallback and
the active slot (`tray_now`, X1C print #30: `128`, shown as `"32-0"` before).
The spelling is not tied to the model: the same H2C sent `16` on 2026-12-01 and
`128` on 2026-12-02, both times with `{128, 0}` in `ams_mapping2`.
Whether an H2C's `tray_now` uses 16 or 128 is not confirmed yet; the diagnostics
text keeps each value it sees during a print under "trays seen" to find out.
`ams_mapping2` says `128-0`, which is how FilaMan's
Bambu Lab driver names the AMS HT (`slots.py`, `f"{ams_id}-{tray_id}"`, checked
against driver 2.14.2). So `rules.resolve_slot_indexes` takes, per filament:

| `ams_mapping2` entry | Result |
|---|---|
| `{ams_id, slot_id}` with `ams_id` other than 255 | `"<ams_id>-<slot_id>"` |
| `ams_id` 255 | not an AMS slot, falls back to `ams_mapping`. `{255, 255}` is an unused filament, which the 3MF does not list, so it is never resolved. Any other `slot_id` under 255 is the external holder, and which one the left and right holder get is not confirmed by a real report yet |
| missing, or not a usable pair | falls back to `ams_mapping` |

The merged printer state keeps every field until a report overwrites it. A
report that brings `ams_mapping` without `ams_mapping2` therefore clears the
old `ams_mapping2` (`report.merge_report`), so a job from a sender that writes
only the flat list is never resolved against the previous job's pairs.

For an ordinary AMS both lists agree: the same H2C reported `ams_mapping`
`[-1, 4, -1]` and `ams_mapping2` `{1, 0}` for filament 2, both `"1-0"`.
Printers and firmware without `ams_mapping2` resolve exactly as before.

### Detecting the start of a print

**Network and cloud prints.** `print.command == "project_file"` with `print.url`
set. `ams_mapping` is present. If it is missing, the external spool is meant.

`url` is not always a download; its scheme says where the 3MF is:

| `url` | Meaning | How the 3MF is fetched |
|---|---|---|
| `http://`, `https://` | cloud print | HTTP download |
| `ftp:///<name>` | sent to external storage | FTPS, found in `/` |
| `brtc://emmc/<name>` | sent to the internal storage of an H2 series printer | FTPS, the printer keeps a copy in `/cache/` |
| `file:///userdata/model/history/<name>` | started again from the printer's own history; on an H2C also a print sent from Bambu Studio | FTPS by file name: `/userdata` itself is not served, but on the H2C the 3MF was found in `/` or `/cache/` |
| `file:///media/usb0/<name>` | started from a USB stick or card | FTPS by file name |

Seen on an H2C and an H2D, the latter documented in Bambuddy, see
`05_Research_Sources.md`. On the H2C a print sent from Bambu Studio reported
`file:///userdata/model/history/<name>` (24.11.2026, a user's report), which
Bambuddy reads as a restart from the history only. With 1.0.1 the same user
confirmed (25.11.2026, cloud mode) that prints from Bambu Studio, from the SD
card and from internal storage on the panel all got their 3MF and were booked.
What URL the latter two reported, and which directory held each file, was not
recorded.

Everything that is not `http` or `https` is looked for over FTPS by its file
name, in `/` and then `/cache/`. A `/userdata/` miss carries its own message,
because it is a limit of the printer and no network fault to chase.

**The announcement can be missing.** `url`, `ams_mapping` and `ams_mapping2`
come with the `project_file` message shortly before the job starts, and no
later report repeats them. On 2026-12-21 a user's X1C started print #17 from
Bambu Studio and that message never reached the plugin; the merged state still
held the link and the slots of print #16 from the day before, so #17 was
recorded with #16's expired link (HTTP 403) and slot 0-2, while the printer
drew from 0-1. Bambuddy counted 18 % of print starts without a dispatch seen
(`05_Research_Sources.md`). From 1.2.1 the three fields are forgotten when the
printer leaves a print, by FINISH, FAILED or straight to IDLE after being
switched off (`report.left_a_job`, `report.forget_job`); the first report a
listener sees forgets only what it carries itself, because a `project_file`
merged before it belongs to the job about to start. A job without its own announcement starts
with no link and no slots and is recorded as `no_3mf`, to be filled in with the
spool chosen by hand. A `gcode_file` that only names the G-code inside the 3MF
(`/data/Metadata/plate_1.gcode`) is no file to fetch either
(`report.file_to_fetch`), and the printer line says so (`noFile`). Two jobs
back to back without an end in between are not covered.

**Local prints.** `print_type == "local"` and `gcode_state` moving from
`PREPARE` to `RUNNING`. The 3MF is named in `gcode_file` and has to be fetched
over FTPS. **There is no `ams_mapping`.**

For the local case OpenSpoolMan reconstructs the mapping during the print: it
counts filament changes and assigns each newly targeted tray the next filament
from the order found in the plate gcode. A change is considered detected on
`stg_cur == 4` with certain preceding states, on `mc_print_sub_stage` moving
from `4` to `2`, on `tray_tar == "254"`, or on `stg_cur` `13` followed by `24`.

**That heuristic is the most fragile part of OpenSpoolMan.** It depends on
undocumented state numbers in the printer firmware. This is why local prints are
deferred to stage 3 here, see `01_Design.md` section 6.1.

## 3. The 3MF file

A 3MF is a ZIP. Three entries are of interest.

### Metadata/slice_info.config

XML. Provides, per plate, the filaments with their estimated consumption. This
is the number that gets deducted.

```xml
<plate>
  <metadata key="index" value="1"/>
  <filament id="1" type="PLA" color="#FFFFFF" used_m="12.34" used_g="41.2"
            tray_info_idx="GFA00"/>
</plate>
```

| Attribute | Meaning |
|---|---|
| `id` | slicer filament number, **1-based**. `ams_mapping` is 0-based, so `ams_mapping[id - 1]` |
| `type` | material |
| `color` | colour in the slicer |
| `used_g` | estimated consumption in grams |
| `used_m` | estimated length in metres |
| `tray_info_idx` | Bambu material identifier, for example `GFA00` |

The 1-based `id` against the 0-based index is a classic off-by-one.
OpenSpoolMan writes `ams_mapping[filamentId - 1]` for it.

#### What used_g counts, and what it cannot

**The purge is already in it.** Read out of BambuStudio (AGPL-3.0, nothing
taken, as of 2026-08-20):

- `PlateData::parse_filament_info()` in `src/libslic3r/Format/bbs_3mf.cpp`
  derives `used_g` from `print_statistics.total_volumes_per_extruder`.
- `GCodeProcessor::UsedFilaments::update_flush_per_filament()` in
  `src/libslic3r/GCode/GCodeProcessor.cpp` adds the flushed volume into exactly
  that total, not only into `flush_per_filament`.
- The wipe tower lands in the same total through `increase_wipe_tower_caches()`.
- `m_result.print_statistics.total_volumes_per_extruder =
  m_used_filaments.total_volumes_per_filament` closes the chain.

So the estimate covers the model, the support, the wipe tower and the material
flushed on a filament change. The flush is even split between the outgoing and
the incoming filament, by how much of the old one was still sitting in the
nozzle. **This plugin therefore books the purge automatically and must never add
anything on top of `used_g`.**

What the estimate cannot cover is everything the printer extrudes outside the
sliced job: loading or unloading a filament from the AMS menu, a calibration
line, a purge after a change made by hand. None of that appears in the 3MF or in
any MQTT field this plugin reads, so booking it would mean inventing a constant
and guessing which spool to charge. Deliberately out of scope, see
`01_Design.md` section 10.

### Metadata/plate_<N>.png

The plate preview. `<N>` is the plate id from `slice_info.config`. This is
exactly the image OpenSpoolMan shows in its history, and the answer to the
question of how gcode files are represented: it comes out of the 3MF, not out of
the gcode.

It goes into `bambu_usage_prints` as a BLOB, because the ZIP may not carry image
files. See `01_Design.md` section 8.1.

### Metadata/plate_<N>.gcode

The actual gcode. It is large, tens of megabytes, and must never be read into
memory as a whole, only line by line out of the open ZIP entry. Reading it is
fast enough: 1.13 million lines of a 33 MB plate took one second.

Everything below was read out of three real files sliced by BambuStudio
02.08.02.60, not out of documentation, because there is none.

| Thing | What it looks like |
|---|---|
| Start of a layer | `; CHANGE_LAYER`, immediately followed by `; layer num/total_layer_count: 3/72` |
| Layer count | `; total layer number: 72` in the header block |
| Extrusion mode | relative, `M83`. No `M82` in any of the three |
| Tool selection | `T0` to `T15`. **`T255`, `T1000` and `T1100` also appear and are markers, not filaments** |
| Filament numbering | tool `T3` is the slicer's filament `4`, so one-based against zero-based |
| Extruding commands | `G0`, `G1`, **`G2`, `G3`**. Arcs carried 23 per cent of the material in one print, and summing only `G1` loses that quarter silently |

**The totals in the file cannot be reproduced by summing E, and they do not have
to be.** BambuStudio counts only extrusion it can attribute to a role, so the
prime line in the start gcode and what the AMS pushes out while loading are in
the file but not in `; total filament length [mm]` or in `slice_info.config`.
Measured: summing every E from the first layer marker onwards overshoots the
slicer by 0.2 per cent on a main filament and by 5 to 6 per cent on filaments
that are only used for a few layers, where the flush at a tool change weighs
heavily and the slicer splits it between the outgoing and the incoming filament.

The classifier that would explain the difference is undocumented and free to
change with the next release, so this plugin does not chase it. The slicer
already publishes the amount as `used_g`. What it does not publish is **the
shape of the curve**, and that is all the gcode is read for: the share of each
filament that each layer has used. A systematic overshoot then cancels, because
it sits in the numerator and the denominator alike.

`tools/check_gcode.py` runs the parser over a real file and checks the
properties the design rests on: one share per layer, as many layers as the
header declares, every curve rising and ending at exactly 1.0.

## 4. What this means for fetching

- The 3MF is fetched and read **once per print**, never repeatedly.
- The download needs a timeout and must not block the listener.
- If it fails, the print is still recorded, with status "3mf missing". A print
  that vanishes without trace is worse than one without numbers.
- The printer holds several files with similar names. When fetching over FTPS,
  OpenSpoolMan deliberately takes only the file name and discards path
  components, so as not to reach into other directories. Worth keeping.
