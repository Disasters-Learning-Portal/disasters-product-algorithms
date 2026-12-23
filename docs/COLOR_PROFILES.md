# Color Interpretation Profiles (draft)

**Status: draft.** The first slice of carrying a rendering recipe with every composite we publish. Coverage is
deliberately partial; the table below says exactly what is and is not covered.

## Why

An 8-bit RGB composite means nothing on its own. A pixel's colour is the preimage of the recipe that made it (bands,
DN to reflectance, stretch, gamma, brightness, alpha). A **Color Interpretation Profile (CIP)** is that recipe as a small
JSON document, so a colour can be decoded back to a reflectance interval. The specification, the decoder and the
experiments are in `kyle-lesinger/color-interpretation-profile` (private); this repository only carries the recipes our
renderers implement and writes them onto the products. Module: `src/shared_utils/color_profile.py`; profiles:
`src/shared_utils/color_profiles/*.json`, copied verbatim from that repository's `recipes/` (source commit `6df4f24`;
each profile records the production commit it was verified against).

## What a COG carries

Three GeoTIFF dataset tags, written **by the function that renders the composite** onto the intermediate GeoTIFF.
`convert_to_cog` carries source-dataset tags through on both engine paths (`gdalwarp` + `rio cogeo`, and in-process
`cog_translate`), so no CLI call site and no engine branch knows about it, and it works with or without `--metadata-json`.

| Tag | Value |
|---|---|
| `CIP_PROFILE` | profile id, e.g. `landsat_tc` |
| `CIP_VERSION` | schema version, `0.1` |
| `CIP` | the full profile as compact JSON, including per-scene `resolved` values |

## Coverage

`PROFILE_FOR` in `color_profile.py` keys on `(sensor, product, level)`. The level is part of the key because a recipe is
only true for the level it was derived from; a product at any other level gets **no profile and a printed note**, never
a near-miss.

| Product | Level | Profile | Stamped |
|---|---|---|---|
| Landsat `trueColor` (`process_landsat89`) | L2 | `landsat_tc` | yes, scenes and mosaics |
| Sentinel-2 `.SAFE` `trueColor` | L2A | `s2safe_tc_k3` | yes, scenes and mosaics |
| Sentinel-2 `.SAFE` `naturalColor` | L2A | `s2safe_natural_k2` | yes, scenes and mosaics |
| Satellogic `truecolor` | L1D | `satellogic_tc_p2p98_g22` | yes, with this scene's percentile bounds, radiometric scale factor and `--gamma` |
| Landsat `naturalColor`, `colorInfrared` | L2 | `landsat_cir`, `landsat_natural` | **no** - contrast around the scene's mean luma is not recorded (`resolved.luma_mean`) |
| Sentinel-2 `.SAFE` `trueColor` | L1C | `s2safe_tc_k3p5` | **no** - per-band Rayleigh term is not recorded (`resolved.rayleigh`) |

Not covered at all: **the STAC/ODR pipelines (`process_sentinel2_odr`, `process_landsat_odr`), which are the operators'
current default.** Their composites changed after the profiles were verified (RGBA output, 0 reserved for fill, stretch
floored at 1), so the research repository's `s2odr_log` profile is stale and is deliberately not shipped; the Landsat ODR
composites have no profile yet. Also not covered: SkySat, Satellogic `colorir`, L1/L1B/L1C levels, indices and masks
(not rendered colour, so no recipe is needed).

### Scene-adaptive profiles

A percentile stretch or a contrast step around the scene's mean luma is computed per scene, and used to be discarded, so
the recipe alone cannot be decoded. `profile_tags` therefore **refuses** a scene-adaptive profile without `resolved`
values; a profile that looks complete but cannot be decoded is worse than none. A mosaic never inherits a scene-adaptive
profile (one scene's bounds do not describe several), and a mosaic whose inputs do not all carry the same profile gets
none.

## Overviews

Decoding is exact at full resolution. The COG's overviews are built by resampling the *rendered* colours, which can
produce colours the recipe cannot emit; the engine already records how in the `OVERVIEW_RESAMPLING` tag.

## Collection level (STAC) - not done

The tags make each item self-describing. For STAC the same profile belongs on the collection (`item_assets` or a render
entry) once, so a catalog and a legend can be built from it. `PROFILE_FOR` is already the per-product table that would
feed that. Open decisions: which field carries it (the render extension has no place for these fields yet), and whether
the tag or the collection is authoritative when they differ.

## Adding a profile

1. Add `<id>.json` (`id` must equal the file name) and a `PROFILE_FOR` entry, or an entry in `NOT_YET_STAMPED` saying
   what is missing; `tests/unit/test_color_profile.py` fails on a profile that is neither.
2. Call `color_profile.stamp(path, sensor, product, level)` right after the function that writes the composite. If the
   recipe is scene-adaptive, build the profile with the scene's values instead (see `satellogic_v2._stamp_true_color`).
3. Prove fidelity in the research repository (0-DN parity against this code) - this repository does not carry the decoder.

## Verification done for this draft

For Satellogic, the real `genTrueColor` was run on a synthetic scene at three gamma/scale settings (2.2, 1.8, 1.0); the
stamped profile validated against the CIP schema and its forward render matched the product with a maximum difference of
0 DN, alpha included. The fixed-recipe profiles are covered by the research repository's parity tests against the
production code at commit `1ed8a93`; the Landsat and Sentinel-2 `.SAFE` sources have not changed since.
