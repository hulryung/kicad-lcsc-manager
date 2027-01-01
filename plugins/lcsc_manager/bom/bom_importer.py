"""Batch import orchestration for BOM files.

Given a list of :class:`~lcsc_manager.bom.bom_parser.BomEntry` objects, this
fetches each component and imports it via the existing single-part import
path (``LibraryManager.import_component``), reporting progress and a summary.

The orchestration is kept independent of wx so it can be unit-tested with
fake api/library objects.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, List, Optional

from ..api.lcsc_api import LCSCRateLimitError
from ..utils.logger import get_logger
from ..library.inventory import inventory

logger = get_logger("bom_importer")

# progress_cb(index, total, lcsc_id, phase) where phase in
# {"fetching", "importing", "done"}.
ProgressCallback = Callable[[int, int, str, str], None]
CancelCallback = Callable[[], bool]


@dataclass
class BomImportOptions:
    import_symbol: bool = True
    import_footprint: bool = True
    import_3d: bool = True
    missing_only: bool = False
    step_only: bool = False


@dataclass
class PartImportResult:
    lcsc_id: str
    success: bool
    symbol: bool = False
    footprint: bool = False
    model_3d: bool = False
    error: str = ""
    warnings: List[str] = field(default_factory=list)
    validation: str = ""
    saved: List[str] = field(default_factory=list)
    # The running KiCad already offers the symbol (KiCad 11).
    symbol_ready: bool = False

    @property
    def symbol_needs_reopen(self) -> bool:
        return self.symbol and not self.symbol_ready


@dataclass
class BomImportSummary:
    results: List[PartImportResult] = field(default_factory=list)
    cancelled: bool = False
    skipped: List[str] = field(default_factory=list)
    # True when the batch was stopped early because the API started
    # rate-limiting; hammering the remaining parts would only prolong it.
    rate_limited: bool = False
    # LCSC ids that were never attempted (batch stopped early).
    not_attempted: List[str] = field(default_factory=list)
    # Library-table messages from the imports (e.g. "restart KiCad" after the
    # shared library is first registered), de-duplicated, in order. They used
    # to be dropped, so a batch never passed them on.
    notifications: List[str] = field(default_factory=list)
    # Some library needs a project reopen / KiCad restart; its notice is in
    # `notifications`, which makes the generic reopen hint redundant.
    restart_required: bool = False

    @property
    def imported(self) -> List[PartImportResult]:
        return [r for r in self.results if r.success]

    @property
    def failed(self) -> List[PartImportResult]:
        return [r for r in self.results if not r.success]


class BomImporter:
    """Import a list of parsed BOM entries into the project libraries."""

    def __init__(self, api_client, library_manager):
        self.api_client = api_client
        self.library_manager = library_manager

    def import_entries(
        self,
        entries,
        options: BomImportOptions,
        progress_cb: Optional[ProgressCallback] = None,
        should_cancel: Optional[CancelCallback] = None,
    ) -> BomImportSummary:
        summary = BomImportSummary()
        total = len(entries)
        existing = {}
        if options.missing_only:
            try:
                existing = inventory(self.library_manager, check_links=options.import_3d)
            except Exception as exc:
                # A failed snapshot cannot authorize replacement. The manager
                # still checks each exact destination under the write lock.
                logger.warning(f"Cannot pre-filter completed parts: {exc}")

        for i, entry in enumerate(entries):
            if should_cancel is not None and should_cancel():
                summary.cancelled = True
                summary.not_attempted = [e2.lcsc_id for e2 in entries[i:]]
                break

            lcsc_id = entry.lcsc_id
            files = existing.get(lcsc_id)
            if files and not (
                    (options.import_symbol and not files.symbols)
                    or (options.import_footprint and not files.footprints)
                    or (options.import_3d and (files.unlinked or "STEP" not in files.models
                        or (not options.step_only and "WRL" not in files.models)))):
                summary.skipped.append(lcsc_id)
                continue
            if progress_cb is not None:
                progress_cb(i, total, lcsc_id, "fetching")

            # Fetch component data.
            try:
                info = self.api_client.search_component(lcsc_id)
            except LCSCRateLimitError as e:
                # The API is throttling — every further part would burn a
                # minute of retries and prolong the throttle. Stop the batch
                # and tell the user to retry later.
                logger.warning(f"BOM: rate limited at {lcsc_id}: {e}")
                summary.results.append(
                    PartImportResult(lcsc_id, False,
                                     error="Rate limited by EasyEDA")
                )
                summary.rate_limited = True
                summary.not_attempted = [e2.lcsc_id for e2 in entries[i + 1:]]
                break
            except Exception as e:  # network / API errors must not abort the batch
                logger.warning(f"BOM: fetch failed for {lcsc_id}: {e}")
                summary.results.append(
                    PartImportResult(lcsc_id, False, error=f"Fetch failed: {e}")
                )
                continue

            if not info or not info.get("easyeda_data"):
                summary.results.append(
                    PartImportResult(
                        lcsc_id, False,
                        error="No symbol/footprint in EasyEDA's library "
                              "(the part may still exist in the LCSC catalog)")
                )
                continue

            if info.get("lcsc_id") != lcsc_id:
                summary.results.append(PartImportResult(
                    lcsc_id, False, error=f"Requested {lcsc_id}, received {info.get('lcsc_id')}. Nothing written."))
                continue

            # Re-check cancellation between the fetch and import phases —
            # the fetch can take tens of seconds under throttling, and this
            # bounds how long an Abort takes to be honored.
            if should_cancel is not None and should_cancel():
                summary.cancelled = True
                summary.not_attempted = [e2.lcsc_id for e2 in entries[i:]]
                break

            # Import into libraries (reuse the single-part path).
            if progress_cb is not None:
                progress_cb(i, total, lcsc_id, "importing")
            try:
                extra = {}
                if options.missing_only or options.step_only:
                    extra = dict(missing_only=options.missing_only, should_cancel=should_cancel,
                                 formats=("step",) if options.step_only else ("step", "wrl"))
                result = self.library_manager.import_component(
                    easyeda_data=info["easyeda_data"],
                    component_info=info,
                    import_symbol=options.import_symbol,
                    import_footprint=options.import_footprint,
                    import_3d=options.import_3d, **extra,
                )
            except Exception as e:
                logger.error(f"BOM: import failed for {lcsc_id}: {e}", exc_info=True)
                summary.results.append(
                    PartImportResult(lcsc_id, False, error=f"Import failed: {e}")
                )
                continue

            if result.get("cancelled"):
                summary.cancelled = True
                summary.not_attempted = [e.lcsc_id for e in entries[i:]]
                break
            if result.get("skipped"):
                summary.skipped.append(lcsc_id)
                for note in result.get("warnings", []):
                    summary.notifications.append(f"{lcsc_id}: {note}")
                continue
            for note in result.get("notifications") or []:
                if note not in summary.notifications:
                    summary.notifications.append(note)
            summary.restart_required |= bool(result.get("restart_required"))

            part = PartImportResult(
                lcsc_id=lcsc_id,
                success=bool(result.get("success")),
                symbol=result.get("symbol") is not None,
                footprint=result.get("footprint") is not None,
                model_3d=bool(result.get("model_3d")),
                warnings=result.get("warnings", []),
                validation=result.get("validation", ""),
                symbol_ready=bool(result.get("symbol_ready")),
                saved=[key for key in ("symbol", "footprint", "linked") if result.get(key)]
                      + [key.upper() for key in (result.get("model_3d") or {})],
            )
            if not part.success and result.get("errors"):
                part.error = "; ".join(str(x) for x in result["errors"])
            summary.results.append(part)

        if progress_cb is not None:
            progress_cb(total, total, "", "done")

        return summary
