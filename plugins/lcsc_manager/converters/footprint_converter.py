"""
Footprint Converter — convert EasyEDA footprints to KiCad .kicad_mod text.

Backed by a vendored subset of upstream easyeda2kicad.py
(plugins/lcsc_manager/vendor/easyeda2kicad/, AGPL-3.0). Upstream's
EasyedaFootprintImporter parses our raw LCSC API JSON directly, and
ExporterFootprintKicad emits S-expressions via plain string templates —
no external Python deps, no KicadModTree.
"""
import os
import tempfile
from typing import Dict, Any
from pathlib import Path

from ..utils.files import atomic_write_text, sexpr_escape
from ..utils.logger import get_logger
from .symbol_converter import sanitize_name
from ..vendor.easyeda2kicad.easyeda.easyeda_importer import EasyedaFootprintImporter
from ..vendor.easyeda2kicad.kicad.export_kicad_footprint import ExporterFootprintKicad

logger = get_logger()

# Stands in for the footprint's name while upstream's templates run.
_NAME_TOKEN = "LCSC_FOOTPRINT_NAME"


def _quoted(value) -> str:
    return f'"{sexpr_escape(value)}"'


class FootprintConverter:
    """Converter for EasyEDA footprints to KiCad format."""

    def __init__(self, model_uri_base: str = "${KIPRJMOD}/libs/lcsc/3dmodels"):
        """
        Args:
            model_uri_base: URI prefix used for 3D model references inside
                            generated .kicad_mod files. Trailing slash is
                            stripped.
        """
        self.logger = get_logger("footprint_converter")
        self.model_uri_base = model_uri_base.rstrip("/")

    def convert(
        self,
        easyeda_data: Dict[str, Any],
        component_info: Dict[str, Any],
        model_extension="wrl",
    ) -> str:
        """
        Convert EasyEDA footprint data to KiCad .kicad_mod text.

        Args:
            easyeda_data: raw EasyEDA API response for the component
            component_info: component metadata (lcsc_id, package, …)

        Returns:
            KiCad footprint S-expression as a single string.

        Raises:
            ValueError: if the EasyEDA data can't be parsed.
        """
        lcsc_id = component_info.get("lcsc_id", "unknown")
        self.logger.info(f"Converting footprint: {lcsc_id}")

        ee_footprint = EasyedaFootprintImporter(
            easyeda_cp_cad_data=easyeda_data
        ).output

        # Force the on-disk name to match our existing naming scheme
        # (LCSC_ID_PACKAGE), so symbol→footprint linkage and the existing
        # path layout keep working.
        name = self._get_footprint_name(component_info)
        self._quote_values(ee_footprint, lcsc_id)

        # Align the 3D model reference with the file Model3DConverter actually
        # writes to disk: "<lcsc_id>.wrl" / "<lcsc_id>.step". Upstream names the
        # reference after the EasyEDA model title (e.g. "DP9-TH_ZHOUR_DP-9P"),
        # which never matches our filename and leaves KiCad unable to find the
        # model (issue #5). Sharing the lcsc_id basename also lets KiCad's STEP
        # exporter locate the sibling .step. Must run before the exporter is
        # constructed — it copies model_3d.name into its output in __init__.
        if not model_extension:
            ee_footprint.model_3d = None
        elif ee_footprint.model_3d is not None:
            ee_footprint.model_3d.name = lcsc_id

        exporter = ExporterFootprintKicad(footprint=ee_footprint)

        # Upstream's export() writes to disk. Round-trip through a
        # tempfile to avoid forking upstream's templating code.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = os.path.join(tmp, "footprint.kicad_mod")
            exporter.export(
                footprint_full_path=tmp_path,
                model_3d_path=sexpr_escape(self.model_uri_base),
                model_3d_extension=model_extension,
            )
            with open(tmp_path, "r", encoding="utf-8") as f:
                text = f.read()

        text = self._insert_name(text, name)
        self.logger.info(f"Footprint conversion completed: {lcsc_id}")
        return text

    # ─── making upstream's output loadable ────────────────────────────

    def _quote_values(self, ee_footprint, lcsc_id: str) -> None:
        """
        Escape the EasyEDA strings before upstream's templates insert them.

        The templates write pad numbers, drawing texts and the footprint name
        without quotes, and the description, manufacturer and MPN in quotes
        but unescaped. An empty pad number, a text with a space, a package
        such as "SOT-23(TO-236)" or a `3.5"` in the description then gives a
        footprint KiCad can't load, and kicad-cli refuses the whole library.
        """
        info = ee_footprint.info
        info.name = _NAME_TOKEN         # see _insert_name
        for field in ("lcsc_id", "manufacturer", "mpn", "description"):
            setattr(info, field, sexpr_escape(getattr(info, field)))
        for text in ee_footprint.texts:
            text.text = _quoted(text.text)
        for pad in ee_footprint.pads:
            number = str(pad.number)
            if "(" in number and ")" in number:
                # EasyEDA's "VCC(3)" means pad 3. Upstream does this too, but
                # it would drop the quotes along with the name.
                number = number.split("(")[1].split(")")[0]
                self.logger.debug(
                    f"{lcsc_id}: normalized pad number {pad.number!r} → {number!r}")
            pad.number = _quoted(number)

    @staticmethod
    def _insert_name(text: str, name: str) -> str:
        """Put the quoted name where upstream wrote the token, under our
        library name so generated files are attributable to us."""
        return (text
                .replace(f"easyeda2kicad:{_NAME_TOKEN} ",
                         _quoted(f"kicad_lcsc_manager:{name}") + " ", 1)
                .replace(f"(fp_text value {_NAME_TOKEN} ",
                         f"(fp_text value {_quoted(name)} ", 1))

    # ─── naming + save helpers (used by library_manager) ─────────────

    def _get_footprint_name(self, component_info: Dict[str, Any]) -> str:
        """Generate the on-disk footprint name: ``LCSCID_SANITIZED_PACKAGE``."""
        lcsc_id = component_info.get("lcsc_id", "Unknown")
        package = component_info.get("package", "Unknown")
        # Same rule as the symbol's Footprint field (symbol_converter).
        return f"{lcsc_id}_{sanitize_name(package)}"

    def save_to_library(
        self,
        footprint_content: str,
        footprint_name: str,
        library_path: Path,
    ) -> bool:
        """Write the footprint into `<library_path>/<footprint_name>.kicad_mod`.

        Raises:
            IOError: the file couldn't be written. (This used to return
                False, which the caller ignored and reported as a success.)
        """
        try:
            library_path.mkdir(parents=True, exist_ok=True)
            out_file = library_path / f"{footprint_name}.kicad_mod"
            atomic_write_text(out_file, footprint_content)
            self.logger.info(f"Footprint saved: {out_file}")
            return True
        except Exception as e:
            self.logger.error(f"Failed to save footprint: {e}")
            raise IOError(f"Failed to save footprint: {e}")
