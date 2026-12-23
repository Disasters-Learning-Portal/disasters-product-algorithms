"""Color Interpretation Profiles (CIP) for the rendered composites we publish.

An 8-bit RGB composite has no intrinsic meaning: a pixel's colour is only
interpretable through the rendering recipe that produced it (bands, DN ->
reflectance, stretch, gamma, brightness, alpha). A CIP is that recipe as a small
JSON document, so any colour can be decoded back to a physical interval.
Specification, experiments and the decoder live in the research repository
``kyle-lesinger/color-interpretation-profile``; this module only *carries* the
recipes our renderers implement and stamps them onto the products.

The profile is written onto the GeoTIFF **by the function that renders it**, as
three dataset tags, so it travels with the pixels:

``CIP_PROFILE``  the profile id (``landsat_tc``)
``CIP_VERSION``  the schema version (``0.1``)
``CIP``          the full profile as compact JSON, including any per-scene
                 ``resolved`` parameters

``convert_to_cog`` carries source-dataset tags through on both of its engine
paths, so stamping the intermediate GeoTIFF is enough -- no CLI call site and
no engine branch needs to know about it.

Scene-adaptive recipes (a percentile stretch, a contrast step around the scene's
mean luma) cannot be decoded from the recipe alone: the stretch bounds are
computed per scene and used to be thrown away. Such a profile is refused unless
the renderer supplies those values in ``resolved`` -- an un-decodable profile
that *looks* complete is worse than none.
"""

import copy
import glob
import json
import os
from functools import lru_cache
from pathlib import Path

from osgeo import gdal

gdal.UseExceptions()

PROFILE_DIR = Path(__file__).resolve().parent / "color_profiles"

#: Schema version the shipped profiles are written against.
CIP_VERSION = "0.1"

TAG_PROFILE = "CIP_PROFILE"
TAG_VERSION = "CIP_VERSION"
TAG_DOC = "CIP"

#: ``(sensor, product token, processing level) -> profile id``. Keys use the same
#: sensor/product spelling as ``product_paths.PRODUCT_DIRS`` and the level token
#: each pipeline already carries (Landsat MTL level ``'2'``, Sentinel-2
#: ``'MSIL2A'``, Satellogic ``'L1D'``). The level is part of the key because the
#: recipe is only true for the level it was derived from: Landsat Level-1 divides
#: by cos(sun zenith), Sentinel-2 L1C adds a Rayleigh correction, Satellogic L1B
#: adds a sun-angle step. A product at a level with no entry gets NO profile (a
#: printed note), never a near-miss one.
PROFILE_FOR = {
    ("landsat", "trueColor", "2"): "landsat_tc",
    ("sentinel2", "trueColor", "MSIL2A"): "s2safe_tc_k3",
    ("sentinel2", "naturalColor", "MSIL2A"): "s2safe_natural_k2",
    ("satellogic", "truecolor", "L1D"): "satellogic_tc_p2p98_g22",
}

#: Shipped profiles that are NOT stamped yet, and what is missing. Each is
#: scene-adaptive: its recipe is only decodable with a per-scene value the
#: renderer does not record today.
NOT_YET_STAMPED = {
    "landsat_cir": "Contrast step around the scene's mean luma (resolved.luma_mean) is not recorded.",
    "landsat_natural": "Contrast step around the scene's mean luma (resolved.luma_mean) is not recorded.",
    "s2safe_tc_k3p5": "Sentinel-2 L1C: the per-band Rayleigh term (resolved.rayleigh) is not recorded.",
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
    """The profile for ``(sensor, product, level)``, or None if none is registered."""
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


def stamp(path, sensor, product, level):
    """Stamp the registered fixed-recipe profile onto ``path``; return its id or None.

    A combination with no registered profile is reported, not skipped silently:
    an unstamped composite is a product whose colours cannot be decoded.
    """
    profile = profile_for(sensor, product, level)
    if profile is None:
        return note_unregistered(path, sensor, product, level)
    return stamp_profile(path, profile)


def note_unregistered(path, sensor, product, level):
    """Say that ``path`` gets no profile (and why), for a caller that builds its own."""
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


def stamp_merged(merged_path, directory):
    """Give a merged mosaic the profile its input scenes carry, when that is sound.

    A mosaic is a new file, so it loses its inputs' tags. It inherits one only if
    EVERY input carries the same profile -- a partly stamped or mixed set (say
    Level-1 and Level-2 scenes of one date) gets none -- and the profile is not
    scene-adaptive, whose per-scene parameters cannot describe several scenes.
    Silent when no input is stamped (indices, masks), so callers need no filter.
    """
    scenes = [p for p in sorted(glob.glob(os.path.join(directory, "*.tif")))
              if "merged" not in os.path.basename(p)]
    stamps = {read_stamp(p) for p in scenes}
    if not scenes or stamps == {(None, None)}:
        return None
    if len(stamps) != 1 or (None, None) in stamps:
        print(f"  colour profile: input scenes of {os.path.basename(str(merged_path))} do not all "
              "carry the same profile; the mosaic is not stamped")
        return None
    pid, doc = next(iter(stamps))
    profile = json.loads(doc)
    if profile.get("scene_adaptive") and len(scenes) > 1:
        print(f"  colour profile: {pid} is scene-adaptive and {os.path.basename(str(merged_path))} "
              f"mosaics {len(scenes)} scenes; the mosaic is not stamped")
        return None
    return stamp_profile(merged_path, profile)
