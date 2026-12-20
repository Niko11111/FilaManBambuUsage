"""Turning stored rows into what the page shows.

The read side, kept apart from service.py so the booking path is not read
through a layer of presentation. Nothing here decides or writes anything: it
loads rows, adds what FilaMan knows about the spools behind them, and builds the
models in schemas.py.

``printer_name`` and ``spool_label`` stay empty on purpose. The page already
holds FilaMan's printer and spool lists for its dropdowns, so resolving the names
there costs nothing, while doing it here would add two more couplings into
FilaMan for display text alone.

The diagnostics text is read side as well: it gathers the rows here and leaves
the wording to diagnostics.py.

May import: store, schemas, filaman, rules, diagnostics, late_booking. Must not import tracker, supervisor,
router, app, bambulabs_api or fastapi. Enforced by tools/check_architecture.py.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from . import rules

if TYPE_CHECKING:  # imported for annotations only
    from sqlalchemy.ext.asyncio import AsyncSession

    from .diagnostics import PrintFacts, Versions
    from .schemas import FillCandidate, PrinterStatus, PrintRecord

logger = logging.getLogger(__name__)

# How many of the latest prints the help card's text describes. Three cover a
# question about "the last print" and the one before it, and stay short enough
# for one Discord message.
OVERVIEW_PRINT_COUNT = 3

# How many earlier prints of the same file are offered to fill one in from. A
# file printed more often than this is printed the same way each time.
FILL_CANDIDATE_COUNT = 5


async def get_history(
    db: AsyncSession,
    limit: int = 50,
    offset: int = 0,
    *,
    search: str | None = None,
    printer_id: int | None = None,
    hide_failed: bool = False,
    order: str = "newest",
) -> list[PrintRecord]:
    """Return prints, newest first, with their filament breakdown.

    ``printer_name`` and ``spool_label`` are left empty on purpose. The page
    already holds FilaMan's printer and spool lists for its dropdowns, so
    resolving the names there costs nothing, while doing it here would add two
    more couplings into FilaMan for display text alone.
    """
    from . import filaman, store
    from .schemas import FilamentUsage, PrintRecord

    prints = await store.list_prints(
        db,
        limit=limit,
        offset=offset,
        search=search,
        printer_id=printer_id,
        hide_failed=hide_failed,
        order=order,
    )
    rows = await store.list_filaments_for(db, [int(entry.id) for entry in prints])

    by_print: dict[int, list[Any]] = {}
    for row in rows:
        by_print.setdefault(int(row.print_id), []).append(row)

    prices = await filaman.load_spool_prices(
        db, sorted({int(row.spool_id) for row in rows if row.spool_id is not None})
    )
    live_layers = await _live_layers(db)

    records = []
    for entry in prints:
        layer = live_layers.get(int(entry.id))
        curves = store.decode_layer_shares(entry.layer_shares) if layer else {}

        filaments = [
            FilamentUsage(
                id=int(row.id),
                filament_id=int(row.filament_id),
                slot_index=row.slot_index,
                spool_id=row.spool_id,
                material=row.material,
                color_hex=row.color_hex,
                estimated_grams=row.estimated_grams,
                estimated_length_m=row.estimated_length_m,
                spent_grams=row.spent_grams,
                spent_at=row.spent_at,
                manual_override=bool(row.manual_override),
                spool_source=row.spool_source,
                used_so_far=_used_so_far(row, curves, layer),
                from_fraction=row.from_fraction,
                to_fraction=row.to_fraction,
            )
            for row in by_print.get(int(entry.id), [])
        ]
        records.append(
            PrintRecord(
                id=int(entry.id),
                printer_id=int(entry.printer_id),
                file_name=entry.file_name,
                print_type=entry.print_type,
                started_at=entry.started_at,
                finished_at=entry.finished_at,
                status=entry.status,
                spent=bool(entry.spent),
                completed_fraction=entry.completed_fraction,
                printer_error_code=entry.printer_error_code,
                layer_count=_layer_count(entry.layer_shares),
                estimated_seconds=entry.estimated_seconds,
                object_count=entry.object_count,
                nozzle_diameter=entry.nozzle_diameter,
                cost=rules.print_cost(by_print.get(int(entry.id), []), prices),
                has_thumbnail=entry.thumbnail_mime is not None,
                error=entry.error,
                filaments=filaments,
            )
        )

    return records


async def _live_layers(db: AsyncSession) -> dict[int, int]:
    """Which print each printer is on right now, and which layer it reached.

    Read from the status rows because they are what the listeners keep current;
    the print row itself only learns the layer when the print stops.
    """
    from . import store

    return {
        int(row.current_print_id): int(row.layer_num)
        for row in await store.list_printer_status(db)
        if row.current_print_id is not None and row.layer_num
    }


async def _slot_facts(db: AsyncSession, row: Any) -> tuple[dict[str, int], dict[str, str]]:
    """What FilaMan knows about a printer's slots, for the page.

    The name of every slot, and, only while a print runs, the one time the page
    looks for a backup spool, the spool in each. Both are a courtesy, so where
    FilaMan cannot say (a model or column moved, a query failed) the page shows
    slot indexes and names no backup, and the status of every printer still
    arrives. The rows it was built from are plain result rows, which a rollback
    leaves readable.
    """
    from sqlalchemy.exc import SQLAlchemyError

    from . import filaman

    printer_id = int(row.printer_id)
    try:
        names = await filaman.slot_names(db, printer_id)
        if row.current_print_id is None:
            return {}, names
        return await filaman.loaded_spools(db, printer_id), names
    except (filaman.FilaManUnavailableError, AttributeError):
        logger.warning("printer %s: FilaMan's slots are not readable", printer_id)
    except SQLAlchemyError:
        await db.rollback()
        logger.exception("printer %s: reading FilaMan's slots failed", printer_id)
    return {}, {}


def _used_so_far(row: Any, curves: dict[int, list[float]], layer: int | None) -> float | None:
    """What a running print has laid down of one filament by now.

    Deliberately the same arithmetic the booking uses for a print that stopped,
    so the figure somebody watches grows towards exactly what will be booked
    rather than towards a second opinion. Without a curve there is no answer:
    the share of the layers says nothing about a filament used only at the end,
    and a wrong number here would be read as fact.
    """
    share = rules.share_at_layer(curves.get(int(row.filament_id)), layer)
    if share is None:
        return None
    return rules.share_of(row, rules.share_within(row.from_fraction, row.to_fraction, share))


def _layer_count(stored: str | None) -> int | None:
    """How many layers a print has, read off the curves it stored.

    Every curve has one entry per layer, so any of them answers it and no
    column of its own is needed.
    """
    from . import store

    for curve in store.decode_layer_shares(stored).values():
        return len(curve)
    return None


async def get_printer_status(db: AsyncSession) -> list[PrinterStatus]:
    """Return what the listeners last wrote about themselves.

    Read from the database rather than from the listeners, because they live in
    one worker process while this is answered by any of the four. The database
    is the only place all of them can see.
    """
    from . import store
    from .schemas import PrinterStatus

    statuses = []
    for row in await store.list_printer_status(db):
        loaded, names = await _slot_facts(db, row)
        statuses.append(PrinterStatus(
            loaded_spools=loaded,
            slot_names=names,
            printer_id=int(row.printer_id),
            printer_name=row.printer_name or "",
            connected=bool(row.connected),
            tracking_enabled=bool(row.tracking_enabled),
            current_print_id=row.current_print_id,
            current_file_name=row.current_file_name,
            progress_percent=row.progress_percent,
            layer_num=row.layer_num,
            total_layer_num=row.total_layer_num,
            remaining_minutes=row.remaining_minutes,
            active_slot_index=row.active_slot_index,
            last_error=row.last_error,
            last_error_code=row.last_error_code,
            last_error_subject=row.last_error_subject,
            updated_at=row.updated_at,
        ))
    return statuses


async def fill_candidates(db: AsyncSession, print_id: int) -> list[FillCandidate] | None:
    """Earlier prints of the same file, to fill a print without its 3MF in from.

    Each comes with the reasons it may not be the file this print ran, worked
    out the same way as for an uploaded file, see late_booking.mismatches.
    None when there is no such print.
    """
    from . import late_booking, store
    from .schemas import FillCandidate

    record = await store.get_print(db, print_id)
    if record is None:
        return None

    expected = late_booking.shape_of_print(
        await store.read_start_report(db, print_id), record.total_layers
    )
    earlier = await store.list_earlier_prints(db, record, FILL_CANDIDATE_COUNT)
    rows = await store.list_filaments_for(db, [int(entry.id) for entry in earlier])

    candidates = []
    for entry in earlier:
        own = [row for row in rows if row.print_id == entry.id]
        layers = late_booking.layer_count_of(store.decode_layer_shares(entry.layer_shares))
        offered = late_booking.PrintShape(
            plate_id=entry.plate_id,
            layer_count=layers,
            filament_ids=frozenset(int(row.filament_id) for row in own),
        )
        candidates.append(
            FillCandidate(
                print_id=int(entry.id),
                started_at=entry.started_at,
                status=entry.status,
                layer_count=layers,
                grams=sum(row.estimated_grams or 0.0 for row in own),
                warnings=late_booking.mismatches(expected, offered),
                has_thumbnail=entry.thumbnail_mime is not None,
            )
        )
    return candidates


async def get_thumbnail(db: AsyncSession, print_id: int) -> tuple[bytes, str] | None:
    """Return the stored plate preview and its mime type.

    Previews cannot ship inside the plugin ZIP, which rejects image files, so
    they are served from the database instead. See docs/01_Design.md 8.1.
    """
    from . import store

    return await store.read_thumbnail(db, print_id)


async def print_diagnostics(db: AsyncSession, print_id: int) -> str | None:
    """The diagnostics text about one print. None when there is no such print."""
    from . import diagnostics, store

    row = await store.get_print(db, print_id)
    if row is None:
        return None
    facts = await _print_facts(db, [row])
    versions = await _versions(db)
    return diagnostics.format_print(versions, facts[0], datetime.now(timezone.utc))


async def overview_diagnostics(db: AsyncSession) -> str:
    """The diagnostics text about every printer and the latest prints."""
    from . import diagnostics, store

    printers = [
        diagnostics.PrinterFacts(
            printer_id=int(row.printer_id),
            name=row.printer_name,
            connected=bool(row.connected),
            tracking_enabled=bool(row.tracking_enabled),
            last_error=row.last_error,
            last_error_code=row.last_error_code,
        )
        for row in await store.list_printer_status(db)
    ]
    rows = await store.list_prints(db, limit=OVERVIEW_PRINT_COUNT)
    recent = await _print_facts(db, rows)
    versions = await _versions(db)
    return diagnostics.format_overview(versions, printers, recent, datetime.now(timezone.utc))


async def _print_facts(db: AsyncSession, rows: list[Any]) -> list[PrintFacts]:
    """The prints in *rows* with their filaments, ready for the text."""
    from . import diagnostics, store

    names = {
        int(status.printer_id): status.printer_name
        for status in await store.list_printer_status(db)
    }
    filaments: dict[int, list[diagnostics.FilamentFacts]] = {}
    for usage in await store.list_filaments_for(db, [int(row.id) for row in rows]):
        filaments.setdefault(int(usage.print_id), []).append(
            diagnostics.FilamentFacts(
                filament_id=int(usage.filament_id),
                material=usage.material,
                color_hex=usage.color_hex,
                estimated_grams=usage.estimated_grams,
                slot_index=usage.slot_index,
                spool_id=usage.spool_id,
                spool_source=usage.spool_source,
            )
        )
    return [
        diagnostics.PrintFacts(
            print_id=int(row.id),
            file_name=row.file_name,
            printer_id=int(row.printer_id),
            printer_name=names.get(int(row.printer_id)),
            status=row.status,
            spent=bool(row.spent),
            started_at=row.started_at,
            print_type=row.print_type,
            error=row.error,
            snapshot=store.decode_start_report(row.start_report),
            filaments=filaments.get(int(row.id), []),
        )
        for row in rows
    ]


async def _versions(db: AsyncSession) -> Versions:
    from . import __version__, diagnostics, filaman

    filaman_version, driver_version = await filaman.installed_versions(db)
    return diagnostics.Versions(plugin=__version__, filaman=filaman_version, driver=driver_version)
