"""Filling in a print that was recorded without its 3MF.

A print the printer would not hand the file of is recorded with status
no_3mf and no consumption (docs/01_Design.md section 7). Once it has ended,
the numbers can come from an earlier print of the same file or from the 3MF
uploaded by hand. This module turns such a source into rows through the same
path a fetched 3MF takes, shows them before anything is written, and writes
and books them once confirmed.

Kept apart from service.py, which is the booking path the listeners drive:
this is a path a person drives, with its own refusals worded for that person.
The transaction rules of service.py hold here too, and for the same reason:
FilaMan's SpoolService commits by itself, so the commits are placed here.

May import: service, models, store, schemas, threemf, late_booking. Must not
import tracker, router, app, bambulabs_api or fastapi. Enforced by
tools/check_architecture.py.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import service

if TYPE_CHECKING:  # imported for annotations only, keeps the module import-light
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession

    from .schemas import FillAnswer
    from .threemf import PrintMetadata

logger = logging.getLogger(__name__)


class FillError(service.UsageError):
    """Filling a print in was refused, with a code the page translates.

    Its own class because these refusals are meant to be read by a person who
    can do something about them: export the plate again, say whether the print
    finished, reload. A generic "booking failed" would hide exactly that.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# The codes a FillError carries, as the page's dictionary names them under
# errors.fill.
FILL_NOT_A_SOURCE = "notASource"
FILL_NO_ESTIMATE = "noEstimate"
FILL_UNREADABLE = "unreadable"
FILL_NOT_FILLABLE = "notFillable"
FILL_STILL_RUNNING = "stillRunning"
FILL_END_UNKNOWN = "endUnknown"
FILL_FILLED_MEANWHILE = "filledMeanwhile"

# Why a print filled in with booking asked for was not booked, see _why_not_booked.
NOT_BOOKED_NO_SPOOL = "noSpool"
NOT_BOOKED_SHARE_UNKNOWN = "shareUnknown"
NOT_BOOKED_FAILED = "bookingFailed"


@dataclass(frozen=True)
class FillChoice:
    """What the person decided about filling a print in.

    Without *confirm* nothing is written. *finished* is asked only where the
    end of the print was not recorded, *book* is the box on the page.
    """

    confirm: bool = False
    finished: bool | None = None
    book: bool = True


async def earlier_print_as_source(
    db: AsyncSession, print_id: int, from_print_id: int
) -> PrintMetadata:
    """The numbers of an earlier print, offered for one recorded without its 3MF.

    Any earlier print of the same printer is accepted, not only one of the same
    file: the page offers those, and whether another one fits is what
    preview_fill tells the person before anything is written.
    """
    from . import late_booking, store

    record = await _fillable_print(db, print_id)
    earlier = await store.get_print(db, from_print_id)
    if earlier is None or earlier.id == record.id or earlier.printer_id != record.printer_id:
        raise FillError(
            FILL_NOT_A_SOURCE, f"print {from_print_id} is no other print of the same printer"
        )

    rows = await store.list_filaments(db, from_print_id)
    curves = store.decode_layer_shares(earlier.layer_shares)
    metadata = late_booking.metadata_from_print(earlier, rows, curves)
    if not _has_estimate(metadata):
        raise FillError(FILL_NO_ESTIMATE, f"print {from_print_id} has no estimate to take over")
    return metadata


def upload_as_source(archive: Path) -> PrintMetadata:
    """The numbers of a 3MF somebody uploaded for a print that had none.

    Read with the same parser as a 3MF fetched off the printer. A file without
    a single estimate is refused here: it is a project that was never sliced,
    and filling a print in with it would add rows of nothing.
    """
    from . import threemf

    try:
        metadata = threemf.parse(archive)
    except threemf.ThreeMFError as exc:
        raise FillError(FILL_UNREADABLE, str(exc)) from exc
    if not _has_estimate(metadata):
        raise FillError(
            FILL_NO_ESTIMATE, "the file holds no filament estimate, export the plate after slicing it"
        )
    return metadata


def _has_estimate(metadata: PrintMetadata) -> bool:
    return any(filament.used_g for filament in metadata.filaments)


async def preview_fill(db: AsyncSession, print_id: int, metadata: PrintMetadata) -> FillAnswer:
    """What filling *print_id* in from *metadata* would write, without writing it.

    The rows are built by the same path a starting print takes, against the
    mapping the printer reported for this one, so the spools shown are the ones
    that would be charged. Returns a schemas.FillAnswer.
    """
    from . import late_booking, store
    from .schemas import FillAnswer, FillFilament

    record = await _fillable_print(db, print_id)
    report = await store.read_start_report(db, print_id)
    rows = await service.build_filament_rows(
        db, record.printer_id, metadata, late_booking.mappings_of(report or {}), {}
    )
    expected = late_booking.shape_of_print(report, record.total_layers)
    return FillAnswer(
        ended_as=record.ended_as,
        warnings=late_booking.mismatches(expected, late_booking.shape_of_metadata(metadata)),
        filaments=[
            FillFilament(
                filament_id=row.filament_id,
                material=row.material,
                color_hex=row.color_hex,
                grams=row.estimated_grams,
                slot_index=row.slot_index,
                spool_id=row.spool_id,
            )
            for row in rows
        ],
    )


async def answer_fill(
    db: AsyncSession, print_id: int, metadata: PrintMetadata, choice: FillChoice
) -> FillAnswer:
    """The preview of filling *print_id* in, and once confirmed, the filling.

    The preview is built in both cases, so the answer to a confirmation shows
    what was written next to what was booked.
    """
    answer = await preview_fill(db, print_id, metadata)
    if not choice.confirm:
        return answer
    booked = await fill_print(
        db, print_id, metadata, finished=choice.finished, book=choice.book
    )
    not_booked = None
    if choice.book and not booked:
        not_booked = await _why_not_booked(db, print_id, answer)
    return answer.model_copy(update={"filled": True, "booked": booked, "not_booked": not_booked})


async def _why_not_booked(db: AsyncSession, print_id: int, answer: FillAnswer) -> str | None:
    """Why a print just filled in, with booking asked for, booked nothing.

    Told apart because the remedies differ: a missing spool is picked in the
    history, an unknown share is entered by hand, and a booking FilaMan refused
    left its reason on the print, where the history shows it. None where there
    was simply nothing to book, a stopped print at a share of zero.
    """
    from . import store

    if not any(row.spool_id is not None for row in answer.filaments):
        return NOT_BOOKED_NO_SPOOL
    record = await store.get_print(db, print_id)
    if not _share_known(record):
        return NOT_BOOKED_SHARE_UNKNOWN
    return NOT_BOOKED_FAILED if record.error else None


def _share_known(record: Any) -> bool:
    """Whether the share of its estimate a filled in print reached is known."""
    from .models import STATUS_FINISHED

    return record.status == STATUS_FINISHED or record.completed_fraction is not None


async def fill_print(
    db: AsyncSession,
    print_id: int,
    metadata: PrintMetadata,
    *,
    finished: bool | None = None,
    book: bool = True,
) -> dict[int, float]:
    """Fill a print recorded without its 3MF in from *metadata*, and book it.

    *finished* is asked only of a print whose end was not recorded, one that
    ended before 1.2.0. A print that did not finish and has no layer to read
    its share at is filled in but not booked: the share it reached is unknown,
    and an invented one on a spool is worse than a row to correct by hand, the
    same rule as for any stopped print (rules.booking_factor).

    Booking is the person's explicit choice here, not the auto_spend setting:
    they are looking at the spools it will go to. Returns the grams booked per
    spool, empty when nothing was.
    """
    from . import late_booking, store

    record = await _fillable_print(db, print_id)
    status = _ended_status(record.ended_as, finished)
    report = await store.read_start_report(db, print_id)
    rows = await service.build_filament_rows(
        db, record.printer_id, metadata, late_booking.mappings_of(report or {}), {}
    )

    if not await store.fill_print(db, print_id, status, metadata):
        await db.rollback()
        raise FillError(FILL_FILLED_MEANWHILE, f"print {print_id} was filled in meanwhile")
    await store.add_filament_rows(db, print_id, rows)
    await db.commit()
    logger.info("print %s: filled in by hand with %d filament(s)", print_id, len(rows))

    if not book or not _share_known(await store.get_print(db, print_id)):
        return {}
    return await service.spend_print(db, print_id)


async def _fillable_print(db: AsyncSession, print_id: int) -> Any:
    """The print, if it is one recorded without its 3MF that has ended."""
    from . import store
    from .models import STATUS_NO_3MF

    record = await store.get_print(db, print_id)
    if record is None:
        raise service.UsageError(f"print {print_id} does not exist")
    if record.status != STATUS_NO_3MF:
        raise FillError(FILL_NOT_FILLABLE, f"print {print_id} is not one without its 3MF")
    if record.finished_at is None:
        raise FillError(FILL_STILL_RUNNING, f"print {print_id} is still running")
    return record


def _ended_status(ended_as: str | None, finished: bool | None) -> str:
    """The status a filled in print takes: how it ended, or what we were told."""
    from .models import STATUS_CANCELLED, STATUS_FAILED, STATUS_FINISHED

    if ended_as in (STATUS_FINISHED, STATUS_CANCELLED, STATUS_FAILED):
        return ended_as
    if finished is None:
        raise FillError(FILL_END_UNKNOWN, "how this print ended was not recorded")
    return STATUS_FINISHED if finished else STATUS_CANCELLED
