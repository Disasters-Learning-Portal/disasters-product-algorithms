# Color Interpretation Profiles (draft)

**Status: draft.** Scope is the STAC/ODR pipelines (`process_landsat_odr`, `process_sentinel2_odr`) plus Satellogic true color.
The legacy `process_landsat89` / `process_sentinel2` (`.SAFE`) pipelines are being deprecated and are deliberately not covered.

## Why

An 8-bit RGB composite means nothing on its own. A pixel's colour is the preimage of the recipe that made it (bands,
stretch, quantization, alpha). A **Color Interpretation Profile (CIP)** is that recipe as a small JSON document, so a colour
can be decoded back to a reflectance interval. The specification, the decoder and the experiments are in
`kyle-lesinger/color-interpretation-profile` (private); this repository builds the recipes our renderers implement and
writes them onto the products. Module: `src/shared_utils/color_profile.py`.

## What a COG carries

Three GeoTIFF dataset tags, written onto the intermediate GeoTIFF. `convert_to_cog` carries source-dataset tags through on
both engine paths (`gdalwarp` + `rio cogeo`, and in-process `cog_translate`), so the engine is untouched and it works with
or without `--metadata-json`.

| Tag | Value |
|---|---|
| `CIP_PROFILE` | profile id, e.g. `sentinel2_odr_true_color` |
| `CIP_VERSION` | schema version, `0.1` |
| `CIP` | the full profile as compact JSON |

**Stamp after the last step that rewrites the file.** `finalize_composite_rgba` and the merge write new files, which drop
dataset tags; `convert_to_cog` is what carries them to the COG. Both ODR CLIs stamp in one loop between the two
(`tests/unit/test_color_profile.py::TestCallSites` pins the order).

## Coverage

| Product | Profile | How it is made |
|---|---|---|
| Landsat ODR `true_color`, `color_infrared`, `swir`, `natural_color` | `landsat_odr_<product>` | built in code |
| Sentinel-2 ODR L2A, the same four | `sentinel2_odr_<product>` | built in code |
| Satellogic L1D `truecolor` | `satellogic_tc_p2p98_g22` | shipped JSON + this scene's resolved values |

An ODR profile is built by `color_profile.log_composite_profile` from (a) the renderer's own stretch constants
(`COMPOSITE_LOG_LOW`/`HIGH`, which the stretch itself reads, so they cannot drift) and (b) each STAC item's `eo:bands` and
`raster:bands`. The chain is: raw DN, then a float32 log stretch, then truncation to uint8, then a floor at 1 for observed
pixels (0 means fill). Alpha is 0 only where all three bands are fill. Mosaics are described the same way as scenes.

**`scale`/`offset` are per item, not per collection.** A Sentinel-2 baseline-03.00 item has offset 0; the same tile
reprocessed to 05.00 has -0.1. The profile records the item's own values, and a mosaic whose items disagree is **not
stamped** (a printed note), because one profile could not decode it.

### Not covered

- **Sentinel-2 Level-1C composites.** They subtract a per-scene Rayleigh term (`get_rayleigh_correction`) that is not
  recorded, so a profile would not be decodable. A printed note, no profile.
- **Satellogic L1B and `colorir`; SkySat.** No recipe.
- **Indices, water extent, cloud masks.** Not rendered colour for the composites' purpose; no profile needed.

### Known difference from the renderer

For a pixel where only *some* bands are fill, the renderer writes 0 in the fill channel; the profile's floor-at-1 makes it
1. It needs bands whose footprints differ, which does not happen at native resolution. In the check below it was the only
mismatch.

### `--cloud-mask`

Cloud pixels are painted opaque gray (128,128,128) and cannot be told from a valid gray. The profile of a cloud-masked run says
so in `alpha.table["255"]`, which is what a decoder reports for an opaque pixel.

### Scene-adaptive profiles (Satellogic)

A percentile stretch is computed per scene and used to be discarded, so the recipe alone cannot be decoded. `profile_tags`
**refuses** a scene-adaptive profile without `resolved` values. Satellogic's `genTrueColor` now records the percentile bounds
it used, the scene's own radiometric scale factor and `--gamma`.

## Overviews

Decoding is exact at full resolution. The COG's overviews are built by resampling the *rendered* colours, which can produce
colours the recipe cannot emit; the engine already records how in the `OVERVIEW_RESAMPLING` tag. The `--merge` path can also
reproject a tile into the dominant CRS (`merge_products`), which resamples colours in the same way.

## Collection level (STAC) - not done

The tags make each item self-describing. For STAC the same profile belongs on the collection once (`item_assets` or a render
entry), so a catalog and a legend can be built from it. The ODR profiles are built per run from the items, so a collection
entry would be built the same way from a representative item. Open decisions: which field carries it, and whether the tag or
the collection is authoritative when they differ.

## Verification done for this draft

The real `generate_composite` + `finalize_composite_rgba` (Landsat ODR and Sentinel-2 ODR) were run on a synthetic scene with
fill, partial fill, DN 1, dark and bright pixels; the stamped profile validated against the CIP schema and its forward
render (research repository) matched the product on every pixel and the alpha, except the 16 partial-fill pixels above.
The same check for Satellogic at gamma 2.2 / 1.8 / 1.0 and scale 1e-4 / 2e-4 matched with 0 DN difference. These checks use the
research repository's decoder, which this repository does not carry, so they are not part of the test suite.
