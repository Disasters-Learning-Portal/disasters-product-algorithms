import os
import re
import numpy as np
from scipy.ndimage import uniform_filter
from osgeo import gdal
from datetime import datetime
import json

from shared_utils.s3utils import *
from shared_utils.geotools import *
from shared_utils.product_paths import product_output_dir
from shared_utils import color_profile

# Constants
DEFAULT_SCALE_FACTOR = 0.0001
NODATA_FLOAT = -9999.0

# Cloud-mask class values, verified against real vendor scenes:
#   0 = outside the imagery footprint (the band's own declared nodata)
#   1 = clear
#   3 = cloud -- on an L1B scene the class-3 regions line up exactly with the
#       clouds visible in the vendor's own VISUAL product
#   2 = seen, rare (<0.01% of a scene), unidentified; treated as not-clear
#
# apply_mask keeps ONLY class 1, so anything else inside the footprint is
# unusable. The encoding is NOT constant across scenes -- one L1D scene was
# observed whose entire valid footprint was class 3 with zero class-1 pixels,
# making every index product 100% nodata. That is why cover is REPORTED rather
# than assumed.
CLOUD_NODATA_CLASS = 0
CLOUD_CLEAR_CLASS = 1

# Decimate the cloud band to at most this many pixels on its long edge when
# summarising. A full read of an 864 Mpx scene's mask costs ~860 MB in a
# pipeline that is already memory-bound; a decimated estimate of a percentage
# is accurate to well under 1%.
CLOUD_SUMMARY_MAX_DIM = 2048

# Clear-fraction thresholds (fractions OF THE IMAGERY FOOTPRINT).
# CLOUD_EFFECTIVELY_NONE is deliberately a small non-zero number rather than an
# `== 0` test: a genuinely 100%-cloud scene still carried 63 stray class-1
# pixels in a 1.3M-pixel sample (0.005%), which an exact check would miss.
CLOUD_EFFECTIVELY_NONE = 0.005
CLOUD_MOSTLY_OBSCURED = 0.30


def summarize_cloud_cover(cloud_file, max_dim=CLOUD_SUMMARY_MAX_DIM):
    """Report how much of a scene is usable, BEFORE any product is generated.

    Exists because the two product families fail differently and neither one
    says "this scene is unusable":

      * indices (ndvi/ndwi/evi) ARE cloud-masked, so a fully-clouded scene
        yields 100% nodata -- a blank product that reads as a broken pipeline
      * composites (truecolor/colorir) are NEVER cloud-masked (ticket #320),
        so the same scene yields a picture of cloud tops -- which also reads
        as a broken product

    Returns a dict with ``footprint_frac``, ``clear_frac``, ``cloud_frac`` and
    ``classes`` (value -> fraction of the whole raster), or ``None`` if the
    file could not be read. ``clear_frac``/``cloud_frac`` are fractions OF THE
    IMAGERY FOOTPRINT, not of the whole raster, since the off-swath fill is
    not a data-quality property of the scene.
    """
    try:
        ds = gdal.Open(cloud_file)
        if ds is None:
            raise RuntimeError(f"gdal.Open returned None for {cloud_file}")
        W, H = ds.RasterXSize, ds.RasterYSize
        scale = min(1.0, max_dim / max(W, H))
        bw, bh = max(1, int(W * scale)), max(1, int(H * scale))
        arr = ds.GetRasterBand(1).ReadAsArray(buf_xsize=bw, buf_ysize=bh)
        ds = None
    except Exception as e:
        # Never let a cosmetic report break a run.
        print(f"  WARNING: could not summarize cloud cover: {type(e).__name__}: {e}")
        return None

    total = arr.size
    values, counts = np.unique(arr, return_counts=True)
    classes = {int(v): int(c) / total for v, c in zip(values, counts)}

    footprint = int((arr != CLOUD_NODATA_CLASS).sum())
    if footprint == 0:
        print("  WARNING: cloud mask is entirely nodata - the scene has no imagery.")
        return {"footprint_frac": 0.0, "clear_frac": 0.0, "cloud_frac": 0.0,
                "classes": classes}

    clear = int((arr == CLOUD_CLEAR_CLASS).sum())
    clear_frac = clear / footprint
    cloud_frac = 1.0 - clear_frac

    print(f"  Cloud mask ({W}x{H}, sampled {bw}x{bh}): "
          + ", ".join(f"class {v}={f:.1%}" for v, f in sorted(classes.items())))
    print(f"  Imagery footprint: {footprint / total:.1%} of raster | "
          f"of that, CLEAR {clear_frac:.1%} / NOT-CLEAR {cloud_frac:.1%}")

    # Threshold, not `== 0.0`. A real 100%-cloud scene still had 63 stray
    # class-1 pixels out of a 1.3M-pixel footprint (0.005%), so exact float
    # equality silently missed it and downgraded the alarm to the mild branch.
    if clear_frac < CLOUD_EFFECTIVELY_NONE:
        print("  " + "!" * 68)
        print(f"  WARNING: THIS SCENE IS EFFECTIVELY CLOUD-COVERED "
              f"({clear_frac:.3%} clear).")
        print(f"    Cloud mask keeps only class {CLOUD_CLEAR_CLASS}; this "
              f"footprint is class "
              f"{sorted(v for v in classes if v != CLOUD_NODATA_CLASS)}.")
        print("    -> indices (ndvi/ndwi/evi) will be effectively EMPTY (all nodata)")
        print("    -> composites (truecolor/colorir) will show only cloud tops")
        print("    Neither product will be meaningful. Pick another date.")
        print("  " + "!" * 68)
    elif clear_frac < CLOUD_MOSTLY_OBSCURED:
        print(f"  WARNING: only {clear_frac:.1%} of this scene is clear; "
              f"index products will be mostly nodata.")

    return {"footprint_frac": footprint / total, "clear_frac": clear_frac,
            "cloud_frac": cloud_frac, "classes": classes}

# Retieving satellogic data from S3
def retrieve_satellogic_resources(date, level, bucket="csda-data-vendor-satellogic", prefix="disasters"):
    files = retrieve_s3_file_list(bucket, prefix)

    filtered_files = [
        x for x in files
        if len(x.split("/")) > 1 and f"_{level}_" in x.split("/")[1]
    ]

    subdirs = sorted(set(x.split("/")[1] for x in filtered_files))

    dates = [
        datetime.strptime(f"{x.split('_')[0]}_{x.split('_')[1]}", "%Y%m%d_%H%M%S")
        for x in subdirs
    ]

    if isinstance(date, str):
        date = datetime.strptime(date, "%Y-%m-%d %H:%M:%S")

    closest_date = min(dates, key=lambda d: abs(d - date))
    date_prefix = closest_date.strftime("%Y%m%d_%H%M%S")

    selected = [x for x in subdirs if x.startswith(date_prefix)][0]

    selected_files = [
        x for x in filtered_files
        if len(x.split("/")) > 1 and x.split("/")[1] == selected
    ]

    metadata = [
        x for x in selected_files
        if not x.lower().endswith((".tif", ".tiff"))
    ]

    tifs = [
        x for x in selected_files
        if x.lower().endswith((".tif", ".tiff"))
    ]

    print(f"Selected Satellogic folder: {selected}")
    print(f"Metadata files found: {len(metadata)}")
    print(f"TIF files found: {len(tifs)}")
    for t in tifs:
        print("  ", t)

    return (
        [f"s3://{bucket}/{x}" for x in metadata],
        [f"s3://{bucket}/{x}" for x in tifs],
    )


def report_satellogic_scenes(
    level,
    bucket="csda-data-vendor-satellogic",
    prefix="disasters",
) -> list[dict]:
    """List the Satellogic scenes available in the vendor bucket, newest first.

    Only scenes matching the given processing ``level`` (e.g. ``L1D``/``L1B``)
    are reported -- the level is encoded in the scene folder name, mirroring
    ``retrieve_satellogic_resources``. "Newest" is by S3 delivery time (the most
    recent ``LastModified`` across a scene's objects) -- i.e. when the vendor
    added it to the bucket -- so the top rows are the scenes closest to today.
    Each scene's acquisition datetime is parsed from the folder name (the value
    you pass back as ``--date``).

    Returns a list of dicts sorted by ``added_to_s3`` descending::

        {"date": "2026-04-18 19:33:05",         # pass back as --date
         "scene": "20260418_193305_..._L1D_...", # S3 scene folder name
         "acquired": datetime(...),              # acquisition time from the key
         "added_to_s3": datetime(...)}           # newest LastModified for the scene
    """
    pairs = retrieve_s3_file_list_with_timestamps(bucket, prefix)

    # scene subdir (parts[1], filtered by level as in
    # retrieve_satellogic_resources) -> newest LastModified among its objects.
    latest: dict = {}
    for key, last_modified in pairs:
        parts = key.split("/")
        if len(parts) <= 1 or f"_{level}_" not in parts[1]:
            continue
        subdir = parts[1]
        if subdir not in latest or last_modified > latest[subdir]:
            latest[subdir] = last_modified

    scenes = []
    for subdir, added in latest.items():
        tokens = subdir.split("_")
        try:
            acquired = datetime.strptime(f"{tokens[0]}_{tokens[1]}", "%Y%m%d_%H%M%S")
        except (IndexError, ValueError):
            continue  # subdir doesn't carry a parseable acquisition date
        scenes.append({
            "date": acquired.strftime("%Y-%m-%d %H:%M:%S"),
            "scene": subdir,
            "acquired": acquired,
            "added_to_s3": added,
        })

    scenes.sort(key=lambda s: s["added_to_s3"], reverse=True)
    return scenes

# Functions to retrieve metedata
def getSolarZenithAngle(meta):
    angle_files = [x for x in meta if x.endswith("_angles.geojson")]

    if not angle_files:
        print("WARNING: No solar angle metadata found.")
        return None

    try:
        data = json.loads(read_s3_file(angle_files[0], "utf-8"))
        return float(data["features"][0]["properties"]["solar"]["zenith"])

    except Exception as e:
        print(f"WARNING: Failed to parse solar angles: {e}")
        return None


def getScaleFactor(meta):
    metadata_json = [x for x in meta if (x.endswith(".json") or x.endswith(".geojson"))]

    for fp in metadata_json:
        try:
            data = json.loads(read_s3_file(fp, "utf-8"))

            if "radiometric_scale_factor" in data:
                sf = float(data["radiometric_scale_factor"])
                print(f"Using metadata scale factor: {sf}")
                return sf

        except Exception:
            pass

    print(f"Using default scale factor: {DEFAULT_SCALE_FACTOR}")
    return DEFAULT_SCALE_FACTOR


def infer_processing_level(paths):
    joined = " ".join(paths)

    if "_L1D_" in joined:
        return "L1D"
    if "_L1B_" in joined:
        return "L1B"

    return "UNKNOWN"


# Vendor band layouts, keyed by processing level. THE TWO LEVELS SHIP THE
# OPPOSITE RGB ORDER -- this module used to hardcode the L1D layout and apply it
# to both, which transposed red and blue on every L1B truecolor/colorIR and made
# ndvi/evi read blue where they meant red (ndwi was unaffected; bands 2 and 4 are
# the same either way). See .clinerules rule 50.
#
# L1D is declared twice by the vendor and both agree: the STAC `eo:bands` on the
# `analytic` asset (band1 blue 480nm, band2 green 545, band3 red 640, band4 nir
# 825) and the sibling `_TOA.vrt`'s ColorInterp elements. Confirmed functionally
# against the vendor's own VISUAL_0 rendering.
BAND_ORDER = {
    "L1D": {"blue": 1, "green": 2, "red": 3, "nir": 4},
    "L1B": {"red": 1, "green": 2, "blue": 3, "nir": 4},
}

# Layout assumed when the level cannot be inferred AND the file declares nothing.
DEFAULT_BAND_ORDER = "L1D"

_GCI_ROLE = {
    gdal.GCI_RedBand: "red",
    gdal.GCI_GreenBand: "green",
    gdal.GCI_BlueBand: "blue",
}


def band_order_from_colorinterp(ds):
    """Map role -> 1-based band index from the file's own ColorInterp, or None.

    Trusted ONLY when red, green and blue are each declared exactly once. GDAL
    defaults band 1 of a plain multi-band TIFF to ``Gray`` and the rest to
    ``Undefined``, so a partial declaration is a DRIVER DEFAULT, not a vendor
    statement -- treating it as one would be worse than the bug this replaces.
    Conversely a 4-band UInt16 file that names all three IS stating something
    deliberate, since that is not any driver's default.

    The vendor never declares NIR (band 4 carries no ColorInterp even on files
    where bands 1-3 do), so it is inferred as the single remaining band. If
    there is not exactly one leftover, the whole read is rejected rather than
    guessed at.
    """
    seen = {}
    for i in range(1, ds.RasterCount + 1):
        role = _GCI_ROLE.get(ds.GetRasterBand(i).GetColorInterpretation())
        if role:
            seen.setdefault(role, []).append(i)

    # All three present, none claimed twice.
    if set(seen) != {"red", "green", "blue"}:
        return None
    if any(len(bands) != 1 for bands in seen.values()):
        return None

    idx = {role: bands[0] for role, bands in seen.items()}

    leftover = [i for i in range(1, ds.RasterCount + 1) if i not in idx.values()]
    if len(leftover) != 1:
        return None

    idx["nir"] = leftover[0]
    return idx


def resolve_band_indices(ds, level):
    """Resolve {red,green,blue,nir} -> band index for THIS scene.

    Prefers the file's own ColorInterp so a future vendor layout change
    self-corrects, and falls back to the level's documented layout when the
    file declares nothing usable -- which is the common case, and is also what
    the committed 100x100 test crop looks like (its ColorInterp was stripped by
    the cropping helper, which rebuilds from rasterio's ``meta``).

    ALWAYS prints which source decided the mapping. A silently-wrong band order
    is exactly the failure this function exists to end, and it is invisible in
    the output: the products still look plausible because ``normalize_band``
    stretches each band independently.
    """
    idx = band_order_from_colorinterp(ds)
    if idx:
        print(f"Band order from the file's own ColorInterp: {idx}")
        return idx

    if level in BAND_ORDER:
        idx = BAND_ORDER[level]
        print(f"Band order from the {level} vendor layout "
              f"(file declares no usable ColorInterp): {idx}")
        return idx

    # Same "Band order" prefix as the two resolved branches, so one grep over a
    # job log finds the mapping however it was decided -- including the case
    # where it was not really decided at all.
    idx = BAND_ORDER[DEFAULT_BAND_ORDER]
    print(f"  WARNING: Band order UNRESOLVED -- unknown processing level "
          f"{level!r} and no ColorInterp; assuming the {DEFAULT_BAND_ORDER} "
          f"layout {idx}. VERIFY THE OUTPUT.")
    return idx


# Loading reflectance
def load_reflectance_band(ds, band_num, scale_factor):
    arr = ds.GetRasterBand(band_num).ReadAsArray().astype(np.float32)
    arr[arr == 0] = np.nan
    arr *= scale_factor
    return np.clip(arr, 0, 1)


# Applying solar zenith correction
def apply_solar_correction(arrays, sunzen):
    if sunzen is None:
        print("Skipping solar zenith correction.")
        return arrays

    scale = np.cos(np.radians(sunzen))

    if scale <= 0:
        print("Invalid solar correction scale.")
        return arrays

    print(f"Applying solar zenith correction: {sunzen:.2f}°")
    return [a / scale for a in arrays]


# Applying cloud mask
def apply_mask(arrays, cloud):
    # Keeps ONLY the clear class; everything else (cloud, the rare class 2, and
    # the off-swath 0 fill) becomes NaN. Shares CLOUD_CLEAR_CLASS with
    # summarize_cloud_cover so the reported "clear %" always matches what this
    # actually keeps -- if the two drifted, the report would be a lie.
    mask = cloud != CLOUD_CLEAR_CLASS
    return [np.where(mask, np.nan, a) for a in arrays]


# Normalizing the bands for composite imagery
def percentile_bounds(band, p_low=2, p_high=98):
    """The (lo, hi) stretch bounds of ``band`` over its finite samples, or None if it has none."""
    valid = band[np.isfinite(band)]

    if valid.size == 0:
        return None

    return np.percentile(valid, p_low), np.percentile(valid, p_high)


def normalize_band(band, p_low=2, p_high=98, bounds=None):
    """Stretch ``band`` to 0..1 between its percentile bounds.

    Pass ``bounds`` (from ``percentile_bounds``) to reuse bounds the caller already
    computed -- the true-colour composite records them in its colour profile.
    """
    if bounds is None:
        bounds = percentile_bounds(band, p_low, p_high)

    if bounds is None:
        return np.zeros_like(band)

    lo, hi = bounds

    if hi <= lo:
        return np.zeros_like(band)

    return np.clip((band - lo) / (hi - lo), 0, 1)


# Applying a Gamma correction to enhance image contrast
def apply_gamma(img, gamma=1.0):
    if gamma == 1.0:
        return img

    return np.power(np.clip(img, 0, 1), 1.0 / gamma)


def prepare_scene(paths, meta, use_mask=True, download_dir="/tmp/s3_temp"):
    level = infer_processing_level(paths)
    print(f"Detected processing level: {level}")

    scale_factor = getScaleFactor(meta)
    sunzen = getSolarZenithAngle(meta)

    print("Available paths:")
    for p in paths:
        print(p)

    # Support both newer L1D_SR products and older L1B products
    image_files = [
        x for x in paths
        if (
            x.lower().endswith("_analytic.tif")
            or x.lower().endswith("_toa_0.tif")
        )
    ]

    if not image_files:
        raise FileNotFoundError(
            "No Analytic or TOA tif found. Available paths:\n"
            + "\n".join(paths)
        )

    in_file = download_s3_file(image_files[0], download_dir)
    ds = gdal.Open(in_file)

    cloud_files = [
        x for x in paths
        if (
            x.lower().endswith("_cloud.tif")
            or x.lower().endswith("_cloud_0.tif")
        )
    ]

    # The cloud band is fetched for EVERY product, not just the masked ones.
    #
    # This used to be skipped entirely for composites (use_mask=False) to avoid
    # the download. But a composite is never cloud-masked, so on a fully-clouded
    # scene it silently renders a picture of cloud tops, while an index on the
    # SAME pixels comes out 100% nodata. Both look like a broken pipeline and
    # neither reports the actual cause, so the operator cannot tell a bad scene
    # from a bug. The report is what distinguishes them.
    #
    # The extra cost is small and worth it: the cloud band is ~0.2% of the TOA
    # it accompanies (5.8 MB against 2.6 GB on a real L1D scene). The FULL read
    # into memory still only happens when the mask is actually applied -- the
    # summary itself works off a decimated overview.
    cloud = None
    if cloud_files:
        cloud_file = download_s3_file(cloud_files[0], download_dir)
        summarize_cloud_cover(cloud_file)

        if use_mask:
            dc = gdal.Open(cloud_file)
            cloud = dc.GetRasterBand(1).ReadAsArray()
    else:
        print("No cloud tif found for this scene; cloud cover unknown"
              + ("; proceeding without a mask." if use_mask else "."))

    return (ds, cloud, in_file, level, scale_factor, sunzen)


def maybe_correct(arrays, level, sunzen):
    if level == "L1B":
        return apply_solar_correction(arrays, sunzen)

    print("Skipping solar correction for L1D.")
    return arrays


# Proper file naming conventions
def build_output_name(in_file, out_dir, product):
    """Derive the output COG name from a Satellogic image basename.

    Target (analytic-tiled, verified against real outputs):
      20260627_140714_051_SN33_L1D_MS_19N_724_1158_analytic.tif
        -> Satellogic_SN33_<product>_051_724_1158_2026-06-27T14:07:14Z.tif

    Fields are extracted by pattern, not fixed index: satellite (SN\\d+),
    capture-id (the 3-digit token right after the timestamp; absent on L1B),
    and the UTM tile's col/row (the two numeric groups of \\d+[A-Z]_(\\d+)_(\\d+);
    the zone and level are dropped). The band token (TOA/analytic) is ignored —
    the product comes from `product`. Empty tokens are dropped (no `__`), and the
    trailing ISO-8601-Zulu is the "already-named" completion marker. Vendor TOA
    scenes have no UTM tile, so they degrade cleanly to
    Satellogic_<SAT>_<product>_<capture>_<ISO>.tif with no bogus col/row.
    """
    fname = os.path.basename(in_file)
    parts = fname.split("_")

    dt = datetime.strptime("_".join(parts[0:2]), "%Y%m%d_%H%M%S")

    sat_m = re.search(r"SN\d+", fname)
    satellite = sat_m.group(0) if sat_m else "SNXX"

    # capture-id: 3-digit token after the timestamp (L1D layouts); absent on L1B
    capture_id = parts[2] if len(parts) > 2 and parts[2].isdigit() else ""

    # UTM tile col_row (analytic-tiled layout); zone dropped. Absent on TOA scenes.
    tile_m = re.search(r"\d+[A-Z]_(\d+)_(\d+)", fname)
    col_row = f"{tile_m.group(1)}_{tile_m.group(2)}" if tile_m else ""

    tokens = [t for t in ("Satellogic", satellite, product, capture_id, col_row) if t]
    stamp = dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    prod_dir = product_output_dir(out_dir, "satellogic", product)
    return os.path.join(prod_dir, f"{'_'.join(tokens)}_{stamp}.tif")


# Adaptive Lee smoothing filter for spectral indices (NaN-aware).
#
# A fresh implementation -- NOT capella.lee_filter (that SAR version is naive
# about NaN and would smear the -9999 nodata sentinel across cloud/edge pixels).
# Here the local mean/variance are computed by normalized convolution over the
# *valid* pixels only, so masked/NaN pixels neither contaminate nor receive a
# smoothed value; they stay NaN for the caller to fill with nodata. `size` is
# the odd window edge in pixels (restricted to {3,5,7} by the CLI).
def apply_lee_filter(arr, size):
    valid = np.isfinite(arr)
    if not valid.any():
        return arr

    v = valid.astype(np.float64)
    filled = np.where(valid, arr, 0.0).astype(np.float64)

    # uniform_filter returns the window MEAN; dividing the filled mean by the
    # valid-fraction recovers the mean over valid pixels only (the window size
    # cancels), so invalid neighbours are ignored rather than counted as zero.
    frac = uniform_filter(v, size, mode="constant")
    safe = frac > 0

    local_mean = np.zeros_like(filled)
    local_mean[safe] = uniform_filter(filled, size, mode="constant")[safe] / frac[safe]

    local_sqr = np.zeros_like(filled)
    local_sqr[safe] = uniform_filter(filled ** 2, size, mode="constant")[safe] / frac[safe]

    local_var = np.clip(local_sqr - local_mean ** 2, 0.0, None)
    overall_var = arr[valid].var()

    weights = local_var / (local_var + overall_var + 1e-12)
    out = local_mean + weights * (filled - local_mean)

    return np.where(valid, out, np.nan)


# Functions for specific products

def genTrueColor(paths, meta, out="/tmp/s3_temp", gamma=2.2, download_dir="/tmp/s3_temp"):
    # Color composites never mask clouds (ticket #320); skip the cloud fetch.
    ds, cloud, in_file, level, scale_factor, sunzen = prepare_scene(paths, meta, use_mask=False, download_dir=download_dir)

    band = resolve_band_indices(ds, level)
    red = load_reflectance_band(ds, band["red"], scale_factor)
    green = load_reflectance_band(ds, band["green"], scale_factor)
    blue = load_reflectance_band(ds, band["blue"], scale_factor)

    red, green, blue = maybe_correct([red, green, blue], level, sunzen)

    # NaN means nodata (load_reflectance_band does arr[arr == 0] = np.nan).
    # Take the mask from the SOURCE bands, not from the post-normalize stack:
    # normalize_band returns np.zeros_like(band) for a degenerate band (no
    # finite samples, or hi <= lo), which silently destroys the NaN and would
    # leave the whole scene opaque.
    valid_mask = np.isfinite(red) & np.isfinite(green) & np.isfinite(blue)
    alpha = (valid_mask * 255).astype(np.uint8)

    # Always stretch: raw reflectance x 255 is near-black (land is ~0-0.3) and
    # the published COG is what VEDA renders, with no rescale (issue #132).
    bounds = [percentile_bounds(x) for x in (red, green, blue)]
    r = normalize_band(red, bounds=bounds[0])
    g = normalize_band(green, bounds=bounds[1])
    b = normalize_band(blue, bounds=bounds[2])
    rgb = apply_gamma(np.dstack([r, g, b]), gamma)

    # nan_to_num before the cast: NaN -> uint8 is undefined behavior.
    out_img = np.nan_to_num(rgb, nan=0.0)
    out_img = (out_img * 255).astype(np.uint8)

    outfile = build_output_name(in_file, out, "truecolor")

    dump_geotiff_rgb(
        outfile, out_img[..., 0], out_img[..., 1], out_img[..., 2],
        ds.GetProjection(), ds.GetGeoTransform(), alpha=alpha,
    )

    _stamp_true_color(outfile, level, scale_factor, gamma, bounds)

    return outfile


def _stamp_true_color(outfile, level, scale_factor, gamma, bounds):
    """Record how this scene's true-colour composite was rendered (see shared_utils.color_profile).

    The stretch is scene-adaptive -- the percentile bounds below are computed from
    this scene and were never kept, so the colours could not be decoded. The scene's
    own radiometric scale factor and the run's gamma are likewise per-run, not
    the recipe's defaults, so both are written into the profile.
    """
    profile = color_profile.profile_for("satellogic", "truecolor", level)
    if profile is None:
        return color_profile.note_unregistered(outfile, "satellogic", "truecolor", level)

    for inp in profile["inputs"]:
        inp["scale"] = scale_factor

    # apply_gamma is a no-op at gamma 1.0, so the recipe has no power op then.
    if gamma == 1.0:
        profile["chain"] = [op for op in profile["chain"] if op["op"] != "power"]
    else:
        for op in profile["chain"]:
            if op["op"] == "power":
                op["g"] = 1.0 / gamma

    # Channel order is the recipe's (red, green, blue), as `bounds` is.
    profile["resolved"] = {
        "percentiles": [[float(bd[0]), float(bd[1])] if bd is not None else [None, None]
                        for bd in bounds],
    }
    return color_profile.stamp_profile(outfile, profile)


def gencolorIR(paths, meta, out="/tmp/s3_temp", gamma=2.2, download_dir="/tmp/s3_temp"):
    # Color composites never mask clouds (ticket #320); skip the cloud fetch.
    ds, cloud, in_file, level, scale_factor, sunzen = prepare_scene(paths, meta, use_mask=False, download_dir=download_dir)

    band = resolve_band_indices(ds, level)
    nir = load_reflectance_band(ds, band["nir"], scale_factor)
    red = load_reflectance_band(ds, band["red"], scale_factor)
    green = load_reflectance_band(ds, band["green"], scale_factor)

    nir, red, green = maybe_correct([nir, red, green], level, sunzen)

    # Mask from the SOURCE bands — see genTrueColor for why not from `rgb`.
    valid_mask = np.isfinite(nir) & np.isfinite(red) & np.isfinite(green)
    alpha = (valid_mask * 255).astype(np.uint8)

    # Always stretch -- see genTrueColor.
    r = normalize_band(nir)
    g = normalize_band(red)
    b = normalize_band(green)
    rgb = apply_gamma(np.dstack([r, g, b]), gamma)

    # nan_to_num before the cast: NaN -> uint8 is undefined behavior.
    out_img = np.nan_to_num(rgb, nan=0.0)
    out_img = (out_img * 255).astype(np.uint8)

    outfile = build_output_name(in_file, out, "colorir")

    dump_geotiff_rgb(
        outfile, out_img[..., 0], out_img[..., 1], out_img[..., 2],
        ds.GetProjection(), ds.GetGeoTransform(), alpha=alpha,
    )

    return outfile


def genNDVI(paths, meta, out="/tmp/s3_temp", filter_size=5, download_dir="/tmp/s3_temp"):
    # Indices always mask clouds (ticket #320).
    ds, cloud, in_file, level, scale_factor, sunzen = prepare_scene(paths, meta, use_mask=True, download_dir=download_dir)

    band = resolve_band_indices(ds, level)
    nir = load_reflectance_band(ds, band["nir"], scale_factor)
    red = load_reflectance_band(ds, band["red"], scale_factor)

    nir, red = maybe_correct([nir, red], level, sunzen)

    if cloud is not None:
        nir, red = apply_mask([nir, red], cloud)

    ndvi = (nir - red) / (nir + red + 1e-10)
    ndvi = np.clip(ndvi, -1, 1)
    ndvi = apply_lee_filter(ndvi, filter_size)   # smooth valid pixels before nodata fill
    ndvi[np.isnan(ndvi)] = NODATA_FLOAT

    outfile = build_output_name(in_file, out, "ndvi")

    dump_geotiff_float(outfile, ndvi, ds.GetProjection(), ds.GetGeoTransform())

    return outfile


def genNDWI(paths, meta, out="/tmp/s3_temp", filter_size=5, download_dir="/tmp/s3_temp"):
    # Indices always mask clouds (ticket #320).
    ds, cloud, in_file, level, scale_factor, sunzen = prepare_scene(paths, meta, use_mask=True, download_dir=download_dir)

    # Bands 2 and 4 are the same under both vendor layouts, so ndwi was never
    # affected by the L1B transposition. It resolves anyway so all five products
    # read the same way and no future edit can reintroduce a positional index.
    band = resolve_band_indices(ds, level)
    nir = load_reflectance_band(ds, band["nir"], scale_factor)
    green = load_reflectance_band(ds, band["green"], scale_factor)

    nir, green = maybe_correct([nir, green], level, sunzen)

    if cloud is not None:
        nir, green = apply_mask([nir, green], cloud)

    ndwi = (green - nir) / (green + nir + 1e-10)
    ndwi = np.clip(ndwi, -1, 1)
    ndwi = apply_lee_filter(ndwi, filter_size)   # smooth valid pixels before nodata fill
    ndwi[np.isnan(ndwi)] = NODATA_FLOAT

    outfile = build_output_name(in_file, out, "ndwi")

    dump_geotiff_float(outfile, ndwi, ds.GetProjection(), ds.GetGeoTransform())

    return outfile


def genEVI(paths, meta, out="/tmp/s3_temp", filter_size=5, download_dir="/tmp/s3_temp"):
    # Indices always mask clouds (ticket #320).
    ds, cloud, in_file, level, scale_factor, sunzen = prepare_scene(paths, meta, use_mask=True, download_dir=download_dir)

    band = resolve_band_indices(ds, level)
    blue = load_reflectance_band(ds, band["blue"], scale_factor)
    red = load_reflectance_band(ds, band["red"], scale_factor)
    nir = load_reflectance_band(ds, band["nir"], scale_factor)

    blue, red, nir = maybe_correct([blue, red, nir], level, sunzen)

    if cloud is not None:
        blue, red, nir = apply_mask([blue, red, nir], cloud)

    denom = nir + 6 * red - 7.5 * blue + 1

    evi = 2.5 * (nir - red) / (denom + 1e-10)
    evi = np.clip(evi, -1, 1)
    evi = apply_lee_filter(evi, filter_size)   # smooth valid pixels before nodata fill
    evi[np.isnan(evi)] = NODATA_FLOAT

    outfile = build_output_name(in_file, out, "evi")

    dump_geotiff_float(outfile, evi, ds.GetProjection(), ds.GetGeoTransform())

    return outfile