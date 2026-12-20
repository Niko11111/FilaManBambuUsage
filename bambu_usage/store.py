"""Reading and writing the plugin's own three tables.

models.py declares them, this module is the only place that queries them. The
split exists so service.py can be read as business logic without SQL in the way,
and so the same logic can be exercised against fakes.

Every function takes the session as its first argument and none of them commits.
Where a commit has to happen is decided in service.py, because FilaMan's
SpoolService commits the session itself, see docs/04_Data_Model.md section 3.

Rows come back as SQLAlchemy Row objects, which are read only and carry the
column names. They never travel further than service.py, which turns them into
the models in schemas.py.

May import: models. Must not import tracker, router, service, filaman,
bambulabs_api or fastapi. Enforced by tools/check_architecture.py.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import case, delete, insert, or_, select, update

from .models import (
    OPEN_STATUSES,
    SPOOL_FROM_HAND,
    STATUS_END_UNSEEN,
    STATUS_NO_3MF,
    STATUS_RUNNING,
    STOPPED_STATUSES,
    filament_table,
    printer_status_table,
    prints_table,
)

if TYPE_CHECKING:  # imported for annotations only
    from datetime import datetime
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FilamentRow:
    """One slicer filament of one print, on its way into the table.

    Built in service.py out of the 3MF and the resolved slot, so no raw dict
    reaches the insert.
    """

    filament_id: int
    slot_index: str | None = None
    spool_id: int | None = None
    material: str | None = None
    color_hex: str | None = None
    tray_info_idx: str | None = None
    estimated_grams: float | None = None
    estimated_length_m: float | None = None
    spool_source: str | None = None
    from_fraction: float | None = None
    to_fraction: float | None = None


async def create_print(
    db: AsyncSession,
    *,
    printer_id: int,
    file_name: str,
    print_type: str,
    status: str,
    started_at: datetime,
    subtask_id: str | None = None,
    plate_id: int | None = None,
    thumbnail: bytes | None = None,
    thumbnail_mime: str | None = None,
    error: str | None = None,
    layer_shares: dict[int, list[float]] | None = None,
    estimated_seconds: int | None = None,
    object_count: int | None = None,
    nozzle_diameter: float | None = None,
    start_report: dict[str, Any] | None = None,
) -> int:
    """Insert one print and return its id.

    Keyword only, because eleven positional arguments in a row is how a printer
    id ends up in the plate column.
    """
    result = await db.execute(
        insert(prints_table).values(
            printer_id=printer_id,
            subtask_id=subtask_id,
            file_name=file_name,
            print_type=print_type,
            plate_id=plate_id,
            started_at=started_at,
            status=status,
            spent=False,
            thumbnail=thumbnail,
            thumbnail_mime=thumbnail_mime,
            error=error,
            layer_shares=json.dumps(layer_shares) if layer_shares else None,
            estimated_seconds=estimated_seconds,
            object_count=object_count,
            nozzle_diameter=nozzle_diameter,
            start_report=json.dumps(start_report) if start_report else None,
        )
    )
    return int(result.inserted_primary_key[0])


def decode_start_report(value: str | None) -> dict[str, Any] | None:
    """Read the stored start report back. None where there is none or it is broken.

    Only the diagnostics text reads it, so a broken one costs a line in that
    text and nothing else.
    """
    if not value:
        return None
    try:
        report = json.loads(value)
    except ValueError as exc:
        logger.warning("stored start report is not readable: %s", exc)
        return None
    return report if isinstance(report, dict) else None


async def read_start_report(db: AsyncSession, print_id: int) -> dict[str, Any] | None:
    """The start report of one print, without loading the rest of its row."""
    stored = await db.scalar(
        select(prints_table.c.start_report).where(prints_table.c.id == print_id)
    )
    return decode_start_report(stored)


async def add_to_start_report(db: AsyncSession, print_id: int, fields: dict[str, Any]) -> None:
    """Add *fields* to the start report of a print, what a running print adds to it.

    Into the same JSON rather than a column of its own: only the diagnostics text
    reads it, and that is no reason for a schema change. A field already there
    is replaced, so the caller merges a list with what read_start_report gave.
    """
    report = await read_start_report(db, print_id) or {}
    report.update(fields)
    await db.execute(
        update(prints_table)
        .where(prints_table.c.id == print_id)
        .values(start_report=json.dumps(report))
    )


def decode_layer_shares(value: str | None) -> dict[int, list[float]]:
    """Read the stored curves back, keyed by filament id again.

    JSON has no integer keys, so they come back as text and are turned back.
    Anything unreadable is nothing rather than half a table: the booking then
    falls back to the linear share, which is what happened before there were
    curves at all.
    """
    if not value:
        return {}

    try:
        raw = json.loads(value)
        return {int(key): [float(share) for share in curve] for key, curve in raw.items()}
    except (TypeError, ValueError, AttributeError) as exc:
        logger.warning("stored layer shares are not readable: %s", exc)
        return {}


async def add_filament_rows(db: AsyncSession, print_id: int, rows: list[FilamentRow]) -> None:
    """Insert the filament breakdown of one print."""
    if not rows:
        return

    await db.execute(
        insert(filament_table),
        [{"print_id": print_id, **asdict(row)} for row in rows],
    )


async def get_print(db: AsyncSession, print_id: int) -> Any | None:
    """One print by id."""
    result = await db.execute(select(prints_table).where(prints_table.c.id == print_id))
    return result.first()


async def find_print_by_subtask(
    db: AsyncSession,
    printer_id: int,
    subtask_id: str,
) -> Any | None:
    """The print a printer identifies by *subtask_id*, if it is already known."""
    result = await db.execute(
        select(prints_table).where(
            prints_table.c.printer_id == printer_id,
            prints_table.c.subtask_id == subtask_id,
        )
    )
    return result.first()


async def find_print_by_start(
    db: AsyncSession,
    printer_id: int,
    file_name: str,
    started_at: datetime,
) -> Any | None:
    """The fallback identity for a printer that reports no subtask id."""
    result = await db.execute(
        select(prints_table).where(
            prints_table.c.printer_id == printer_id,
            prints_table.c.file_name == file_name,
            prints_table.c.started_at == started_at,
        )
    )
    return result.first()


async def find_open_print(db: AsyncSession, printer_id: int) -> Any | None:
    """The newest print of one printer that has not ended yet.

    This is how a listener picks a print back up after FilaMan restarted in the
    middle of it. "Open" covers more than running: a print recorded without its
    3MF, or one the plugin joined in the middle, is just as unfinished and would
    otherwise stay open for good.

    Those two keep their status when they end, so the status alone cannot say
    whether they are over. ``finished_at`` can.
    """
    result = await db.execute(
        select(prints_table)
        .where(
            prints_table.c.printer_id == printer_id,
            prints_table.c.status.in_(OPEN_STATUSES),
            prints_table.c.finished_at.is_(None),
        )
        .order_by(prints_table.c.started_at.desc())
        .limit(1)
    )
    return result.first()


async def close_superseded_prints(
    db: AsyncSession,
    printer_id: int,
    newer_print_id: int,
    at: datetime,
) -> int:
    """Close every other open print of a printer that has started a new one.

    A printer runs one job at a time, so whatever is still open beside the new
    print has ended without this plugin seeing it: switched off or restarting
    at the time, or the end overtaken by a job change. Left open, such a print
    would stay "running" for good and could not even be booked by hand.

    A running one becomes ``end_unseen``; one that was never bookable keeps
    its status and just gets its end. Returns how many were closed.
    """
    status = prints_table.c.status
    result = await db.execute(
        update(prints_table)
        .where(
            prints_table.c.printer_id == printer_id,
            prints_table.c.id != newer_print_id,
            status.in_(OPEN_STATUSES),
            prints_table.c.finished_at.is_(None),
        )
        .values(
            status=case((status == STATUS_RUNNING, STATUS_END_UNSEEN), else_=status),
            finished_at=at,
        )
    )
    return result.rowcount or 0


# How the history can be sorted. An allow list rather than a column name off
# the query string, which is how a filter turns into a way to read other tables.
PRINT_ORDERS = ("newest", "oldest", "largest")

# Longer than any file name a printer reports, and short enough that the LIKE
# stays cheap.
MAX_SEARCH_LENGTH = 200


async def list_prints(
    db: AsyncSession,
    limit: int = 50,
    offset: int = 0,
    *,
    search: str | None = None,
    printer_id: int | None = None,
    hide_failed: bool = False,
    order: str = "newest",
) -> list[Any]:
    """Prints, newest first. The thumbnail is left out, it is served separately.

    Filtering happens here rather than in the page. A filter that only searches
    the handful of records already loaded is not a filter, it is a coincidence.
    """
    columns = [column for column in prints_table.c if column.name != "thumbnail"]
    statement = select(*columns)

    if search:
        statement = statement.where(_matching(search))

    if printer_id is not None:
        statement = statement.where(prints_table.c.printer_id == printer_id)

    if hide_failed:
        statement = statement.where(prints_table.c.status.notin_(sorted(STOPPED_STATUSES)))

    return list((await db.execute(_ordered(statement, order).limit(limit).offset(offset))).all())


def _matching(search: str) -> Any:
    """What one search term may match: the file name, a material, a spool.

    Three questions somebody types into one field. "cube" is a file, "petg" is
    a material, "25" is the spool it was booked against, and none of them needs
    a syntax to tell them apart.

    The spool half only applies to a term that is a number, because otherwise
    every file name holding a digit would drag in a spool as well.
    """
    needle = search.strip()[:MAX_SEARCH_LENGTH]
    # Escaped, because a file name may legitimately hold a percent sign, and an
    # underscore means "any character" to LIKE. Both are common in file names.
    escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"

    matches = [
        prints_table.c.file_name.ilike(pattern, escape="\\"),
        prints_table.c.id.in_(
            select(filament_table.c.print_id).where(
                filament_table.c.material.ilike(pattern, escape="\\")
            )
        ),
    ]

    number = needle.lstrip("#").strip()
    if number.isdigit():
        matches.append(
            prints_table.c.id.in_(
                select(filament_table.c.print_id).where(
                    filament_table.c.spool_id == int(number)
                )
            )
        )

    return or_(*matches)


def _ordered(statement: Any, order: str) -> Any:
    """Apply one of PRINT_ORDERS, falling back to newest for anything else.

    The id decides between two prints that started in the same second, so paging
    can never show one twice and skip another.
    """
    if order == "oldest":
        return statement.order_by(prints_table.c.started_at.asc(), prints_table.c.id.asc())
    if order == "largest":
        return statement.order_by(
            prints_table.c.estimated_seconds.desc().nullslast(), prints_table.c.id.desc()
        )
    return statement.order_by(prints_table.c.started_at.desc(), prints_table.c.id.desc())


async def list_filaments(db: AsyncSession, print_id: int) -> list[Any]:
    """The filament rows of one print, in slicer order."""
    result = await db.execute(
        select(filament_table)
        .where(filament_table.c.print_id == print_id)
        .order_by(filament_table.c.filament_id)
    )
    return list(result.all())


async def list_filaments_for(db: AsyncSession, print_ids: list[int]) -> list[Any]:
    """The filament rows of several prints at once, so a history is two queries."""
    if not print_ids:
        return []

    result = await db.execute(
        select(filament_table)
        .where(filament_table.c.print_id.in_(print_ids))
        .order_by(filament_table.c.print_id, filament_table.c.filament_id)
    )
    return list(result.all())


async def list_earlier_prints(
    db: AsyncSession, record: Any, limit: int
) -> list[Any]:
    """Earlier prints of the same file on the same printer, newest first.

    What a print recorded without its 3MF can be filled in from: printing the
    same file again from the printer's own history is exactly how such a print
    comes about. Only prints with an estimate qualify, so another print without
    its 3MF is never offered. The thumbnail is left out, as in list_prints.
    """
    columns = [column for column in prints_table.c if column.name != "thumbnail"]
    has_estimate = (
        select(filament_table.c.id)
        .where(
            filament_table.c.print_id == prints_table.c.id,
            filament_table.c.estimated_grams.is_not(None),
        )
        .exists()
    )
    statement = (
        select(*columns)
        .where(
            prints_table.c.printer_id == record.printer_id,
            prints_table.c.file_name == record.file_name,
            prints_table.c.id != record.id,
            prints_table.c.started_at < record.started_at,
            has_estimate,
        )
        .order_by(prints_table.c.started_at.desc())
        .limit(limit)
    )
    return list((await db.execute(statement)).all())


async def fill_print(
    db: AsyncSession,
    print_id: int,
    status: str,
    metadata: Any,
) -> bool:
    """Give a print recorded without its 3MF the numbers of one, and its end.

    Conditional on the print still being without them, so that two tabs filling
    the same print cannot both add rows: the database lets one through, and
    this returns whether it was this one. *metadata* is a threemf.PrintMetadata.
    """
    result = await db.execute(
        update(prints_table)
        .where(prints_table.c.id == print_id, prints_table.c.status == STATUS_NO_3MF)
        .values(
            status=status,
            plate_id=metadata.plate_id,
            thumbnail=metadata.thumbnail,
            thumbnail_mime=metadata.thumbnail_mime,
            layer_shares=json.dumps(metadata.layer_shares) if metadata.layer_shares else None,
            estimated_seconds=metadata.estimated_seconds,
            object_count=metadata.object_count,
            nozzle_diameter=metadata.nozzle_diameter,
            error=None,
        )
    )
    return result.rowcount == 1


async def get_filament(db: AsyncSession, filament_row_id: int) -> Any | None:
    """One filament row by id."""
    result = await db.execute(
        select(filament_table).where(filament_table.c.id == filament_row_id)
    )
    return result.first()


async def booking_state(db: AsyncSession, print_id: int) -> tuple[int, int]:
    """How far the booking of one print has come: (still open, already settled).

    Open means a row that has a spool but no ``spent_at``. Settled means a row
    that has been booked. Both are derived rather than remembered in a flag,
    which is what lets a row assigned by hand afterwards reopen a print by
    itself.
    """
    result = await db.execute(
        select(filament_table.c.spool_id, filament_table.c.spent_at).where(
            filament_table.c.print_id == print_id
        )
    )
    rows = result.all()

    open_bookings = sum(1 for row in rows if row.spool_id is not None and row.spent_at is None)
    settled = sum(1 for row in rows if row.spent_at is not None)

    return open_bookings, settled


async def set_print_status(
    db: AsyncSession,
    print_id: int,
    status: str,
    finished_at: datetime | None = None,
    error: str | None = None,
    completed_fraction: float | None = None,
    stopped_at_layer: int | None = None,
    printer_error_code: int | None = None,
) -> None:
    """Move a print to *status*, optionally recording when and why it ended.

    *completed_fraction* is what makes a booking possible for a print that was
    stopped: it is stored rather than used on the spot, so that booking it later
    by hand uses the same number.
    """
    values: dict[str, Any] = {"status": status}
    if finished_at is not None:
        values["finished_at"] = finished_at
    if error is not None:
        values["error"] = error
    if completed_fraction is not None:
        values["completed_fraction"] = completed_fraction
    if stopped_at_layer is not None:
        values["stopped_at_layer"] = stopped_at_layer
    if printer_error_code is not None:
        values["printer_error_code"] = printer_error_code

    await db.execute(update(prints_table).where(prints_table.c.id == print_id).values(**values))


async def record_end(
    db: AsyncSession, print_id: int, ended_as: str, total_layers: int | None
) -> None:
    """Keep how a print ended and how many layers it had, whatever its status.

    Apart from set_print_status on purpose: a print recorded without its 3MF
    keeps that status when it ends, and only this says how it ended.
    """
    values: dict[str, Any] = {"ended_as": ended_as}
    if total_layers is not None:
        values["total_layers"] = total_layers
    await db.execute(update(prints_table).where(prints_table.c.id == print_id).values(**values))


async def set_print_error(db: AsyncSession, print_id: int, message: str | None) -> None:
    """Record why a booking did not happen, or clear it when one succeeded.

    A booking that fails is skipped so the other spools still go through, and
    without this the reason would live in the container log and nowhere a user
    can see it.
    """
    await db.execute(
        update(prints_table).where(prints_table.c.id == print_id).values(error=message)
    )


async def set_print_spent(db: AsyncSession, print_id: int, spent: bool) -> None:
    """Record whether everything bookable on this print has been booked."""
    await db.execute(
        update(prints_table).where(prints_table.c.id == print_id).values(spent=spent)
    )


async def set_filament_spool(
    db: AsyncSession,
    filament_row_id: int,
    spool_id: int | None,
    manual: bool = True,
) -> None:
    """Attach a spool to one row after the fact.

    *manual* records that a person chose it, which is what the interface does.
    The listener passes False when it merely picks up an assignment that reached
    FilaMan a moment after the print had already started.

    This used to set ``manual_override``, which meant the card said "corrected by
    hand" about a row where only the spool had been picked and the amount was
    whatever the booking worked out. Two different facts under one flag: one is
    where the spool came from, the other is whether somebody overruled the grams.
    """
    values: dict[str, Any] = {"spool_id": spool_id}
    if manual:
        values["spool_source"] = SPOOL_FROM_HAND

    await db.execute(
        update(filament_table).where(filament_table.c.id == filament_row_id).values(**values)
    )


async def narrow_filament_row(
    db: AsyncSession,
    filament_row_id: int,
    estimated_grams: float | None,
    estimated_length_m: float | None,
    to_fraction: float,
) -> None:
    """Close a filament row off at *to_fraction* and shrink its estimate to match.

    The other half of a split; the remainder is inserted as a row of its own.
    See service.split_filament_row.
    """
    await db.execute(
        update(filament_table)
        .where(filament_table.c.id == filament_row_id)
        .values(
            estimated_grams=estimated_grams,
            estimated_length_m=estimated_length_m,
            to_fraction=to_fraction,
        )
    )


def _row_unchanged(filament_row_id: int, booked_grams: float | None) -> Any:
    """The row as the caller read it: unbooked, or booked at exactly that amount.

    Every write that moves grams on a spool is conditional on this. Two callers
    that read the same row, two browser tabs or the tracker and a person, would
    otherwise both book it. With the condition the database lets exactly one of
    them through, on SQLite as on PostgreSQL, and the other sees no row changed.
    """
    column = filament_table.c
    if booked_grams is None:
        state = column.spent_at.is_(None)
    else:
        state = column.spent_grams == booked_grams
    return (column.id == filament_row_id) & state


async def mark_filament_spent(
    db: AsyncSession,
    filament_row_id: int,
    grams: float,
    spent_at: datetime,
    *,
    booked_grams: float | None,
) -> bool:
    """Record what was actually booked for one row, if nobody else did first.

    *booked_grams* is what the caller read: None for a row not booked yet,
    otherwise the amount it is booked at. Returns whether the row was still in
    that state; only then may the caller move grams on the spool.

    ``estimated_grams`` is never touched, so the slicer's number stays
    comparable against the scale. See docs/04_Data_Model.md section 4.
    """
    result = await db.execute(
        update(filament_table)
        .where(_row_unchanged(filament_row_id, booked_grams))
        .values(spent_grams=grams, spent_at=spent_at)
    )
    return result.rowcount == 1


async def override_filament_amount(
    db: AsyncSession,
    filament_row_id: int,
    grams: float,
    spent_at: datetime,
    *,
    booked_grams: float | None,
) -> bool:
    """Set the booked amount of one row by hand, and settle it.

    A corrected row counts as booked from then on, whether or not it ever was,
    so the same correction cannot be applied twice. Conditional in the same way
    as mark_filament_spent, and returns whether it applied.
    """
    result = await db.execute(
        update(filament_table)
        .where(_row_unchanged(filament_row_id, booked_grams))
        .values(spent_grams=grams, spent_at=spent_at, manual_override=True)
    )
    return result.rowcount == 1


async def delete_print(db: AsyncSession, print_id: int) -> bool:
    """Remove one print and its filament rows, returning whether it existed.

    The rows go first and explicitly, the same way purge_expired_history does
    it: the declared cascade only fires where the database enforces foreign
    keys, and an orphaned filament row is invisible in the interface, which is
    the worst kind of leak.

    What was booked in FilaMan stays booked. The filament was really used, and
    no spool may refill itself because somebody tidied up a list.
    """
    await db.execute(delete(filament_table).where(filament_table.c.print_id == print_id))
    result = await db.execute(delete(prints_table).where(prints_table.c.id == print_id))
    await db.commit()

    return bool(result.rowcount)


async def read_thumbnail(db: AsyncSession, print_id: int) -> tuple[bytes, str] | None:
    """The stored plate preview of one print, with its mime type."""
    result = await db.execute(
        select(prints_table.c.thumbnail, prints_table.c.thumbnail_mime).where(
            prints_table.c.id == print_id
        )
    )
    row = result.first()
    if row is None or row.thumbnail is None:
        return None

    return bytes(row.thumbnail), row.thumbnail_mime or ""


async def upsert_printer_status(
    db: AsyncSession,
    *,
    printer_id: int,
    printer_name: str | None,
    connected: bool,
    tracking_enabled: bool,
    updated_at: datetime,
    current_print_id: int | None = None,
    current_file_name: str | None = None,
    progress_percent: int | None = None,
    layer_num: int | None = None,
    total_layer_num: int | None = None,
    remaining_minutes: int | None = None,
    active_slot_index: str | None = None,
    last_error: str | None = None,
    last_error_code: str | None = None,
    last_error_subject: str | None = None,
) -> None:
    """Write the live state of one listener.

    An update that hits no row becomes an insert, the same portable pattern the
    settings use. This row is the only place the other worker processes can see
    what the listeners are doing.
    """
    values = {
        "printer_name": printer_name,
        "connected": connected,
        "tracking_enabled": tracking_enabled,
        "current_print_id": current_print_id,
        "current_file_name": current_file_name,
        "progress_percent": progress_percent,
        "layer_num": layer_num,
        "total_layer_num": total_layer_num,
        "remaining_minutes": remaining_minutes,
        "active_slot_index": active_slot_index,
        "last_error": last_error,
        "last_error_code": last_error_code,
        "last_error_subject": last_error_subject,
        "updated_at": updated_at,
    }

    result = await db.execute(
        update(printer_status_table)
        .where(printer_status_table.c.printer_id == printer_id)
        .values(**values)
    )
    if result.rowcount == 0:
        await db.execute(insert(printer_status_table).values(printer_id=printer_id, **values))


async def list_printer_status(db: AsyncSession) -> list[Any]:
    """The live state of every watched printer."""
    result = await db.execute(
        select(printer_status_table).order_by(printer_status_table.c.printer_id)
    )
    return list(result.all())


async def forget_printers(db: AsyncSession, keep: list[int]) -> None:
    """Drop the status rows of printers that are no longer watched.

    A printer removed or deactivated in FilaMan would otherwise keep a stale row
    on the page for good.
    """
    statement = delete(printer_status_table)
    if keep:
        statement = statement.where(printer_status_table.c.printer_id.not_in(keep))

    await db.execute(statement)
