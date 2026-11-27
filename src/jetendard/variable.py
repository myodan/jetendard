"""Merge the upright variable sources and emit CSS-selected WOFF2 subsets."""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path

from fontTools.misc.roundTools import noRound, otRound
from fontTools.otlLib.builder import buildLigatureSubstSubtable, buildLookup
from fontTools.pens.recordingPen import DecomposingRecordingPointPen
from fontTools.pens.ttGlyphPen import TTGlyphPointPen
from fontTools.subset import Options, Subsetter
from fontTools.ttLib import TTFont
from fontTools.ttLib.tables._f_v_a_r import Axis
from fontTools.ttLib.tables._g_l_y_f import Glyph, flagOverlapSimple
from fontTools.ttLib.tables.otTables import NO_VARIATION_INDEX
from fontTools.ttLib.tables.TupleVariation import TupleVariation
from fontTools.varLib.featureVars import sortFeatureList

from jetendard.builder import (
    build_hangul_ccmp_mapping,
    calculate_fitted_transform,
    collect_cjk_codepoints,
    default_side_bearing_guard,
    derive_latin_advance,
    enforce_monospace_flags,
    get_vertical_safe_bounds,
    new_ot_table,
    source_glyph_for_codepoint,
    update_font_names,
    update_unicode_cmaps,
)

LATIN_VARIABLE_FILENAME = "JetBrainsMono[wght].ttf"
CJK_VARIABLE_FILENAME = "PretendardVariable.ttf"
CJK_SUBSET_CSS_FILENAME = "pretendardvariable-dynamic-subset.css"
logger = logging.getLogger(__name__)


def weight_axis(font: TTFont) -> Axis:
    if "glyf" not in font or "gvar" not in font or "fvar" not in font:
        raise ValueError("Expected a TrueType variable font with a wght axis")
    axes = font["fvar"].axes
    if [axis.axisTag for axis in axes] != ["wght"]:
        raise ValueError("Expected wght to be the only variation axis")
    return axes[0]


def weight_regions(font: TTFont) -> Iterator[tuple[float, dict[str, tuple[float, float, float]]]]:
    """Triangular supports at each JetBrains Mono avar knot, in mapped coordinates."""
    avar = font.get("avar")
    knots = sorted(avar.segments["wght"].items()) if avar else [(-1, -1), (0, 0), (1, 1)]
    for i, (user, peak) in enumerate(knots):
        if not user:
            continue
        lower = knots[i - 1][1] if i else peak
        upper = knots[i + 1][1] if i + 1 < len(knots) else peak
        yield user, {"wght": (lower, peak, upper)}


def simple_outline(glyph_set, name: str) -> Glyph:
    """Flatten components while retaining all points, without rounding at source UPM."""
    recording = DecomposingRecordingPointPen(glyph_set)
    glyph_set[name].drawPoints(recording)
    pen = TTGlyphPointPen(None)
    recording.replay(pen)
    return pen.glyph(round=noRound)


def add_jamo_composition(font: TTFont, added_names: dict[str, str]) -> None:
    """Keep Jamo and their unencoded ligature outputs shapeable in one web subset."""
    ligatures = defaultdict(dict)
    for parts, syllable in build_hangul_ccmp_mapping().items():
        if syllable in added_names and all(part in added_names for part in parts):
            names = tuple(added_names[part] for part in parts)
            ligatures[names[0]][names] = added_names[syllable]
    if not ligatures:
        return

    gsub = font["GSUB"].table
    lookup_list = gsub.LookupList.Lookup
    feature_list = gsub.FeatureList.FeatureRecord
    script_list = gsub.ScriptList.ScriptRecord
    feature = new_ot_table("Feature")
    feature.FeatureParams = None
    feature.LookupListIndex = [len(lookup_list)]
    record = new_ot_table("FeatureRecord")
    record.FeatureTag = "ccmp"
    record.Feature = feature
    lang = new_ot_table("LangSys")
    lang.ReqFeatureIndex = 0xFFFF
    lang.FeatureIndex = [len(feature_list)]
    script = new_ot_table("Script")
    script.DefaultLangSys = lang
    script.LangSysRecord = []
    record_script = new_ot_table("ScriptRecord")
    record_script.ScriptTag = "hang"
    record_script.Script = script

    # One extension subtable per leading Jamo keeps ligature offsets below 64 KiB.
    lookup_list.append(
        buildLookup(
            [buildLigatureSubstSubtable(group) for group in ligatures.values()],
            table="GSUB",
            extension=True,
        )
    )
    feature_list.append(record)
    script_list.append(record_script)
    script_list.sort(key=lambda item: item.ScriptTag)
    sortFeatureList(gsub)


def merge_variable_fonts(latin: TTFont, cjk: TTFont, family: str, korean_scale: float) -> None:
    """Preserve the Latin variable font and fit the Pretendard outlines into two cells."""
    axis = weight_axis(latin)
    cjk_axis = weight_axis(cjk)
    if not (
        cjk_axis.minValue <= axis.minValue < axis.defaultValue < axis.maxValue <= cjk_axis.maxValue
    ):
        raise ValueError("Pretendard must cover the JetBrains Mono weight range")
    if axis.defaultValue != cjk_axis.defaultValue or "avar" in cjk:
        raise ValueError("Expected Pretendard to use the Latin default weight and linear weights")
    cjk_regions = {(-1, -1, 0), (0, 1, 1)}
    if any(
        variation.axes["wght"] not in cjk_regions
        for variations in cjk["gvar"].variations.values()
        for variation in variations
    ):
        raise ValueError("Expected Pretendard outlines to vary linearly on each side of default")

    latin_advance = derive_latin_advance(latin)
    advance = 2 * latin_advance
    safe_ymin, safe_ymax = get_vertical_safe_bounds(latin)
    requested_scale = latin["head"].unitsPerEm / cjk["head"].unitsPerEm * korean_scale
    source_sets = [
        cjk.getGlyphSet(),
        cjk.getGlyphSet(location={"wght": axis.minValue}),
        cjk.getGlyphSet(location={"wght": axis.maxValue}),
    ]
    regions = list(weight_regions(latin))
    cmap = cjk.getBestCmap()
    glyf = latin["glyf"]
    glyph_order = list(latin.getGlyphOrder())
    hmtx = latin["hmtx"].metrics
    gvar = latin["gvar"].variations
    hvar = latin.get("HVAR")
    metric_maps = []
    if hvar is not None:
        if hvar.table.AdvWidthMap is None:
            hvar.table.AdvWidthMap = new_ot_table("VarIdxMap")
            hvar.table.AdvWidthMap.mapping = {g: i for i, g in enumerate(glyph_order)}
        metric_maps = [
            table.mapping
            for table in (hvar.table.AdvWidthMap, hvar.table.LsbMap, hvar.table.RsbMap)
            if table is not None
        ]
    added_names: dict[str, str] = {}

    for code in collect_cjk_codepoints(cmap):
        source_name = source_glyph_for_codepoint(code, cmap)
        if source_name is None:
            continue
        base, light, bold = [simple_outline(gs, source_name) for gs in source_sets]
        changes = []
        if base.numberOfContours:
            coords = base.coordinates
            bounds = [g.coordinates.calcBounds() for g in (base, light, bold)]
            fitted = calculate_fitted_transform(
                (
                    min(b[0] for b in bounds),
                    min(b[1] for b in bounds),
                    max(b[2] for b in bounds),
                    max(b[3] for b in bounds),
                ),
                target_width=advance,
                requested_scale=requested_scale,
                safe_ymin=safe_ymin,
                safe_ymax=safe_ymax,
                side_bearing_guard=default_side_bearing_guard(latin_advance),
                vertical_guard=1,
            )
            light_delta = (light.coordinates - coords) * fitted.scale
            bold_delta = (bold.coordinates - coords) * fitted.scale
            for user, support in regions:
                # Pretendard is linear in user coordinates, JetBrains Mono in avar coordinates.
                delta = light_delta if user < 0 else bold_delta
                points = [(otRound(x * abs(user)), otRound(y * abs(user))) for x, y in delta]
                if any(x or y for x, y in points):
                    # Identical phantom deltas keep the two-cell advance invariant.
                    changes.append(TupleVariation(support, points + [(0, 0)] * 4))
            coords *= fitted.scale
            coords.translate((fitted.shift_x, 0))
            coords.toInt()
            base.flags[0] |= flagOverlapSimple
            lsb = min(x for x, _ in coords)
        else:
            lsb = 0

        canonical_name = f"uni{code:04X}"
        name = f"{canonical_name}.cjk" if canonical_name in glyf else canonical_name
        glyf.glyphs[name] = base
        glyph_order.append(name)
        hmtx[name] = (advance, lsb)
        gvar[name] = changes
        for mapping in metric_maps:
            mapping[name] = NO_VARIATION_INDEX
        update_unicode_cmaps(latin, code, name)
        added_names[canonical_name] = name

    latin.setGlyphOrder(glyph_order)
    latin["OS/2"].recalcUnicodeRanges(latin)
    enforce_monospace_flags(latin)
    add_jamo_composition(latin, added_names)
    update_font_names(latin, family, "Regular")
    family_stem = "".join(family.split())
    names = latin["name"]
    copyright_text = "\n".join(
        text for font in (latin, cjk) if (text := font["name"].getDebugName(0))
    )
    for record in names.names:
        if record.nameID == 0:
            record.string = copyright_text
        elif record.nameID == 25:
            record.string = family_stem


def subset_groups(codepoints: set[int], upstream_css: str) -> Iterator[set[int]]:
    syllables = {cp for cp in codepoints if 0xAC00 <= cp <= 0xD7A3}
    jamo = {cp for cp in codepoints if 0x1100 <= cp <= 0x11FF}
    yield codepoints - syllables - jamo
    if jamo:
        yield jamo
    for ranges in re.findall(r"unicode-range:\s*([^;]+);", upstream_css):
        group = set()
        for item in ranges.split(","):
            first, _, last = item.strip().removeprefix("U+").partition("-")
            low = max(0xAC00, int(first, 16))
            high = min(0xD7A3, int(last or first, 16))
            group.update(cp for cp in range(low, high + 1) if cp in syllables)
        if group:
            yield group
            syllables.difference_update(group)
    if syllables:
        yield syllables


def css_unicode_ranges(codepoints: set[int]) -> str:
    codes = sorted(codepoints)
    start = end = codes[0]
    ranges = []
    for code in codes[1:]:
        if code == end + 1:
            end = code
            continue
        ranges.append(f"U+{start:X}-{end:X}" if start != end else f"U+{start:X}")
        start = end = code
    ranges.append(f"U+{start:X}-{end:X}" if start != end else f"U+{start:X}")
    return ", ".join(ranges)


def build_variable(
    latin_path: Path, cjk_dir: Path, output_dir: Path, family: str, korean_scale: float
) -> None:
    upstream_css = (cjk_dir / CJK_SUBSET_CSS_FILENAME).read_text(encoding="utf-8")
    stem = "".join(family.split())
    ttf = output_dir / "ttf" / f"{stem}.ttf"
    web = output_dir / "web" / "variable"
    subsets = web / "woff2-dynamic-subset"
    with (
        TTFont(latin_path, recalcTimestamp=False) as latin,
        TTFont(cjk_dir / CJK_VARIABLE_FILENAME) as cjk,
    ):
        merge_variable_fonts(latin, cjk, family, korean_scale)
        ttf.parent.mkdir(parents=True, exist_ok=True)
        latin.save(ttf)
        axis = weight_axis(latin)
        weight = f"{axis.minValue:g} {axis.maxValue:g}"
        codepoints = set(latin.getBestCmap())
    logger.info("Wrote %s", ttf)

    subsets.mkdir(parents=True, exist_ok=True)
    options = Options(layout_features=["*"], name_IDs=["*"], bidi_closure=False)
    rules = []
    for index, group in enumerate(subset_groups(codepoints, upstream_css)):
        filename = f"{stem}.subset.{index}.woff2"
        with TTFont(ttf, lazy=True, recalcTimestamp=False) as font:
            subsetter = Subsetter(options=options)
            subsetter.populate(unicodes=group)
            subsetter.subset(font)
            font.flavor = "woff2"
            font.save(subsets / filename)
        rules.append(
            f"@font-face {{\n"
            f"  font-family: '{family}';\n"
            f"  src: url('./{subsets.name}/{filename}') format('woff2');\n"
            f"  font-weight: {weight};\n"
            f"  font-style: normal;\n"
            f"  font-display: swap;\n"
            f"  unicode-range: {css_unicode_ranges(group)};\n"
            f"}}\n"
        )
    css = web / f"{stem.lower()}-dynamic-subset.css"
    css.write_text("\n".join(rules), encoding="utf-8")
    logger.info("Wrote %d variable WOFF2 subsets and %s", len(rules), css)
