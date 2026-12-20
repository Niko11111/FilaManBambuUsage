"""The seam to FilaMan.

This is the only module that reaches into FilaMan's own ``app`` package, and it
is the executable form of the coupling table in ``docs/02_FilaMan_Plugin_API.md``
section 8. When a FilaMan update moves a model or renames a service, exactly one
file of this plugin has to follow.

Every import of ``app`` and of SQLAlchemy happens inside the function that needs
it, never at the module header. Two reasons, both deliberate:

  * ``app`` exists only inside a running FilaMan. A module level import would
    make this plugin unimportable for the test suite, which runs on the standard
    library alone, and would take every pure helper down with it.
  * A moved or renamed FilaMan internal becomes one named error,
    ``FilaManUnavailableError``, instead of an ImportError raised from somewhere
    deep inside an MQTT callback.

Nothing here decides anything. Reading is reading, and booking is delegated to
FilaMan's ``SpoolService``, which owns the sign, the aggregation and the clamp at
zero (``docs/04_Data_Model.md`` section 3).

May import: nothing from this plugin. Must not import tracker, router, service,
store, bambulabs_api or fastapi. Enforced by tools/check_architecture.py.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # imported for annotations only
    from collections.abc import AsyncIterator
    from datetime import datetime

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

logger = logging.getLogger(__name__)

# The driver plugin whose slot state this plugin reads. A printer on any other
# driver is none of our business.
BAMBU_DRIVER_KEY = "bambulab"

# Written to SpoolEvent.source, so a booking is recognisable in FilaMan's spool
# log and separable from the scale and from manual entry.
CONSUMPTION_SOURCE = "bambu_usage"

# This plugin's key in FilaMan's InstalledPlugin table, as in plugin.json.
PLUGIN_KEY = "bambu_usage"

# FilaMan's package, and the file beside it that holds FilaMan's version.
FILAMAN_PACKAGE = "app"
FILAMAN_VERSION_FILE = "version.txt"

# Keys the Bambu Lab driver stores in Printer.driver_config through its
# config_schema. A printer missing one of them cannot be watched.
CONFIG_HOST = "host"
CONFIG_SERIAL = "serial"
CONFIG_ACCESS_CODE = "access_code"

# Where the Bambu Lab driver records "<ams_id>-<tray_id>" on a slot. This is the
# bridge between a tray number out of ams_mapping and a FilaMan spool.
SLOT_INDEX_FIELD = "slot_index"

# FilaMan's own word for a correction that moves the remaining weight by a given
# amount, in either direction.
ADJUSTMENT_RELATIVE = "relative"

# What FilaMan passes to SQLite so several workers wait for each other instead of
# failing with "database is locked". The listeners open their own connection and
# have to be just as patient. Taken from app/core/database.py.
SQLITE_BUSY_TIMEOUT_SECONDS = 30


class FilaManUnavailableError(RuntimeError):
    """FilaMan's internals are not importable, or they have moved."""


@dataclass(frozen=True)
class BambuPrinter:
    """One printer this plugin may watch, reduced to what a listener needs.

    Built at this boundary so no raw driver_config dict travels deeper into the
    plugin.
    """

    printer_id: int
    name: str
    host: str
    serial: str
    access_code: str


def _import_names(module_name: str, *names: str) -> tuple[Any, ...]:
    """Return named attributes out of a module the FilaMan runtime provides.

    A missing module and a missing attribute end up as the same error class on
    purpose: from this plugin's point of view they are one failure, namely that
    the host application does not look the way this module expects.
    """
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise FilaManUnavailableError(
            f"module '{module_name}' is not importable, "
            "this plugin only runs inside FilaMan"
        ) from exc

    try:
        return tuple(getattr(module, name) for name in names)
    except AttributeError as exc:
        raise FilaManUnavailableError(
            f"'{module_name}' does not provide {', '.join(names)}, "
            "FilaMan may have moved or renamed it"
        ) from exc


def get_engine() -> AsyncEngine:
    """Return FilaMan's database engine, for DDL that needs no session."""
    (engine,) = _import_names("app.core.database", "engine")
    return engine


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Yield a database session for work that has no HTTP request behind it.

    The listeners run outside any request and therefore cannot use FilaMan's
    DBSession dependency. Committing is left to the caller, so that one unit of
    work stays one transaction.
    """
    (async_session_maker,) = _import_names("app.core.database", "async_session_maker")
    async with async_session_maker() as session:
        yield session


async def is_plugin_active(db: AsyncSession) -> bool:
    """Whether FilaMan's switch for this plugin is on.

    FilaMan stops serving a switched off plugin's routes, but it cannot stop the
    background task this plugin started itself, so the tracker has to ask.

    A plugin without a row counts as active. Only an explicit "off" stops the
    tracking: a hand copied development install has no row, and silently never
    tracking there would be the harder fault to find.
    """
    (select,) = _import_names("sqlalchemy", "select")
    (InstalledPlugin,) = _import_names("app.models.plugin", "InstalledPlugin")

    statement = select(InstalledPlugin.is_active).where(InstalledPlugin.plugin_key == PLUGIN_KEY)
    return await db.scalar(statement) is not False


async def list_bambu_printers(db: AsyncSession) -> list[BambuPrinter]:
    """Return the active printers driven by the Bambu Lab plugin.

    Credentials come out of Printer.driver_config, so a printer is configured
    exactly once, in FilaMan. This plugin never asks for them again.
    """
    (select,) = _import_names("sqlalchemy", "select")
    (Printer,) = _import_names("app.models.printer", "Printer")

    statement = select(Printer).where(
        Printer.driver_key == BAMBU_DRIVER_KEY,
        Printer.is_active.is_(True),
        Printer.deleted_at.is_(None),
    )
    rows = (await db.execute(statement)).scalars().all()

    printers = []
    for row in rows:
        printer = _to_bambu_printer(row)
        if printer is not None:
            printers.append(printer)
    return printers


def _to_bambu_printer(row: Any) -> BambuPrinter | None:
    """Convert one Printer record into this plugin's own dataclass.

    Returns None when the driver config is incomplete. A printer the Bambu Lab
    driver itself cannot reach is not an error of this plugin, it is a printer
    to skip, and skipping it must not take the other printers down.
    """
    config = row.driver_config
    if not isinstance(config, dict):
        logger.warning("Printer %s has no usable driver_config, skipping", row.id)
        return None

    host = config.get(CONFIG_HOST)
    serial = config.get(CONFIG_SERIAL)
    access_code = config.get(CONFIG_ACCESS_CODE)
    if not (host and serial and access_code):
        logger.warning(
            "Printer %s is missing host, serial or access code in driver_config, skipping",
            row.id,
        )
        return None

    return BambuPrinter(
        printer_id=row.id,
        name=row.name,
        host=str(host),
        serial=str(serial),
        access_code=str(access_code),
    )


async def resolve_spool_for_slot(
    db: AsyncSession,
    printer_id: int,
    slot_index: str,
) -> int | None:
    """Look up which FilaMan spool currently sits in *slot_index*.

    The slot is matched in Python rather than in SQL. slot_index lives inside the
    JSON column PrinterSlot.custom_fields, JSON access differs between SQLite,
    MySQL and PostgreSQL, and a printer has at most a handful of slots. A
    dialect independent comparison is worth more here than an index.

    Returns None when the slot is unknown or holds nothing. That is a normal
    outcome and not an error: the caller records the row for manual assignment
    instead of guessing.
    """
    (select,) = _import_names("sqlalchemy", "select")
    (PrinterSlotAssignment,) = _import_names("app.models.printer", "PrinterSlotAssignment")

    slots = await _printer_slots(db, printer_id)
    slot = next((s for s in slots if _slot_index_of(s) == slot_index), None)
    if slot is None:
        return None

    assignment = (
        await db.execute(
            select(PrinterSlotAssignment).where(PrinterSlotAssignment.slot_id == slot.id)
        )
    ).scalars().first()

    return assignment.spool_id if assignment is not None else None


async def loaded_spools(db: AsyncSession, printer_id: int) -> dict[str, int]:
    """Which FilaMan spool sits in which slot of *printer_id*, by slot_index.

    Only slots holding a spool are listed. The page reads it to name a spool the
    printer's filament backup could carry a print on with. Matched in Python
    for the same reason as resolve_spool_for_slot, and where a slot carries more
    than one assignment the first found counts, as it does there.
    """
    (select,) = _import_names("sqlalchemy", "select")
    (PrinterSlotAssignment,) = _import_names("app.models.printer", "PrinterSlotAssignment")

    indexes = {
        slot.id: index
        for slot in await _printer_slots(db, printer_id)
        if (index := _slot_index_of(slot)) is not None
    }
    if not indexes:
        return {}

    assignments = (
        await db.execute(
            select(PrinterSlotAssignment).where(
                PrinterSlotAssignment.slot_id.in_(list(indexes))
            )
        )
    ).scalars().all()

    loaded: dict[str, int] = {}
    for assignment in assignments:
        if assignment.spool_id is not None:
            loaded.setdefault(indexes[assignment.slot_id], int(assignment.spool_id))
    return loaded


async def slot_names(db: AsyncSession, printer_id: int) -> dict[str, str]:
    """What FilaMan's Bambu Lab driver calls each slot of *printer_id*.

    "AMS 1 - Slot 3" and "AMS HT 1 - Slot 1" say more than "0-2" and "128-0",
    and they are the names FilaMan's own printer view shows, so the page uses
    them rather than inventing a third scheme. The driver also knows the AMS
    Lite and the AMS 3H, which a scheme of our own would have to learn first.
    A slot without a name is left out, and the page falls back to its index.
    """
    return {
        index: str(slot.name)
        for slot in await _printer_slots(db, printer_id)
        if (index := _slot_index_of(slot)) is not None and slot.name
    }


async def _printer_slots(db: AsyncSession, printer_id: int) -> list[Any]:
    """Every PrinterSlot FilaMan keeps for *printer_id*."""
    (select,) = _import_names("sqlalchemy", "select")
    (PrinterSlot,) = _import_names("app.models.printer", "PrinterSlot")

    return list(
        (
            await db.execute(select(PrinterSlot).where(PrinterSlot.printer_id == printer_id))
        ).scalars().all()
    )


def _slot_index_of(slot: Any) -> str | None:
    """Read custom_fields["slot_index"] off a PrinterSlot, tolerating anything.

    The column is free form JSON written by another plugin, so every shape other
    than a dict carrying the key is treated as "this slot has no index".
    """
    fields = slot.custom_fields
    if not isinstance(fields, dict):
        return None

    value = fields.get(SLOT_INDEX_FIELD)
    return None if value is None else str(value)


async def load_spool(db: AsyncSession, spool_id: int) -> Any | None:
    """Load one spool through FilaMan's own loader.

    **Not db.get().** ``SpoolService.record_consumption`` reaches for
    ``spool.status`` on its way, and a relationship that was never loaded is
    fetched lazily, which an async session answers with MissingGreenlet rather
    than with data. ``SpoolService.get_spool`` eagerly loads exactly what its own
    code goes on to touch, which is the whole reason to call FilaMan's entry
    points instead of assembling queries of our own.

    History outlives the spool it refers to, which is why a missing spool is an
    expected answer rather than a failure.
    """
    (SpoolService,) = _import_names("app.services.spool_service", "SpoolService")
    return await SpoolService(db).get_spool(spool_id)


async def record_consumption(
    db: AsyncSession,
    spool: Any,
    grams: float,
    event_at: datetime,
    note: str | None = None,
) -> None:
    """Book *grams* against *spool* through FilaMan's own service.

    Pass a positive value: SpoolService flips the sign, writes the SpoolEvent
    that forms the audit trail, aggregates events from the same source that fall
    close together and clamps the remaining weight at zero. This plugin
    recomputes none of that.

    **The call commits the session**, on every path through it. Whatever this
    plugin has pending in the same session is committed along with it, which is
    what decides the order of operations in service.py.
    """
    (SpoolService,) = _import_names("app.services.spool_service", "SpoolService")
    await SpoolService(db).record_consumption(
        spool,
        delta_weight_g=grams,
        event_at=event_at,
        source=CONSUMPTION_SOURCE,
        note=note,
    )


async def record_adjustment(
    db: AsyncSession,
    spool: Any,
    delta_grams: float,
    event_at: datetime,
    note: str | None = None,
) -> None:
    """Move the remaining weight of *spool* by *delta_grams*.

    Positive puts material back, negative takes more away. This is the only way
    to correct a booking downwards: record_consumption turns a positive value
    into a deduction and can therefore never give anything back.

    Commits the session, exactly like record_consumption.
    """
    (SpoolService,) = _import_names("app.services.spool_service", "SpoolService")
    await SpoolService(db).record_adjustment(
        spool,
        adjustment_type=ADJUSTMENT_RELATIVE,
        event_at=event_at,
        delta_weight_g=delta_grams,
        source=CONSUMPTION_SOURCE,
        note=note,
    )


def create_background_engine() -> AsyncEngine:
    """Build a database engine for the listeners' own event loop.

    A connection pool belongs to the loop that created it, so the listeners
    cannot borrow FilaMan's engine from their thread. URL and the SQLite
    specific arguments come from FilaMan's own configuration, so both engines
    behave the same against the same file.

    The caller owns the engine and has to dispose of it.
    """
    (create_async_engine,) = _import_names("sqlalchemy.ext.asyncio", "create_async_engine")
    (config,) = _import_names("app.core.config", "settings")

    url = str(config.database_url)
    arguments: dict[str, Any] = {}
    if url.startswith("sqlite"):
        arguments["connect_args"] = {
            "check_same_thread": False,
            "timeout": SQLITE_BUSY_TIMEOUT_SECONDS,
        }

    return create_async_engine(url, **arguments)


def background_sessions(engine: AsyncEngine) -> Any:
    """Return a session maker bound to *engine*."""
    (async_sessionmaker,) = _import_names("sqlalchemy.ext.asyncio", "async_sessionmaker")
    return async_sessionmaker(engine, expire_on_commit=False)


async def installed_versions(db: AsyncSession) -> tuple[str | None, str | None]:
    """FilaMan's own version and the Bambu Lab driver's, for the diagnostics text.

    Either is None where it cannot be read. The text is what a user sends when
    something is already wrong, so a missing version must cost one word in it
    and never the whole text.
    """
    return _filaman_version(), await _driver_version(db)


def _filaman_version() -> str | None:
    """Read version.txt beside FilaMan's app package, where FilaMan reads it too.

    In the container that is /app/version.txt next to /app/app, see
    ``_read_installed_version`` in FilaMan's app/api/v1/system.py.
    """
    try:
        spec = importlib.util.find_spec(FILAMAN_PACKAGE)
    except (ImportError, ValueError):
        return None
    if spec is None or not spec.origin:
        return None
    version_file = Path(spec.origin).resolve().parents[1] / FILAMAN_VERSION_FILE
    try:
        return version_file.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


async def _driver_version(db: AsyncSession) -> str | None:
    """The version of the Bambu Lab driver plugin, as FilaMan recorded it."""
    try:
        (select,) = _import_names("sqlalchemy", "select")
        (InstalledPlugin,) = _import_names("app.models.plugin", "InstalledPlugin")
    except FilaManUnavailableError:
        return None
    # The driver's plugin key and the driver_key of its printers are one name.
    statement = select(InstalledPlugin.version).where(
        InstalledPlugin.plugin_key == BAMBU_DRIVER_KEY
    )
    found = await db.scalar(statement)
    return str(found) if found else None


async def load_currency(db: AsyncSession) -> str | None:
    """The three letter currency code FilaMan shows money in.

    Read here rather than by the page, because FilaMan exposes its application
    settings to administrators only, while the plugin page is for anyone who may
    see a spool.
    """
    (select,) = _import_names("sqlalchemy", "select")
    (AppSettings,) = _import_names("app.models.app_settings", "AppSettings")

    row = (await db.execute(select(AppSettings.currency).limit(1))).first()
    return str(row.currency) if row is not None and row.currency else None


async def find_spool_by_rfid(db: AsyncSession, uid: str) -> int | None:
    """Which FilaMan spool carries the RFID tag *uid*, if any.

    Bambu writes a uuid onto every spool tag, and FilaMan keeps it on the spool
    as ``rfid_uid``. Matching the two is what lets a print find its spools when
    no slot assignment exists, see docs/01_Design.md section 6.

    Compared without regard to case: the printer reports upper case, and what is
    stored is whatever the person who entered it typed. Returns None when the
    tag belongs to nothing, which is normal rather than an error.
    """
    if not uid:
        return None

    (func, select) = _import_names("sqlalchemy", "func", "select")
    (Spool,) = _import_names("app.models.spool", "Spool")

    row = (
        await db.execute(
            select(Spool.id).where(func.lower(Spool.rfid_uid) == uid.strip().lower()).limit(1)
        )
    ).scalars().first()

    return int(row) if row is not None else None


async def load_spool_prices(db: AsyncSession, spool_ids: list[int]) -> dict[int, float]:
    """Return what one gram of filament costs, per spool.

    Spools without the numbers to work it out are simply absent from the result.
    """
    if not spool_ids:
        return {}

    (select,) = _import_names("sqlalchemy", "select")
    (selectinload,) = _import_names("sqlalchemy.orm", "selectinload")
    (Spool,) = _import_names("app.models.spool", "Spool")

    # The filament comes along in the same query: an async session cannot load
    # it lazily later, and price_per_gram falls back on it.
    query = select(Spool).options(selectinload(Spool.filament)).where(Spool.id.in_(spool_ids))
    rows = (await db.execute(query)).scalars().all()

    prices = {}
    for row in rows:
        price = price_per_gram(row)
        if price is not None:
            prices[row.id] = price
    return prices


def price_per_gram(spool: Any) -> float | None:
    """What one gram of filament on *spool* cost, or None if it cannot be said.

    FilaMan's own rule, ``price_per_gram`` in ``app/services/print_job_service.py``
    (3.x), so a print costs the same here as in FilaMan's print jobs:

    1. The spool's purchase price over its net weight: the gross start weight
       minus the empty spool, or the filament's net weight where the spool has
       no usable start weight.
    2. Without a purchase price, the filament's list price over the filament's
       net weight.

    Ported rather than called, because the plugin runs on FilaMan 2.0.6 and the
    function only came with the print jobs. tests/test_filaman.py holds the two
    side by side wherever FilaMan is importable.
    """
    filament = getattr(spool, "filament", None)
    filament_net = _filament_net_weight(filament)

    if spool.purchase_price is not None:
        net = _spool_net_weight(spool) or filament_net
        if net:
            return float(spool.purchase_price) / net

    filament_price = getattr(filament, "price", None)
    if filament_price is not None and filament_net:
        return float(filament_price) / filament_net
    return None


def _spool_net_weight(spool: Any) -> float | None:
    """Gross start weight minus the empty spool, None when that is no weight.

    A missing empty spool weight counts as zero and a start weight of zero as
    missing, both as FilaMan does it.
    """
    total = spool.initial_total_weight_g
    if not total:
        return None

    net = float(total) - float(spool.empty_spool_weight_g or 0)
    return net if net > 0 else None


def _filament_net_weight(filament: Any) -> float | None:
    """The material on one spool of *filament*, None when unknown or not positive."""
    net = getattr(filament, "raw_material_weight_g", None)
    if net is None or net <= 0:
        return None
    return float(net)
