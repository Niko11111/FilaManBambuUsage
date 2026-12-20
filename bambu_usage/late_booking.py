"""Filling in a print that was recorded without its 3MF, purely functional.

A print started on the printer from its internal storage names a file the
printer does not share over FTPS, so the plugin records it as ``no_3mf``: in
the history, with its mapping, but without a single gram. The numbers can come
afterwards from one of two places:

- an earlier print of the same file, which is what reprinting from the
  printer's own history is, and
- the 3MF itself, exported from Bambu Studio and uploaded by hand.

This module decides, without a database, what such a source offers and whether
it fits the print. It never refuses: a source that does not fit comes back with
the reasons, and the person decides. Refusing would only push them towards
typing the grams in by hand, which fits even less.

The rows themselves are built by service.py through the same path as a print
that starts normally, so the slot resolution and the spool lookup are the ones
every other print gets. See docs/01_Design.md section 7.

May import: threemf, rules, report. Must not import anything that reaches a
database, a printer or a web framework. Enforced by tools/check_architecture.py.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import rules
from .report import mapping_targets
from .threemf import FilamentInfo, PrintMetadata

if TYPE_CHECKING:  # imported for annotations only
    from collections.abc import Iterable

# The printer names the plate it runs as the gcode inside the 3MF,
# "/data/Metadata/plate_2.gcode", also when it cannot hand the 3MF out.
PLATE_GCODE_PATTERN = re.compile(r"plate_(\d+)\.gcode$")

# The start report keeps the two mappings under the names the printer uses.
AMS_MAPPING_KEY = "ams_mapping"
AMS_MAPPING2_KEY = "ams_mapping2"
GCODE_FILE_KEY = "gcode_file"

# Why a source may not be the file the print ran. Codes, not sentences: the
# page translates them.
MISMATCH_PLATE = "plate"
MISMATCH_LAYERS = "layers"
MISMATCH_FILAMENTS = "filaments"


@dataclass(frozen=True)
class PrintShape:
    """What can be compared between a print and a file offered for it.

    Every field may be unknown, and an unknown field is never a mismatch: a
    print recorded before 1.2.0 does not know its layer count, and that must
    not make every file look wrong.
    """

    plate_id: int | None = None
    layer_count: int | None = None
    # The slicer filaments the printer mapped to a tray, 1-based.
    filament_ids: frozenset[int] = frozenset()


def shape_of_print(start_report: dict[str, Any] | None, total_layers: int | None) -> PrintShape:
    """What the printer itself said about a print, from what was kept of it.

    *total_layers* is what the printer reported at the end, which the 3MF of
    the same plate has to agree with.
    """
    report = start_report if isinstance(start_report, dict) else {}
    ams_mapping, ams_mapping2 = mappings_of(report)
    return PrintShape(
        plate_id=plate_of(report.get(GCODE_FILE_KEY)),
        layer_count=total_layers if total_layers and total_layers > 0 else None,
        filament_ids=mapped_filaments(ams_mapping, ams_mapping2),
    )


def shape_of_metadata(metadata: PrintMetadata) -> PrintShape:
    """What a 3MF, or an earlier print standing in for one, offers."""
    return PrintShape(
        plate_id=metadata.plate_id,
        layer_count=layer_count_of(metadata.layer_shares),
        filament_ids=frozenset(filament.filament_id for filament in metadata.filaments),
    )


def mismatches(expected: PrintShape, offered: PrintShape) -> list[str]:
    """Where *offered* contradicts *expected*. Empty when nothing does.

    Only a contradiction counts. A field one side does not know says nothing,
    and a file that carries more filaments than the printer mapped is normal:
    the printer maps what it draws from, the file lists what it may use.
    """
    found: list[str] = []
    if _both_known(expected.plate_id, offered.plate_id) and expected.plate_id != offered.plate_id:
        found.append(MISMATCH_PLATE)
    if (
        _both_known(expected.layer_count, offered.layer_count)
        and expected.layer_count != offered.layer_count
    ):
        found.append(MISMATCH_LAYERS)
    if not expected.filament_ids <= offered.filament_ids:
        found.append(MISMATCH_FILAMENTS)
    return found


def _both_known(first: int | None, second: int | None) -> bool:
    return first is not None and second is not None


def plate_of(gcode_file: Any) -> int | None:
    """The plate number out of the gcode path a printer reports, or None.

    >>> plate_of("/data/Metadata/plate_2.gcode")
    2
    >>> plate_of("Teabox.gcode.3mf") is None
    True
    """
    if not isinstance(gcode_file, str):
        return None
    match = PLATE_GCODE_PATTERN.search(gcode_file)
    return int(match.group(1)) if match else None


def mappings_of(start_report: dict[str, Any]) -> tuple[list[Any], list[tuple[int, int] | None]]:
    """The two mappings as the booking path takes them, from a stored report.

    The flat one is stored as the printer sent it. The second is stored as the
    printer's dicts and read here the way a live report is, by report.py.
    """
    flat = start_report.get(AMS_MAPPING_KEY)
    return (
        flat if isinstance(flat, list) else [],
        mapping_targets(start_report.get(AMS_MAPPING2_KEY)),
    )


def mapped_filaments(
    ams_mapping: list[Any], ams_mapping2: list[tuple[int, int] | None]
) -> frozenset[int]:
    """The slicer filaments the printer mapped to an AMS tray, 1-based.

    A flat -1 is both "unused" and "the external holder", and nothing in the
    mapping tells the two apart, so neither counts. A print from the external
    holder therefore expects no filament at all, which only makes the check
    weaker, never wrong.
    """
    count = max(len(ams_mapping), len(ams_mapping2))
    used = set()
    for index in range(count):
        target = ams_mapping2[index] if index < len(ams_mapping2) else None
        if rules.mapped_slot_index(target) is not None or _flat_tray(ams_mapping, index) is not None:
            used.add(index + 1)
    return frozenset(used)


def _flat_tray(ams_mapping: list[Any], index: int) -> int | None:
    """The tray the flat mapping names at *index*, None for -1 and garbage."""
    if index >= len(ams_mapping) or isinstance(ams_mapping[index], bool):
        return None
    try:
        tray = int(ams_mapping[index])
    except (TypeError, ValueError):
        return None
    return tray if tray >= 0 else None


def layer_count_of(layer_shares: dict[int, list[float]]) -> int | None:
    """How many layers a plate has, read off its curves: one entry per layer."""
    for curve in layer_shares.values():
        return len(curve)
    return None


def metadata_from_print(
    record: Any, rows: Iterable[Any], layer_shares: dict[int, list[float]]
) -> PrintMetadata:
    """An earlier print, read back as if it were the 3MF it was booked from.

    The slicer's estimate is taken, never what was booked: a correction or a
    cancel belongs to that print, the estimate belongs to the file. A row split
    by a spool change or a filament backup holds part of its filament's
    estimate, so the parts are added back together.
    """
    filaments: dict[int, FilamentInfo] = {}
    for row in rows:
        filament_id = int(row.filament_id)
        known = filaments.get(filament_id)
        if known is None:
            filaments[filament_id] = FilamentInfo(
                filament_id=filament_id,
                material=row.material,
                color_hex=row.color_hex,
                tray_info_idx=row.tray_info_idx,
                used_g=row.estimated_grams,
                used_m=row.estimated_length_m,
            )
            continue
        known.used_g = _added(known.used_g, row.estimated_grams)
        known.used_m = _added(known.used_m, row.estimated_length_m)

    return PrintMetadata(
        plate_id=record.plate_id,
        filaments=[filaments[key] for key in sorted(filaments)],
        estimated_seconds=record.estimated_seconds,
        object_count=record.object_count,
        nozzle_diameter=record.nozzle_diameter,
        thumbnail=record.thumbnail,
        thumbnail_mime=record.thumbnail_mime,
        layer_shares=layer_shares,
    )


def _added(first: float | None, second: float | None) -> float | None:
    """The sum of two estimates, where an unknown part leaves the other."""
    if first is None:
        return second
    if second is None:
        return first
    return first + second
