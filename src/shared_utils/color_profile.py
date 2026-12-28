"""Color Interpretation Profiles (CIP) for the rendered composites we publish.

An 8-bit RGB composite has no intrinsic meaning: a pixel's colour is only
interpretable through the rendering recipe that produced it (bands, DN ->
reflectance, stretch, gamma, alpha). A CIP is that recipe as a small JSON
document, so any colour can be decoded back to a physical interval. The
specification, experiments and decoder live in the research repository
``kyle-lesinger/color-interpretation-profile``; this module only builds the
recipes our renderers implement and stamps them onto the products.

The profile is written onto the GeoTIFF as three dataset tags, so it travels
with the pixels:

``CIP_PROFILE``  the profile id (``sentinel2_odr_true_color``)
``CIP_VERSION``  the schema version (``0.1``)
``CIP``          the full profile as compact JSON, including any per-scene
                 ``resolved`` parameters

``convert_to_cog`` carries source-dataset tags through on both of its engine
paths, so stamping the intermediate GeoTIFF is enough -- no engine branch needs
to know about it. Anything that REWRITES the file (the RGBA conversion, a
mosaic) drops the tags, so stamp after the last such step.

Two kinds of profile:

* **Built from the code** (:func:`log_composite_profile`, the STAC/ODR Landsat
  and Sentinel-2 composites). The stretch constants are the renderer's own, and
  the scale/offset come from the STAC items being rendered, so the profile
  cannot drift from the code or hard-code a processing baseline.
* **Shipped as JSON** (``color_profiles/``, :data:`PROFILE_FOR`). Fixed recipes
  copied from the research repository.

Scene-adaptive recipes (a percentile stretch) cannot be decoded from the recipe
alone: the stretch bounds are computed per scene and used to be thrown away.
Such a profile is refused unless the renderer supplies those values in
``resolved`` -- an un-decodable profile that *looks* complete is worse than none.
"""

import copy
import json
import os
from functools import lru_cache
from pathlib import Path

from osgeo import gdal

gdal.UseExceptions()

PROFILE_DIR = Path(__file__).resolve().parent / "color_profiles"

#: Schema version the profiles are written against.
CIP_VERSION = "0.1"

TAG_PROFILE = "CIP_PROFILE"
TAG_VERSION = "CIP_VERSION"
TAG_DOC = "CIP"

#: ``(sensor, product token, processing level) -> shipped profile id``. Keys use the
#: spelling of ``product_paths.PRODUCT_DIRS`` and the level token the pipeline
#: carries. The level is part of the key because a recipe is only true for the level
#: it was derived from (Satellogic L1B adds a sun-angle step the L1D recipe lacks);
#: a product at a level with no entry gets NO profile and a printed note.
PROFILE_FOR = {
    ("satellogic", "truecolor", "L1D"): "satellogic_tc_p2p98_g22",
}


@lru_cache(maxsize=None)
def _read(profile_id):
    path = PROFILE_DIR / f"{profile_id}.json"
    if not path.is_file():
        raise FileNotFoundError(f"no colour profile {profile_id!r} in {PROFILE_DIR}")
    return json.loads(path.read_text())


def load_profile(profile_id):
    """A private deep copy of a shipped profile (callers adjust it per scene)."""
    return copy.deepcopy(_read(profile_id))


def profile_for(sensor, product, level):
    """The shipped profile for ``(sensor, product, level)``, or None if none is registered."""
    pid = PROFILE_FOR.get((sensor, product, level))
    return load_profile(pid) if pid else None


def profile_tags(profile):
    """The three dataset tags that carry ``profile``.

    Raises ValueError for a scene-adaptive profile with no ``resolved`` values.
    """
    if profile.get("scene_adaptive") and not profile.get("resolved"):
        raise ValueError(
            f"colour profile {profile['id']!r} is scene-adaptive: its stretch is computed "
            "per scene, so it needs the scene's resolved parameters to be decodable"
        )
    return {
        TAG_PROFILE: profile["id"],
        TAG_VERSION: profile["cip_version"],
        TAG_DOC: json.dumps(profile, separators=(",", ":"), sort_keys=True),
    }


def stamp_profile(path, profile):
    """Write ``profile``'s tags onto the (plain, not yet COG) GeoTIFF at ``path``."""
    tags = profile_tags(profile)
    ds = gdal.Open(str(path), gdal.GA_Update)
    try:
        for key, value in tags.items():
            ds.SetMetadataItem(key, value)
    finally:
        ds = None  # flush to disk
    print(f"  colour profile: {profile['id']} -> {os.path.basename(str(path))}")
    return profile["id"]


def note_unregistered(path, sensor, product, level):
    """Say that ``path`` gets no profile (and why). An unstamped composite cannot be decoded."""
    print(f"  colour profile: none registered for ({sensor}, {product}, {level}); "
          f"{os.path.basename(str(path))} is not self-describing")
    return None


def read_stamp(path):
    """``(profile id, CIP json)`` stamped on ``path``; ``(None, None)`` if unstamped."""
    ds = gdal.Open(str(path))
    try:
        md = ds.GetMetadata()
    finally:
        ds = None
    return md.get(TAG_PROFILE), md.get(TAG_DOC)


# ---------------------------------------------------------------------------
# Log-stretch composites (the STAC/ODR Landsat and Sentinel-2 products)
# ---------------------------------------------------------------------------

def _stac_extra(asset):
    """An asset's extra fields, whether it is a pystac Asset or a plain dict."""
    extra = getattr(asset, "extra_fields", None)
    return extra if extra is not None else asset


def _band_metadata(items, asset_name):
    """``(eo band, raster band)`` of ``asset_name``, which must agree across ``items``.

    scale and offset are published PER ITEM (a Sentinel-2 baseline-03.00 item has
    offset 0, the same tile reprocessed to 05.00 has -0.1). A mosaic of items that
    disagree has no single decode, so that is an error, not a guess.
    """
    found = []
    for item in items:
        extra = _stac_extra(item.assets[asset_name])
        eo = (extra.get("eo:bands") or [{}])[0]
        raster = (extra.get("raster:bands") or [{}])[0]
        found.append((eo, raster))

    for key in ("scale", "offset"):
        values = {r.get(key) for _, r in found}
        if len(values) != 1:
            raise ValueError(
                f"asset {asset_name!r}: {key} differs across the items of this product "
                f"({sorted(values, key=str)}), so one profile cannot describe it"
            )
    return found[0]


def log_composite_profile(*, profile_id, title, code, assets, items, log_range,
                          gsd=None, dn_convention, cloud_mask=False):
    """The CIP of a 3-band composite rendered as the ODR pipelines render it.

    Per channel: raw stored DN -> ``255*(ln DN - ln lo)/(ln hi - ln lo)`` in float32
    -> truncated to uint8 -> floored at 1 for an observed pixel, so 0 is reserved for
    fill. The published COG is RGBA: alpha is 0 only where ALL THREE bands are fill
    (DN 0), and with a cloud mask cloud pixels are painted opaque gray.

    One known difference from the renderer: for a pixel where only SOME bands are
    fill, the renderer writes 0 in the fill channel and this recipe's floor makes it
    1. That needs a band footprint that differs from the others, which does not
    happen at native resolution.

    Parameters
    ----------
    assets : list of str
        STAC asset names, in output R, G, B order.
    items : list of pystac.Item
        The items rendered into this file (a mosaic has several).
    log_range : (float, float)
        The renderer's own low/high DN thresholds.
    """
    lo, hi = log_range

    inputs = []
    for name in assets:
        eo, raster = _band_metadata(items, name)
        inputs.append({
            "name": name,
            "asset": name,
            "common_name": eo.get("common_name"),
            "center_wavelength": eo.get("center_wavelength"),
            "quantity": "surface_reflectance",
            "units": "1",
            "processing_level": "BOA",
            "scale": raster.get("scale"),
            "offset": raster.get("offset"),
            "dn_convention": dn_convention,
            "nodata": 0,
            "native_gsd": gsd,
            "dtype": raster.get("data_type", "uint16"),
        })

    valid = "valid pixel"
    if cloud_mask:
        valid += ("; in this cloud-masked product opaque gray (128,128,128) is cloud, cloud "
                  "shadow or thin cirrus, which cannot be told from a valid gray")

    return {
        "cip_version": CIP_VERSION,
        "id": profile_id,
        "title": title,
        "product_type": "composite",
        "provenance": {
            "code": code,
            "ref": "disasters-product-algorithms",
            "status": "derived",
            "notes": [
                "Built from the renderer's own constants and the items' raster:bands, not copied "
                "from a recipe file. The stretch is calibrated in RAW stored DN, so its meaning in "
                "reflectance depends on the item's offset, which is recorded in inputs[].offset.",
                "Overviews resample the rendered colours; see the COG's OVERVIEW_RESAMPLING tag. "
                "Decoding is exact at full resolution only.",
            ],
        },
        "inputs": inputs,
        "input_domain": "dn",
        "expression": None,
        "channels": list(assets),
        "compute_dtype": "float32",
        "chain": [
            {"op": "log_stretch", "lo": lo, "hi": hi, "out_max": 255,
             "note": "255*(ln DN - ln lo)/(ln hi - ln lo) in float32; DN <= 0 -> 0"},
            {"op": "quantize", "mode": "floor", "lo": 0, "hi": 255,
             "note": "nan_to_num, clip(0, 255), uint8 truncation"},
            {"op": "clip", "lo": 1, "hi": 255,
             "note": "observed pixels are floored at 1: 0 only ever means fill"},
        ],
        "scene_adaptive": False,
        "resolved": {},
        "alpha": {
            "semantics": "nodata_mask",
            "mask_combine": "all",
            "nodata_rgb": [0, 0, 0],
            "table": {
                "0": "no data: DN 0 in all three bands (off-swath fill)",
                "255": valid,
            },
        },
        "encoding": {
            "format": "gtiff",
            "lossless": True,
            "dtype": "uint8",
            "notes": "4-band RGBA uint8 (finalize_composite_rgba), then COG",
        },
    }


def stamp_log_composite(path, **profile_args):
    """Build the log-composite profile and stamp it onto ``path``; return its id or None.

    A set of items whose scale/offset disagree is reported, not stamped: the product
    still publishes, and the missing profile is visible in the log.
    """
    try:
        profile = log_composite_profile(**profile_args)
    except ValueError as err:
        print(f"  colour profile: {os.path.basename(str(path))} not stamped: {err}")
        return None
    return stamp_profile(path, profile)
