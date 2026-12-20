"""Reading a Bambu 3MF archive.

A 3MF is a ZIP. Three entries matter:

  Metadata/slice_info.config   XML, per filament the estimated used_g / used_m,
                               the material and the tray_info_idx
  Metadata/plate_<N>.png       the plate preview shown in the history
  Metadata/plate_<N>.gcode     only needed to recover the filament order for
                               local prints, which is stage 3

This module is deliberately free of MQTT and HTTP frameworks so it can be tested
against a 3MF on disk. See docs/03_Bambu_Data_Sources.md.

``parse`` is forgiving on purpose. A 3MF comes off a printer and a firmware
update may add or drop an entry, so a missing or unreadable part becomes an
empty field rather than an exception. Only an archive that cannot be opened at
all raises, because then there is nothing to record. The caller decides what a
print without filaments means, see docs/01_Design.md section 7.

``bambulabs_api`` is imported inside the function that needs it. It is a runtime
dependency declared in plugin.json, present wherever FilaMan's Bambu Lab driver
is installed, but absent from the test environment, and this module has to stay
importable there.

May import: nothing from this plugin. Must not import fastapi or sqlalchemy
either, so it stays callable against a file on disk. Enforced by
tools/check_architecture.py.

On the size of this file, past the 400 lines CONTRIBUTING.md asks a reason for:
everything about a 3MF is here, getting one and reading one, and the reading is
what grew. Splitting the two apart is the obvious next move if the filament
order for local prints lands here as well.
"""

from __future__ import annotations

import asyncio
import ftplib
import http.client
import io
import logging
import re
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# Only the file name of a remote path is ever used. Bambu's FTP happily accepts
# a traversal, so path components are dropped before the fetch.
FTP_USER = "bblp"
FTP_PORT = 990

# Where a printer's FTPS server has been seen to keep the 3MF of a print, best
# first. The report already names the file, only its directory is in question:
# the root holds what was sent to external storage, /cache/ the copy an H2
# series printer keeps of a job sent to its internal storage.
FTPS_SEARCH_DIRECTORIES = ("/", "/cache/")

# A print started again from the printer's own history reports
# file:///userdata/model/history/<name>, and that storage has not been seen
# served over FTPS. It is searched all the same; this only decides the message
# a miss carries, because such a miss is not a network fault to chase.
INTERNAL_STORAGE_ROOT = "/userdata/"

# Only these are fetched over HTTP. print.url arrives in an MQTT message and
# names files on the printer itself as well, as file://, ftp:// or brtc://.
HTTP_URL_PREFIXES = ("http://", "https://")

SLICE_INFO_PATH = "Metadata/slice_info.config"
PLATE_IMAGE_TEMPLATE = "Metadata/plate_{plate_id}.png"
PLATE_GCODE_TEMPLATE = "Metadata/plate_{plate_id}.gcode"

# A 3MF also carries plate_1_small.png, plate_no_light_1.png and similar. Only
# the exact plate image is the preview, hence the anchored pattern.
PLATE_IMAGE_PATTERN = re.compile(r"^Metadata/plate_(\d+)\.png$")

THUMBNAIL_MIME = "image/png"

DEFAULT_TIMEOUT_SECONDS = 30
TRANSFER_BLOCK_BYTES = 512 * 1024

# The preview ends up as a BLOB in the database, so it needs an upper bound. A
# real plate preview is a few hundred kilobytes; anything past this is not a
# preview any more and is dropped rather than stored.
MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024

# slice_info.config is a few kilobytes of XML. The bound only exists so a
# malformed archive cannot be expanded into memory.
MAX_SLICE_INFO_BYTES = 4 * 1024 * 1024

# A 3MF with its plate gcode runs to tens of megabytes. This is a guard against
# a runaway download, not a tuning knob.
MAX_ARCHIVE_BYTES = 256 * 1024 * 1024

# The metadata key under <plate> that carries the plate number.
PLATE_INDEX_KEY = "index"

# What the slicer predicts for the plate, in seconds, and the nozzle it sliced
# for. A dual nozzle machine reports two, separated by a comma.
PREDICTION_KEY = "prediction"
NOZZLE_DIAMETERS_KEY = "nozzle_diameters"

# How a Bambu plate gcode marks the start of a layer. Read out of three real
# files, see docs/03_Bambu_Data_Sources.md.
LAYER_MARKER = "; CHANGE_LAYER"

# Tool numbers up to this are filaments. T255, T1000 and T1100 also appear and
# are markers, not slots; charging material to filament 1001 is the mistake this
# bound exists to prevent.
MAX_TOOL_NUMBER = 16

# Every one of these can carry an E value, and G2 and G3 are not optional: arcs
# hold 23 per cent of the material in a real print, and a parser that only sums
# G1 quietly loses a quarter.
EXTRUDING_MOVES = frozenset({"G0", "G1", "G2", "G3"})

# A plate with more layers than this is not something to keep a table for.
MAX_LAYERS = 20000

E_VALUE = re.compile(r"\bE(-?\d*\.?\d+)")
TOOL_LINE = re.compile(r"^T(\d+)\b")

# Shares are stored, and four decimals is finer than any printer can stop.
SHARE_DECIMALS = 4


# The codes a failure is reported under, so the page can say it in the reader's
# language. The message itself stays English, for the log and the diagnostics.
ERROR_INTERNAL_STORAGE = "internalStorage"
ERROR_NOT_FOUND = "notFound"
ERROR_PRINTER_FETCH_FAILED = "printerFetchFailed"
ERROR_DOWNLOAD_FAILED = "downloadFailed"
ERROR_NOT_HTTP = "notHttp"
ERROR_TOO_LARGE = "tooLarge"
ERROR_UNREADABLE = "unreadable"
ERROR_BAD_NAME = "badName"


class ThreeMFError(RuntimeError):
    """A 3MF could not be fetched or opened at all.

    *code* is one of the ERROR_ constants above, *subject* the file the failure
    is about, where the page names one.
    """

    def __init__(self, message: str, code: str = ERROR_UNREADABLE, subject: str | None = None):
        super().__init__(message)
        self.code = code
        self.subject = subject


class ThreeMFNotFoundError(ThreeMFError):
    """The printer answered, and the file is in none of the places looked at.

    Apart from the other failures because it is the one a wait can mend: a
    printer writes the file of a job a moment after it reports the job.
    """


@dataclass
class FilamentInfo:
    """One filament entry out of slice_info.config.

    ``filament_id`` is 1-based, as the slicer writes it, while ams_mapping is
    0-based. The conversion lives in service.py and is a classic off-by-one.
    """

    filament_id: int
    material: str | None = None
    color_hex: str | None = None
    tray_info_idx: str | None = None
    used_g: float | None = None
    used_m: float | None = None


@dataclass
class SliceInfo:
    """What slice_info.config says about one plate.

    A dataclass rather than a tuple: five values in a row is where a caller
    starts unpacking them in the wrong order.
    """

    plate_id: int | None = None
    filaments: list[FilamentInfo] = field(default_factory=list)
    # What the slicer predicts the plate takes, in seconds.
    estimated_seconds: int | None = None
    # How many objects sit on it. None where the file does not say.
    object_count: int | None = None
    nozzle_diameter: float | None = None


@dataclass
class PrintMetadata:
    """Everything this plugin needs out of one 3MF."""

    plate_id: int | None = None
    filaments: list[FilamentInfo] = field(default_factory=list)
    estimated_seconds: int | None = None
    object_count: int | None = None
    nozzle_diameter: float | None = None
    thumbnail: bytes | None = None
    thumbnail_mime: str | None = None
    # Per filament, the share of its material each layer has used. Empty when
    # the plate gcode is missing or unreadable, and every caller copes with that.
    layer_shares: dict[int, list[float]] = field(default_factory=dict)
    # Filament order parsed from the plate gcode. Stage 3 only, empty until then.
    filament_order: dict[int, int] = field(default_factory=dict)


async def download(host: str, access_code: str, location: str, dest: Path) -> None:
    """Fetch the 3MF *location* names into *dest*, from the cloud or the printer.

    *location* is ``print.url``, or ``print.gcode_file`` where a report has no
    URL. Only an http or https URL is a download from the cloud. Everything
    else, ``file://``, ``ftp://``, ``brtc://`` or a bare path, names a file on
    the printer itself, see docs/03_Bambu_Data_Sources.md.
    """
    if is_http_url(location):
        await download_from_url(location, dest)
    else:
        await download_from_printer(host, access_code, location, dest)


def is_http_url(location: str) -> bool:
    """True when *location* is a URL to download over HTTP."""
    return location.lower().startswith(HTTP_URL_PREFIXES)


def is_internal_storage(location: str) -> bool:
    """True when *location* points into the printer's internal storage."""
    return urlparse(location).path.startswith(INTERNAL_STORAGE_ROOT)


def printer_file_name(location: str) -> str:
    """The name of the file *location* points at on the printer.

    Scheme and directory are dropped, see FTP_USER. A name carrying a control
    character is refused rather than cleaned: it ends up in an FTP command, and
    a line break there would start a second one.
    """
    name = location.rpartition("/")[2].strip()
    if name in ("", ".", ".."):
        raise ThreeMFError(f"'{location[:60]}' names no file", ERROR_BAD_NAME)
    if any(character < " " or character == "\x7f" for character in name):
        raise ThreeMFError(
            f"'{location[:60]}' names a file with a control character", ERROR_BAD_NAME
        )
    return name


def ftps_search_paths(file_name: str) -> list[str]:
    """The remote paths to try for *file_name*, best first."""
    return [f"{directory}{file_name}" for directory in FTPS_SEARCH_DIRECTORIES]


async def download_from_printer(
    host: str,
    access_code: str,
    location: str,
    dest: Path,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> None:
    """Fetch a 3MF off the printer over FTPS into *dest*.

    Only the file name of *location* is used, looked for in each of
    FTPS_SEARCH_DIRECTORIES. Raises ThreeMFError on failure, and the caller
    records the print as no_3mf rather than dropping it.
    """
    file_name = printer_file_name(location)
    found = await asyncio.to_thread(
        _fetch_over_ftps, host, access_code, file_name, dest, timeout
    )
    if found:
        return
    if is_internal_storage(location):
        raise ThreeMFError(
            f"'{file_name}' was started from the printer's internal storage, "
            "which the printer does not share over FTPS",
            ERROR_INTERNAL_STORAGE,
            file_name,
        )
    raise ThreeMFNotFoundError(
        f"'{file_name}' is in none of {', '.join(FTPS_SEARCH_DIRECTORIES)} on {host}",
        ERROR_NOT_FOUND,
        file_name,
    )


def _fetch_over_ftps(
    host: str,
    access_code: str,
    file_name: str,
    dest: Path,
    timeout: float,
) -> bool:
    """Blocking FTPS transfer, meant to be run in a worker thread.

    Returns False when the printer answered but has the file in none of the
    search directories, and raises ThreeMFError when the connection failed.

    This drives the connection of bambulabs_api's PrinterFTPClient instead of
    calling its ``download_file()``, for two reasons that both matter here: that
    method collects the whole archive in a BytesIO, and its ``connect_and_run``
    decorator catches every exception, logs it and returns None, which would
    turn a refused connection into an empty file and a print booked at zero.
    Streaming to disk with our own error handling costs a handful of lines and
    keeps both the memory and the failure visible.

    The library also leaves the socket timeout unset, which means "block
    forever". Setting it is the one thing that keeps a silent printer from
    parking a thread for good.
    """
    from bambulabs_api import PrinterFTPClient

    client = PrinterFTPClient(host, access_code)
    connection = client.ftps
    connection.timeout = timeout

    try:
        connection.connect(host=host, port=FTP_PORT)
        connection.login(FTP_USER, access_code)
        connection.prot_p()
        return _retrieve_first_found(connection, file_name, dest)
    except (OSError, EOFError, ftplib.Error) as exc:
        raise ThreeMFError(
            f"could not fetch '{file_name}' from {host}: {exc}",
            ERROR_PRINTER_FETCH_FAILED,
            file_name,
        ) from exc
    finally:
        with suppress(OSError, EOFError, ftplib.Error):
            connection.close()


def _retrieve_first_found(connection: ftplib.FTP, file_name: str, dest: Path) -> bool:
    """Retrieve *file_name* into *dest* from the first directory that has it.

    A permanent error (5xx, in practice 550) means "not here" and moves on to
    the next directory. Anything else is a failing connection and goes up to the
    caller. Each attempt opens *dest* afresh, so a partial file never stays.
    """
    for remote_path in ftps_search_paths(file_name):
        try:
            with dest.open("wb") as handle:
                connection.retrbinary(
                    f"RETR {remote_path}", handle.write, blocksize=TRANSFER_BLOCK_BYTES
                )
            return True
        except ftplib.error_perm as exc:
            logger.debug("'%s' is not at %s: %s", file_name, remote_path, exc)
    return False


async def download_from_url(
    url: str,
    dest: Path,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> None:
    """Fetch a 3MF from the URL a cloud print reports in print.url."""
    await asyncio.to_thread(_fetch_over_http, url, dest, timeout)


def _fetch_over_http(url: str, dest: Path, timeout: float) -> None:
    """Blocking HTTP transfer, meant to be run in a worker thread.

    The URL arrives in an MQTT message, so the scheme is checked before it is
    opened: urllib would happily read a local file through file:// otherwise.
    """
    if not url.lower().startswith(("http://", "https://")):
        raise ThreeMFError(
            f"refusing to fetch a 3MF from '{url[:40]}', not an HTTP URL", ERROR_NOT_HTTP
        )

    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            written = 0
            with dest.open("wb") as handle:
                while True:
                    chunk = response.read(TRANSFER_BLOCK_BYTES)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > MAX_ARCHIVE_BYTES:
                        raise ThreeMFError(
                            f"3MF at '{url[:40]}' is larger than {MAX_ARCHIVE_BYTES} bytes",
                            ERROR_TOO_LARGE,
                        )
                    handle.write(chunk)
    except (OSError, http.client.HTTPException) as exc:
        raise ThreeMFError(
            f"could not fetch a 3MF from '{url[:40]}': {exc}", ERROR_DOWNLOAD_FAILED
        ) from exc


def parse(archive: Path) -> PrintMetadata:
    """Read *archive* and return what the tracker needs.

    Raises ThreeMFError only when the file is not a readable ZIP. Everything
    inside it is optional: a missing entry becomes an empty field, so a print
    still reaches the history even when its estimate does not.
    """
    try:
        with zipfile.ZipFile(archive) as bundle:
            return _read_metadata(bundle)
    except (OSError, zipfile.BadZipFile) as exc:
        raise ThreeMFError(
            f"'{archive.name}' is not a readable 3MF: {exc}", ERROR_UNREADABLE
        ) from exc


def _read_metadata(bundle: zipfile.ZipFile) -> PrintMetadata:
    """Pull plate, filaments, preview and layer curves out of an open archive."""
    slice_info = _read_slice_info(bundle)
    plate_id = slice_info.plate_id
    thumbnail = _read_thumbnail(bundle, plate_id)

    return PrintMetadata(
        plate_id=plate_id,
        filaments=slice_info.filaments,
        estimated_seconds=slice_info.estimated_seconds,
        object_count=slice_info.object_count,
        nozzle_diameter=slice_info.nozzle_diameter,
        thumbnail=thumbnail,
        thumbnail_mime=THUMBNAIL_MIME if thumbnail else None,
        layer_shares={} if plate_id is None else _read_layer_shares(bundle, plate_id),
    )


def _read_slice_info(bundle: zipfile.ZipFile) -> SliceInfo:
    """Read slice_info.config, tolerating its absence and malformed XML."""
    raw = _read_entry(bundle, SLICE_INFO_PATH, MAX_SLICE_INFO_BYTES)
    if raw is None:
        logger.warning("3MF carries no %s, no consumption can be derived", SLICE_INFO_PATH)
        return SliceInfo()

    try:
        return parse_slice_info(raw)
    except ET.ParseError as exc:
        logger.warning("%s is not valid XML: %s", SLICE_INFO_PATH, exc)
        return SliceInfo()


def _read_thumbnail(bundle: zipfile.ZipFile, plate_id: int | None) -> bytes | None:
    """Return the plate preview, or None when there is none worth storing.

    The plate named in slice_info.config wins. Only if that is missing does the
    first plate image in the archive stand in, which is what keeps a print
    without a readable slice_info from losing its picture as well.
    """
    candidates = []
    if plate_id is not None:
        candidates.append(PLATE_IMAGE_TEMPLATE.format(plate_id=plate_id))
    candidates.extend(_plate_image_names(bundle))

    for name in candidates:
        data = _read_entry(bundle, name, MAX_THUMBNAIL_BYTES)
        if data:
            return data

    return None


def _plate_image_names(bundle: zipfile.ZipFile) -> list[str]:
    """Every Metadata/plate_<N>.png in the archive, in plate order."""
    matches = []
    for name in bundle.namelist():
        found = PLATE_IMAGE_PATTERN.match(name)
        if found:
            matches.append((int(found.group(1)), name))

    return [name for _, name in sorted(matches)]


def _read_entry(bundle: zipfile.ZipFile, name: str, limit: int) -> bytes | None:
    """Read one archive entry, or None when it is absent or implausibly large.

    The size is taken from the archive index before anything is read, so a
    declared gigabyte never becomes an allocated one.
    """
    try:
        info = bundle.getinfo(name)
    except KeyError:
        return None

    if info.file_size > limit:
        logger.warning("skipping %s, %d bytes exceeds the limit of %d", name, info.file_size, limit)
        return None

    try:
        return bundle.read(name)
    except (OSError, zipfile.BadZipFile) as exc:
        logger.warning("could not read %s out of the 3MF: %s", name, exc)
        return None


def parse_slice_info(xml_bytes: bytes) -> SliceInfo:
    """Parse slice_info.config into everything one plate says about itself.

    Only the first plate is read. A Bambu print job covers exactly one plate,
    and the plate id is what names the preview image and the gcode entry.

    Attributes are tolerated as missing rather than assumed: the file comes off
    a printer, and a firmware update may add or drop one. A filament without a
    usable id is skipped, because it cannot be mapped to a tray anyway.
    """
    root = ET.fromstring(xml_bytes)

    plate = root.find(".//plate")
    if plate is None:
        return SliceInfo()

    values = {
        element.get("key"): element.get("value")
        for element in plate.findall("metadata")
    }

    filaments = []
    for element in plate.findall("filament"):
        filament_id = _to_int(element.get("id"))
        if filament_id is None:
            continue
        filaments.append(
            FilamentInfo(
                filament_id=filament_id,
                material=element.get("type"),
                color_hex=element.get("color"),
                tray_info_idx=element.get("tray_info_idx"),
                used_g=_to_float(element.get("used_g")),
                used_m=_to_float(element.get("used_m")),
            )
        )

    # An object element per model on the plate. None rather than zero where the
    # file names none, because "no objects" is not something a plate can be.
    objects = len(plate.findall("object")) or None

    return SliceInfo(
        plate_id=_to_int(values.get(PLATE_INDEX_KEY)),
        filaments=filaments,
        estimated_seconds=_to_int(values.get(PREDICTION_KEY)),
        object_count=objects,
        nozzle_diameter=_first_number(values.get(NOZZLE_DIAMETERS_KEY)),
    )


def _first_number(value: str | None) -> float | None:
    """The first of a comma separated list of numbers.

    A dual nozzle machine reports both diameters here, and the plugin has one
    field for it. The first is the one that printed the first filament.
    """
    if not value:
        return None
    return _to_float(value.split(",")[0].strip())


def _to_int(value: str | None) -> int | None:
    """Parse an attribute as an int, returning None instead of raising."""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _to_float(value: str | None) -> float | None:
    """Parse an attribute as a float, returning None instead of raising."""
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def parse_layer_shares(archive: Path, plate_id: int) -> dict[int, list[float]]:
    """Per filament, how much of its material each layer of *plate_id* has used.

    Returns shares between 0 and 1, one entry per layer, keyed by the 1-based
    filament id the slicer uses. An empty result means the question could not be
    answered, and every caller has to cope with that.

    ``parse`` reads the same thing out of an archive it already has open. This
    is the way in for a file on disk, which is what tools/check_gcode.py uses.
    """
    try:
        with zipfile.ZipFile(archive) as bundle:
            return _read_layer_shares(bundle, plate_id)
    except (OSError, zipfile.BadZipFile) as exc:
        raise ThreeMFError(
            f"'{archive.name}' could not be read for layer shares: {exc}", ERROR_UNREADABLE
        ) from exc


def _read_layer_shares(bundle: zipfile.ZipFile, plate_id: int) -> dict[int, list[float]]:
    """Read the layer curves out of an archive that is already open."""
    name = PLATE_GCODE_TEMPLATE.format(plate_id=plate_id)

    if name not in bundle.namelist():
        logger.warning("3MF carries no %s, no layer shares available", name)
        return {}

    try:
        with bundle.open(name) as entry:
            # Line by line out of the open entry. A plate gcode runs to tens of
            # megabytes and must never be read into memory as a whole.
            return layer_shares(io.TextIOWrapper(entry, encoding="utf-8", errors="replace"))
    except (OSError, zipfile.BadZipFile) as exc:
        logger.warning("could not read %s out of the 3MF: %s", name, exc)
        return {}


def layer_shares(lines: Iterable[str]) -> dict[int, list[float]]:
    """Turn the lines of a plate gcode into a share per filament per layer.

    **Shares, not millimetres, and that is the whole design.** Reproducing the
    slicer's own accounting from the gcode does not work: BambuStudio counts only
    extrusion it can attribute to a role, so the prime line in the start gcode and
    what the AMS pushes out on loading are in the file but not in its totals.
    Measured against three real prints, summing every E overshoots by 5 to 20 per
    cent, and the classifier that would explain the difference is undocumented
    and free to change with the next release.

    The slicer already publishes the amount, ``used_g`` per filament. What it
    does not publish is the shape of the curve, and that is what this reads. Any
    systematic overshoot then cancels, because it sits in the numerator and the
    denominator alike.

    What the shares are good for: the share a print had reached when it stopped,
    the share at which a spool was swapped, and what a running print has used so
    far. All three want a share and none of them wants a millimetre.
    """
    per_filament: dict[int, float] = {}
    layers: list[dict[int, float]] = []
    tool: int | None = None
    counting = False

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue

        if stripped.startswith(";"):
            if not stripped.startswith(LAYER_MARKER):
                continue
            if counting:
                layers.append(dict(per_filament))
                if len(layers) > MAX_LAYERS:
                    logger.warning("plate gcode has more than %d layers, giving up", MAX_LAYERS)
                    return {}
            else:
                # Everything before the first layer is the prime line and the
                # loading, which belongs to no layer and which the slicer does
                # not count either.
                per_filament.clear()
                counting = True
            continue

        found = TOOL_LINE.match(stripped)
        if found:
            number = int(found.group(1))
            if number < MAX_TOOL_NUMBER:
                tool = number
            continue

        if tool is None or not counting:
            continue

        command = stripped.split(" ", 1)[0].upper()
        if command not in EXTRUDING_MOVES:
            continue

        amount = E_VALUE.search(stripped)
        if amount:
            per_filament[tool] = per_filament.get(tool, 0.0) + float(amount.group(1))

    if not counting:
        return {}

    layers.append(dict(per_filament))
    return _to_shares(layers, per_filament)


def _to_shares(
    layers: list[dict[int, float]],
    totals: dict[int, float],
) -> dict[int, list[float]]:
    """Normalise the cumulative amounts into shares, one list per filament.

    Every list is as long as there are layers, filled from the front with zeros
    for a filament that had not been used yet, so a layer number is an index in
    every one of them.
    """
    shares: dict[int, list[float]] = {}

    for tool, total in totals.items():
        if total <= 0:
            continue
        shares[tool + 1] = [
            round(min(max(layer.get(tool, 0.0) / total, 0.0), 1.0), SHARE_DECIMALS)
            for layer in layers
        ]

    return shares


def parse_filament_order(gcode_lines) -> dict[int, int]:
    """Count how often each filament is selected, in order of appearance.

    Stage 3 only. Feeds the reconstruction of ams_mapping for local prints.
    """
    raise NotImplementedError
