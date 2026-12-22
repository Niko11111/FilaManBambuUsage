# FilaManBambuUsage

**A plugin for [FilaMan](https://github.com/Fire-Devils/filaman-system) that
deducts the filament a Bambu Lab print used from the matching FilaMan spools,
by itself.**

It attaches to every Bambu Lab printer FilaMan already knows, notices when a
print starts, reads the 3MF the printer is working from, and books the consumed
grams against the right spool when the print ends. Nothing has to be configured
twice: the credentials and the AMS slot assignments come from the printer that
is already set up in FilaMan.

![The running print, with progress, per filament figures and the plate preview](docs/images/printing-now.jpg)

## What it does

- **Watches every printer** whose `driver_key` is `bambulab`, over its own MQTT
  connection, and follows `gcode_state` from start to finish
- **Reads the 3MF** off the printer over FTPS at print start: consumption per
  filament, the plate preview, and the **share of each filament used at every
  layer**, streamed out of the plate gcode
- **Maps slicer slots to spools** through `ams_mapping2` (unit and slot, which
  is what tells an AMS HT apart), `ams_mapping` where a printer sends only that,
  and FilaMan's own `PrinterSlotAssignment`, and where there is no assignment,
  by the **RFID tag of the tray**: the printer reports a uuid per tray, FilaMan
  keeps the same value on the spool as `rfid_uid`. Anything that still cannot
  be resolved stays open rather than guessed at
- **Books through FilaMan's own `SpoolService`**, so the movement appears in the
  spool log like any other, with `source = bambu_usage`
- **Deducts an aborted print at the share it actually reached**, taken from the
  layer curves rather than from the percentage of time, because a filament used
  only in the last third costs nothing when the print stops halfway
- **Keeps a history** with plate previews, cost per print, deviation from the
  slicer's estimate, search and filters, and correction by hand: reassign a
  spool (which moves the booking with it), correct an amount, delete an entry
- **Fills in a print the printer would not hand the file of**: once it has
  ended, its usage is added from an earlier print of the same file, or from the
  3MF exported in Bambu Studio and uploaded on the page. A preview shows the
  spools it goes to and says where the source may not be the file the printer
  ran. On an X1C this is what the button on the card after a finished print
  does when it prints the job again: it takes the file from the printer's
  internal storage, which the printer does not hand out. The same file started
  from the SD card's file list is booked by itself
- **Follows the AMS filament backup**: when the printer carries a print on from
  another tray because a spool ran empty, the filament is split between both
  spools at the point of the change
- **Warns while a print runs** when the assigned spool does not hold enough for
  what is left to print, and names a spool of the same material and colour that
  the AMS filament backup can take over with
- **Sits inside FilaMan's navigation** while the page is open, since FilaMan
  1.2.45 renders a plugin page in its own shell. That mechanism came out of this
  plugin as an upstream pull request, so every plugin gained it, not only this
  one

![Choosing a spool, with what the print still needs](docs/images/spool-picker.jpg)

## Status

**Version 1.2.1. It works, and it has booked a real print.**

### Proven on hardware

- **A full print, booked.** Detected, 3MF fetched over FTPS, slicer filament 4
  resolved to AMS slot 1-3 and from there to spool 25, 34.09 g booked, the spool
  went from 525.01 g to 490.92 g, and the movement appears in FilaMan's spool
  log with `source = bambu_usage`.
- **Resolving a spool by the RFID tag of its tray**, 21 August 2026. A two
  colour print: the row whose spool carried its Bambu uuid resolved by itself,
  with nobody assigning anything, and the row next to it, whose spool carried no
  tag, stayed open rather than being guessed at. FilaMan's own slot assignments
  stayed empty throughout: we read, we do not write.
- **Deducting an abort at the share it reached**, same print. Stopped at 95.8 %
  of the layers, the blue filament was booked 2.09 g of its 2.45 g estimate,
  which is the 85 % its layer curve had reached, not the 96 % a count of layers
  would suggest. The other filament was finished before the stop and cost all of
  it. The spools show it: 488.46 g to 486.37 g.

### What nobody has tried yet

Written down plainly, because it is the second thing worth knowing:

- **Two printer models have run it: an X1C here, and an H2C with two AMS and
  an AMS HT at a user's**, whose diagnostics reports are what the AMS HT fix is
  built on. P1, A1, H2D and H3C are untouched, and the external holder on the
  H2 series still resolves the way it did before `ams_mapping2` was read.
- **No spool change mid print**, as auto refill would cause. The code splits a
  filament row at the moment of the change and books both halves separately,
  and that path has only ever run in tests.
- **No real fault.** A print somebody stops is told from one that broke by
  whether the printer left an error code behind. That reading is an assumption;
  the code is stored with every print so the first real fault shows whether it
  stands the right way round.
- **Not together with FilaMan's scale.** FilaMan can assign a spool to a slot
  itself within a time window after weighing it (`auto_assign_enabled`, off by
  default), which would cover spools with no Bambu tag. Where FilaMan has an
  assignment ours yields to it, so the two should complement each other, but
  that combination has never been tried.
- **Local prints**, started from the printer's display, are booked where the
  printer hands out their file: on an X1C, from the SD card's file list, yes;
  from the button that prints the last job again, no, and such a print has to
  be filled in by hand (see above). Other models are untested. Reading the
  filament order out of the plate gcode instead is not built.

### One limit of the tag route

It reads FilaMan's `rfid_uid`, and that field holds whatever was put there. A
scale writes the tag it read, which for a third party spool is an NTAG the
printer never reports. So the tag route covers spools carrying their Bambu uuid,
and for the rest a spool is picked by hand once, or FilaMan's scale assigns it.

The test suite runs on the standard library alone.

## How it works

```
MQTT (print.gcode_state, ams_mapping, subtask_id)
   -> print start recognised
FTPS (bambulabs_api)
   -> 3MF: used_g per filament, plate preview, layer curves from the gcode
FilaMan (PrinterSlot, PrinterSlotAssignment)
   -> which spool sits in which tray
print ends
   -> SpoolService.record_consumption(), one booking per spool
```

The plugin keeps its own tables under a private `MetaData`, so Alembic never
touches them and they survive an update. It never writes into FilaMan's own
tables, with one exception that is the whole point: the spool booking, and that
goes through FilaMan's service rather than around it.

## What it deliberately does not do

AMS overview, assigning a spool to a tray, reading RFID, auto matching. FilaMan's
Bambu Lab driver already does all of that, better than a reimplementation could.
This plugin only reads that state. It also does not talk to the Spoolman
compatibility API, and it does not write `printer_slot_assignments`, because the
driver owns that table and rewrites it from the printer's own reports.

## Installing

1. In FilaMan, go to **Admin, Plugins**
2. Upload `bambu_usage-<version>.zip` from the
   [releases page](https://github.com/Niko11111/FilaManBambuUsage/releases), or
   build it yourself, see below
3. **Bambu Usage Tracking** appears in the navigation

No restart is needed for the page, FilaMan resolves plugin pages per request.
The router is mounted at startup, so a first installation does need one restart
before the endpoints answer.

## Requirements

- **FilaMan 2.0.6 or newer.** The package carries its own sidebar icon as an
  SVG, and FilaMan accepts `.svg` in a plugin ZIP only from 2.0.5 on, with the
  icon handling fixed in 2.0.6. An older FilaMan refuses the upload. Version
  0.9.0 is the last one that installs on 1.2.45 to 2.0.4
- At least one printer with `driver_key == "bambulab"`, which is where host,
  serial and access code come from
- The printer reachable on the LAN over MQTT and FTPS. The Bambu cloud is not
  used

If FilaMan holds no slot assignment for a tray, the print still lands in the
history: its rows are marked as open and a spool can be picked by hand, after
which the booking runs as usual.

**Do not use it together with Bambuddy's usage tracking for the same printer.**
If Bambuddy also books its usage into FilaMan, through the Bambuddy plugin or
the Spoolman API, every print is deducted twice. A printer that FilaMan knows
only through the Bambuddy driver is not tracked by this plugin at all, since it
only follows printers with `driver_key == "bambulab"`.

**Leave "Synchronize Estimated Spool Weight" off in the Bambu Lab driver.** The
option is off by default. Switched on together with the automatic RFID import, it
sets the remaining weight of every Bambu RFID spool from the AMS's remaining
percentage, up to once a minute while the printer reports. The weight then drops
during the print, and after it the driver overwrites what this plugin booked with
its own estimate. Spools without a Bambu RFID tag are not touched by it.

## Building

```bash
python3 tools/build_zip.py            # -> dist/bambu_usage-<version>.zip
python3 tools/build_zip.py --check    # validate only
python3 tools/build_zip.py --selftest # prove the validation bites

python3 tools/check_architecture.py          # module boundaries hold
python3 -m unittest discover -s tests -t .   # unit tests, stdlib only
```

The build mirrors FilaMan's own checks: extension allow list, size limits, no
hidden files, required files, manifest schema. What passes here is accepted by FilaMan.
Building the same version twice is refused, because a version number has to
describe exactly one package.

## Languages

English and German, following whatever is selected in FilaMan: the page reads
the same `localStorage['lang']` the main application uses, so there is no
separate switch. Adding a language means adding one file under
`bambu_usage/locales/`, for example `fr.json`, using `en.json` as the template.
No HTML and no Python has to change, and missing keys fall back to English
rather than leaving a blank.

All three FilaMan themes are supported.

![The history in the light theme, with search, filters and the deviation from the estimate](docs/images/history-light.jpg)

## Why

FilaMan's Bambu Lab driver reads only `print.ams` and `print.vt_tray` out of the
MQTT payload, which is the AMS slot state and nothing else. It discards
`gcode_state`, `subtask` and `ams_mapping`, so it never learns about print jobs
and never deducts anything.

For Spoolman, [OpenSpoolMan](https://github.com/drndos/openspoolman) solves
exactly this. This plugin brings the idea to FilaMan, with three differences:

| | OpenSpoolMan | this plugin |
|---|---|---|
| Printers | exactly one, hard wired through environment variables | any number, taken from FilaMan's printer list |
| Configuration | eleven environment variables, no interface | a page in FilaMan, credentials reused from the existing printer |
| Runtime | its own container next to Spoolman | runs inside FilaMan |

## Documentation

| Document | Contents |
|---|---|
| [`docs/01_Design.md`](docs/01_Design.md) | design, sequence, failure cases, decisions |
| [`docs/02_FilaMan_Plugin_API.md`](docs/02_FilaMan_Plugin_API.md) | how FilaMan's plugin system works |
| [`docs/03_Bambu_Data_Sources.md`](docs/03_Bambu_Data_Sources.md) | MQTT fields and the structure of the 3MF |
| [`docs/04_Data_Model.md`](docs/04_Data_Model.md) | the plugin's tables and the FilaMan models it reads |
| [`docs/05_Research_Sources.md`](docs/05_Research_Sources.md) | evidence, by repository, file and location |

## Contributing

Pull requests are welcome. Please read [`CONTRIBUTING.md`](CONTRIBUTING.md)
first: it holds the conventions this repository is built on, including the
module boundaries that `tools/check_architecture.py` enforces.

## License

MIT, see [`LICENSE`](LICENSE). The consumption logic is ported from OpenSpoolMan
(MIT); ported parts and their origin are recorded in [`NOTICE`](NOTICE). No code
is taken from the FilaMan plugin repositories, which carry no license file.
