"""The arithmetic of consumption.

Every rule in this plugin that can be decided without a database, without
FilaMan and without a printer lives here: which tray a slicer filament came
from, what a spool is charged, how much of an estimate a stopped print costs,
and where a row is divided when the spool it draws from changed.

That is the point of the module. These are the parts that are worth testing, and
keeping them apart from everything that opens a session or a socket is what makes
them testable at all. Nothing here reads or writes anything.

May import: nothing, beyond the standard library. Enforced by
tools/check_architecture.py.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # imported for annotations only
    from collections.abc import Collection, Iterable, Sequence

    from .threemf import FilamentInfo

# Bambu reserves these for the external spool holder. FilaMan stores the same
# pair as the slot_index "255-254".
EXTERNAL_SPOOL_AMS_ID = 255
EXTERNAL_SPOOL_TRAY_ID = 254

# Trays are numbered globally across AMS units, four trays per unit.
TRAYS_PER_AMS = 4

# The AMS HT units are 128 to 135, one tray each. A flat tray number names them
# in two ways: as the unit id itself (an X1C, and an H2C on 2026-12-02, 128), or
# counted on after the four-tray units 0 to 3, so unit 128 is 16 (the same H2C
# on 2026-12-01). The second is also how FilaMan's Bambu Lab driver addresses
# them (slots.py, _ams_tray_bit_index, driver 2.14.2). Both are read as the unit.
AMS_HT_FIRST_ID = 128
AMS_HT_UNIT_COUNT = 8
AMS_HT_TRAY_ID = 0
FOUR_TRAY_UNIT_COUNT = 4
AMS_HT_FIRST_FLAT_TRAY = FOUR_TRAY_UNIT_COUNT * TRAYS_PER_AMS


def slot_index(ams_id: int, tray_id: int) -> str:
    """The way FilaMan names one tray of one AMS.

    The one place this format is written. Its callers build it from different
    inputs and must not drift apart: tray_to_slot_index counts globally across
    AMS units, while a report and mapped_slot_index name the unit and the tray
    separately.

    >>> slot_index(1, 1)
    '1-1'
    """
    return f"{ams_id}-{tray_id}"


EXTERNAL_SLOT_INDEX = slot_index(EXTERNAL_SPOOL_AMS_ID, EXTERNAL_SPOOL_TRAY_ID)


def tray_to_slot_index(tray: int) -> str:
    """Translate a global Bambu tray number into FilaMan's slot_index.

    A negative tray number means the print does not use an AMS slot for this
    filament, which is the external spool holder. An AMS HT has a single tray
    and is named by its unit, see AMS_HT_FIRST_ID.

    >>> tray_to_slot_index(5)
    '1-1'
    >>> tray_to_slot_index(0)
    '0-0'
    >>> tray_to_slot_index(-1)
    '255-254'
    >>> tray_to_slot_index(128)
    '128-0'
    >>> tray_to_slot_index(16)
    '128-0'
    """
    if tray < 0:
        return EXTERNAL_SLOT_INDEX
    ams_ht_unit = _ams_ht_unit(tray)
    if ams_ht_unit is not None:
        return slot_index(ams_ht_unit, AMS_HT_TRAY_ID)
    return slot_index(tray // TRAYS_PER_AMS, tray % TRAYS_PER_AMS)


def _ams_ht_unit(tray: int) -> int | None:
    """The AMS HT unit a flat tray number names, or None for a four-tray unit."""
    if AMS_HT_FIRST_ID <= tray < AMS_HT_FIRST_ID + AMS_HT_UNIT_COUNT:
        return tray
    if AMS_HT_FIRST_FLAT_TRAY <= tray < AMS_HT_FIRST_FLAT_TRAY + AMS_HT_UNIT_COUNT:
        return AMS_HT_FIRST_ID + tray - AMS_HT_FIRST_FLAT_TRAY
    return None


def mapped_slot_index(target: tuple[int, int] | None) -> str | None:
    """The slot one ams_mapping2 entry names, or None where it names no AMS slot.

    The entry carries the unit and the slot apart, so an AMS HT comes out as
    "128-0", the way FilaMan's driver names it. The flat ams_mapping spells the
    same slot 16 or 128 depending on the printer, and only tray_to_slot_index's
    reading of those two ranges keeps it from becoming a slot that does not exist.

    Unit 255 is not an AMS. An unused filament reports {255, 255}, and the
    external holder sits under 255 too. Which slot_id the printer gives the left
    and the right holder is not yet confirmed by a real report, so these are
    left to the flat mapping, which is no worse than before.

    >>> mapped_slot_index((128, 0))
    '128-0'
    >>> mapped_slot_index((255, 255)) is None
    True
    """
    if target is None:
        return None
    ams_id, tray_id = target
    if ams_id == EXTERNAL_SPOOL_AMS_ID:
        return None
    return slot_index(ams_id, tray_id)


def resolve_slot_indexes(
    filaments: list[FilamentInfo],
    ams_mapping: list[Any],
    ams_mapping2: Sequence[tuple[int, int] | None] = (),
) -> dict[int, str | None]:
    """Map every slicer filament to the slot it printed from.

    Both mappings are indexed from zero while the slicer numbers its filaments
    from one. Containing that off-by-one is the whole job of this function; get
    it wrong and every spool of a multi colour print is charged to its neighbour.

    ``ams_mapping2`` wins where it names an AMS slot, because it names unit and
    slot directly. Everything else falls back to the flat ``ams_mapping``, which
    is all an older printer or firmware reports.

    A filament neither mapping covers, or covers with something that is not a
    tray number, resolves to None. The print then lands with an open
    assignment instead of a guessed one.
    """
    resolved: dict[int, str | None] = {}

    for filament in filaments:
        index = filament.filament_id - 1
        if index < 0:
            resolved[filament.filament_id] = None
            continue

        target = ams_mapping2[index] if index < len(ams_mapping2) else None
        resolved[filament.filament_id] = (
            mapped_slot_index(target) or _flat_slot_index(ams_mapping, index)
        )

    return resolved


def _flat_slot_index(ams_mapping: list[Any], index: int) -> str | None:
    """The slot the flat ams_mapping gives at *index*, or None if it gives none."""
    if index >= len(ams_mapping):
        return None
    try:
        tray = int(ams_mapping[index])
    except (TypeError, ValueError):
        return None
    return tray_to_slot_index(tray)


def sum_grams_per_spool(rows: Iterable[tuple[int | None, float | None]]) -> dict[int, float]:
    """Total the grams per spool, so one spool produces one booking.

    A print can address the same tray several times, for instance a multi colour
    model reusing one colour. Booking each row on its own would hang several
    events off the same spool and blur which print cost what, so the amounts are
    summed first. See docs/04_Data_Model.md section 6.

    Rows without a spool or without a usable amount are dropped: there is
    nothing to book, and a zero gram event is noise in the spool log.
    """
    totals: dict[int, float] = {}

    for spool_id, grams in rows:
        if spool_id is None or grams is None or grams <= 0:
            continue
        totals[spool_id] = totals.get(spool_id, 0.0) + float(grams)

    return totals


def should_spend(*, finished_normally: bool, auto_spend: bool, spend_on_cancel: bool) -> bool:
    """Whether a print that just ended is booked automatically.

    Booking happens at the end and not at the start, so an aborted print does not
    cost the full estimate. See docs/01_Design.md section 6.4.
    """
    if not auto_spend:
        return False
    if finished_normally:
        return True
    return spend_on_cancel


def split_share(
    from_fraction: float | None,
    to_fraction: float | None,
    at: float,
) -> float | None:
    """What share of a filament row belongs to the part before *at*.

    A row covers a span of the print, by default the whole of it, and both ends
    being None means exactly that. Splitting a span (a, b) at *at* leaves the
    first part with ``(at - a) / (b - a)``.

    Returns None when *at* does not fall strictly inside the span. Splitting at
    an edge would produce an empty row, and a span that does not contain the
    moment belongs to a part of the print that is already over.
    """
    start = 0.0 if from_fraction is None else float(from_fraction)
    end = 1.0 if to_fraction is None else float(to_fraction)

    if not start < at < end:
        return None

    return (at - start) / (end - start)


def is_ams_slot(slot: str) -> bool:
    """Whether *slot* names a tray of an AMS or an AMS HT.

    The printer's tray number is translated without judgement elsewhere, so a
    value that is no tray at all comes out as a slot nobody has ("63-2" for
    254). Only a real tray can be a filament backup.

    >>> is_ams_slot("0-2"), is_ams_slot("128-0"), is_ams_slot("63-2")
    (True, True, False)
    """
    unit, _, tray = slot.partition("-")
    if not (unit.isdigit() and tray.isdigit()):
        return False
    unit_id, tray_id = int(unit), int(tray)
    if AMS_HT_FIRST_ID <= unit_id < AMS_HT_FIRST_ID + AMS_HT_UNIT_COUNT:
        return tray_id == AMS_HT_TRAY_ID
    return unit_id < FOUR_TRAY_UNIT_COUNT and tray_id < TRAYS_PER_AMS


def refilled_row(
    open_rows: Sequence[tuple[int, str | None, bool]],
    active_slot: str | None,
    empty_slots: Collection[str],
) -> int | None:
    """Which filament row the printer's filament backup carried on elsewhere.

    Bambu's AMS backup (auto refill) continues a print from another tray holding
    the same filament once the mapped tray runs empty. The row keeps the slot
    that ran out, while the printer draws from a slot the print never named.

    *open_rows* are (row id, slot_index, had a spool) of every row still
    drawing, meaning neither booked nor closed off by a split. The answer is
    that row's id when exactly one row with a spool sits in an empty slot and
    the printer draws from an AMS tray none of the rows names; None otherwise.

    Each condition keeps a case out that would otherwise be split wrongly:

    * A multicolour print changes trays all the time, but among its own slots.
    * The external holder and anything that is no tray (tray_now 254, 255) are
      never a backup.
    * A row that never had a spool cannot have run out; its slot is empty
      because nobody assigned one.
    * A row without a slot may be the one being drawn from, so no slot can be
      called foreign while one exists.
    * Two rows run empty at once cannot be told apart.
    """
    if active_slot is None or not is_ams_slot(active_slot):
        return None
    if any(slot is None or slot == active_slot for _, slot, _ in open_rows):
        return None

    ran_out = [
        row_id for row_id, slot, had_spool in open_rows if had_spool and slot in empty_slots
    ]
    return ran_out[0] if len(ran_out) == 1 else None


def share_within(
    from_fraction: float | None,
    to_fraction: float | None,
    share: float,
) -> float:
    """What part of a row's own span the print had covered at *share*.

    *share* is how far the print got with this filament, over the whole print.
    A row split by a swap or a filament backup covers only (from, to) of it, and
    its amount was narrowed to that span, so the whole-print share applied to
    it directly would charge the first part too little and the second part too
    much. A row covering the whole print, both ends None, gets *share* back.

    >>> share_within(None, None, 0.6)
    0.6
    >>> share_within(None, 0.4, 0.6), share_within(0.5, None, 0.75)
    (1.0, 0.5)
    """
    start = 0.0 if from_fraction is None else float(from_fraction)
    end = 1.0 if to_fraction is None else float(to_fraction)
    if end <= start:
        return 0.0
    return _clamp_share((share - start) / (end - start))


def _clamp_share(share: float) -> float:
    """*share* pulled into 0 to 1, so no row is charged more than it holds."""
    return min(max(share, 0.0), 1.0)


def share_at_layer(curve: list[float] | None, layer: int | None) -> float | None:
    """How much of a filament had been used once *layer* was done.

    The curve comes out of the plate gcode and says what the print really laid
    down, which is not the same as how far through the layers it got: a
    filament used only in the last third sits at zero for two thirds of them.
    That difference is the whole reason the gcode is read at all.

    None where there is no curve or no layer, and the caller then falls back
    to the linear share.
    """
    if not curve or layer is None or layer < 1:
        return None

    return curve[min(layer, len(curve)) - 1]


def booking_factor(*, was_stopped: bool, completed_fraction: float | None) -> float:
    """What share of the estimate a print costs.

    A print that ran to the end costs all of it. One that was stopped costs the
    share it got through, and **nothing at all** when that share is unknown: an
    invented number on a spool is worse than an open row somebody can correct,
    and it is exactly the mistake of booking the full estimate for an abort.

    A print this plugin only saw part of is not "stopped" in this sense. It is
    never booked automatically, and when a human books it anyway that is a
    decision, so it costs the full estimate.
    """
    if not was_stopped:
        return 1.0
    if completed_fraction is None:
        return 0.0

    return _clamp_share(float(completed_fraction))


def print_cost(rows: Iterable[Any], prices: dict[int, float]) -> float | None:
    """What a print cost, or None when nothing behind it carries a price.

    Costed on what was actually booked where there is a booking, on the estimate
    otherwise, which is the same rule the booking itself follows. A row whose
    spool has no price is skipped rather than counted as free: a total that
    silently leaves parts out would look like a bargain.
    """
    total = None

    for row in rows:
        price = prices.get(row.spool_id)
        amount = amount_of(row)
        if price is None or amount is None:
            continue
        total = (total or 0.0) + price * amount

    return total


def share_of(row: Any, factor: float) -> float | None:
    """What a row costs once the share of the print is taken into account."""
    amount = amount_of(row)
    return None if amount is None else amount * factor


def amount_of(row: Any) -> float | None:
    """What a filament row costs: the corrected amount if there is one.

    The slicer estimate is the fallback, never the other way round, so a value
    somebody entered by hand is not overruled by the machine.
    """
    if row.spent_grams is not None:
        return float(row.spent_grams)
    return None if row.estimated_grams is None else float(row.estimated_grams)


def split_amounts(total: float | None, share: float) -> tuple[float | None, float | None]:
    """Divide an estimate into the part before a split and the part after.

    An unknown estimate stays unknown on both sides rather than becoming a
    number nobody measured.
    """
    if total is None:
        return None, None

    kept = total * share
    return kept, total - kept
