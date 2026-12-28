"""
process_sentinel2_odr.py

Command-line interface for processing Sentinel-2 imagery sourced from a
STAC API (Earth Search) rather than from downloaded Copernicus .SAFE
archives.

This script handles:
    - Sentinel-2 STAC searches
    - Algorithm selection
    - Index generation
    - Composite generation
    - Water-extent generation
    - Cloud-mask product generation
    - Tile merging (optional)
    - COG creation

It writes COGs to a local directory only. Publishing to S3 is the
caller's job (dps/_finalize.sh for DPS runs, or an operator notebook) --
this CLI never uploads.

The actual processing functions live in
sentinel2.sentinel2_odr_functions.

This module coexists with the legacy .SAFE-based `process_sentinel2`
during the STAC migration; see issue #144. The legacy pipeline is
retired only after both have been registered in DPS and compared
side-by-side on real activations.
"""

import argparse
import os
import shutil
import tempfile

from sentinel2.sentinel2_odr_functions import (
    search_sentinel2,
    get_algorithm,
    generate_index,
    generate_composite,
    generate_water_extent,
    merge_products,
    acquisition_key,
    drop_superseded_baselines,
    water_extent_merge_method,
    apply_cloud_union,
    cloud_mask_sidecar_path,
    generate_cloud_mask,
    finalize_cloud_mask,
    finalize_composite_rgba,
    stamp_composite_profile,
    CLOUD_MASK_NODATA,
    _build_output_filename,
    _nstd_variant_token,
)

from shared_utils.cog_utils import convert_to_cog
from shared_utils.landcover import pooled_water_statistics
from shared_utils.cog_metadata import load_metadata_json
from shared_utils.version import PROCESSOR_STRING


# ---------------------------------------------------------------------
# Fixed Sentinel-2 processing parameters
# ---------------------------------------------------------------------

COMPRESSION = "ZSTD"

# Matches the Sentinel-2 DPS constant (dps/sentinel2/run.sh). The
# library-wide default is 22; Sentinel-2 trades some ratio for
# throughput because a single activation fans out over many tiles.
COMPRESSION_LEVEL = 9

# Keep the native Sentinel-2 projection.
DST_CRS = None

# The algorithm catalog ships inside this package, so resolve it
# relative to this file. A hardcoded absolute path is wrong everywhere
# except one specific hub layout -- MAAP DPS clones the repo to
# /app/<repo>/, and a pip-installed copy lives in site-packages.
DEFAULT_ALGORITHM_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "algorithms-sentinel2.json",
)

# Default Sentinel-2 STAC collection.
SENTINEL2_COLLECTION_L1C = "sentinel-2-l1c"
SENTINEL2_COLLECTION_L2A = "sentinel-2-c1-l2a"

# Default STAC API.
SENTINEL2_STAC_API = (
    "https://earth-search.aws.element84.com/v1"
)

# No data setting
INDEX_NODATA = -9999
WATER_NODATA = 0
COMPOSITE_NODATA = False

# Scratch directory a run builds its products in, inside --output.
WORK_DIR_PREFIX = "_work_"


# ---------------------------------------------------------------------
# Sentinel-2 product categories
# ---------------------------------------------------------------------

WATER_EXTENT_PRODUCTS = {
    "we",
}


INDEX_PRODUCTS = {
    "ndvi",
    "ndwi",
    "mndwi",
    "nbr",
    "evi",
}

COMPOSITE_PRODUCTS = {
    "true_color",
    "natural_color",
    "color_infrared",
    "swir",
}

# The cloud / cloud-shadow / thin-cirrus mask on its own, from the L2A
# Scene Classification Layer: 1 cloud, 0 otherwise (also its nodata).
CLOUD_MASK_PRODUCTS = {
    "cloud_mask",
}


def main():

    parser = argparse.ArgumentParser(
        description="Process Sentinel-2 imagery"
    )

    # -----------------------------------------------------------------
    # Product
    # -----------------------------------------------------------------

    parser.add_argument(
        "--product",
        required=True,
        choices=[
            "ndvi",
            "ndwi",
            "mndwi",
            "nbr",
            "evi",
            "we",
            "true_color",
            "natural_color",
            "color_infrared",
            "swir",
            "cloud_mask",
        ],
        help="Sentinel-2 product to generate",
    )

    # -----------------------------------------------------------------
    # Date / spatial search
    # -----------------------------------------------------------------

    parser.add_argument(
        "--start-date",
        required=True,
        help="Search start date (YYYY-MM-DD)",
    )

    parser.add_argument(
        "--end-date",
        required=True,
        help="Search end date (YYYY-MM-DD)",
    )

    parser.add_argument(
        "--bbox",
        nargs=4,
        type=float,
        required=True,
        metavar=(
            "MIN_LON",
            "MIN_LAT",
            "MAX_LON",
            "MAX_LAT",
        ),
        help=(
            "Bounding box in the form: "
            "MIN_LON MIN_LAT MAX_LON MAX_LAT"
        ),
    )

    parser.add_argument(
        "--cloud-cover",
        type=float,
        default=50,
        help=(
            "Maximum allowed cloud cover percentage "
            "(default: 50)"
        ),
    )

    parser.add_argument(
        "--cloud-mask",
        action="store_true",
        help=(
            "Mask cloud, cloud-shadow, and thin-cirrus pixels using the "
            "Sentinel-2 L2A Scene Classification Layer (SCL). Only valid "
            "with --level 2; L1C has no SCL asset."
        ),
    )

    parser.add_argument(
        "--merge",
        action="store_true",
        help=(
            "Mosaic the matched Sentinel-2 tiles into one product per "
            "acquisition (satellite pass; normally one per date) instead "
            "of writing one file per tile. Passes are never mixed."
        ),
    )

    # -----------------------------------------------------------------
    # STAC configuration
    # -----------------------------------------------------------------

    parser.add_argument(
        "--stac-api",
        default=SENTINEL2_STAC_API,
        help=(
            "STAC API endpoint "
            "(default: Earth Search)"
        ),
    )

    parser.add_argument(
        "--level",
        required=True,
        choices=["1", "2"],
        help=(
            "Sentinel-2 processing level: "
            "1 = Level-1C, 2 = Level-2A"
        ),
    )

    # -----------------------------------------------------------------
    # Algorithm configuration
    # -----------------------------------------------------------------

    parser.add_argument(
        "--algorithm-file",
        default=DEFAULT_ALGORITHM_FILE,
        help=(
            "Path to Sentinel-2 algorithm JSON file "
            "(default: the algorithms-sentinel2.json shipped in this "
            "package)"
        ),
    )

    # -----------------------------------------------------------------
    # Water extent
    # -----------------------------------------------------------------

    parser.add_argument(
        "--we-nstd",
        nargs="*",
        type=float,
        default=[1.0],
        help=(
            "Water-extent NIR threshold(s), in standard deviations above "
            "the mean NIR of the permanent-water reference sample "
            "(default: 1). More standard deviations = higher NIR "
            "threshold = more pixels classified as water. One product is "
            "written per value; the filename carries an NSTD_<value> "
            "token. Only used by --product we."
        ),
    )

    # -----------------------------------------------------------------
    # Local output
    # -----------------------------------------------------------------

    parser.add_argument(
        "--output",
        default="/tmp/s3_temp",
        help=(
            "Local directory the finished COGs are written to "
            "(default: /tmp/s3_temp). Intermediates are built in a "
            "scratch subdirectory and removed; the water-extent "
            "land-cover cache is kept in water_extent_reference/."
        ),
    )

    # -----------------------------------------------------------------
    # Metadata
    # -----------------------------------------------------------------

    parser.add_argument(
        "--metadata-json",
        type=str,
        default=None,
        help=(
            "Path to a JSON file containing activation-event "
            "metadata to embed as GeoTIFF tags on the output COG."
        ),
    )

    args = parser.parse_args()

    if args.level == "1":
        collection_id = SENTINEL2_COLLECTION_L1C
    
    elif args.level == "2":
        collection_id = SENTINEL2_COLLECTION_L2A
    
    else:
        raise ValueError(
            f"Unsupported Sentinel-2 level: {args.level}"
        )

    if args.cloud_mask and args.level == "1":
        raise ValueError(
            "--cloud-mask requires Sentinel-2 L2A (--level 2); the Scene "
            "Classification Layer (SCL) needed for cloud masking does not "
            "exist for L1C products."
        )

    if args.product == "cloud_mask" and args.level == "1":
        raise ValueError(
            "--product cloud_mask requires Sentinel-2 L2A (--level 2); the "
            "Scene Classification Layer (SCL) does not exist for L1C "
            "products."
        )

    # -----------------------------------------------------------------
    # Validate the bounding box up front.
    #
    # A transposed or degenerate bbox otherwise fails deep inside the
    # STAC search as an empty result, which reads as "no imagery for
    # this date" rather than "your bbox is wrong".
    # -----------------------------------------------------------------

    min_lon, min_lat, max_lon, max_lat = args.bbox

    if not (-180.0 <= min_lon <= 180.0 and -180.0 <= max_lon <= 180.0):
        raise ValueError(
            f"--bbox longitudes must be within [-180, 180]; got "
            f"{min_lon} and {max_lon}."
        )

    if not (-90.0 <= min_lat <= 90.0 and -90.0 <= max_lat <= 90.0):
        raise ValueError(
            f"--bbox latitudes must be within [-90, 90]; got "
            f"{min_lat} and {max_lat}."
        )

    if min_lon >= max_lon or min_lat >= max_lat:
        raise ValueError(
            f"--bbox must be MIN_LON MIN_LAT MAX_LON MAX_LAT with "
            f"min < max; got {args.bbox}. (A transposed bbox silently "
            f"returns zero scenes.)"
        )

    if args.product not in WATER_EXTENT_PRODUCTS and args.we_nstd != [1.0]:
        raise ValueError(
            "--we-nstd only applies to --product we."
        )

    if any(n <= 0 for n in args.we_nstd):
        raise ValueError(
            f"--we-nstd values must be positive; got {args.we_nstd}. "
            "The threshold is mean + nstd*std of the permanent-water NIR "
            "sample, so a non-positive value would classify less than "
            "half of known water as water."
        )

    # -----------------------------------------------------------------
    # Determine product type
    # -----------------------------------------------------------------

    if args.product in WATER_EXTENT_PRODUCTS:
        algorithm_type = "water_extent"
        nodata = WATER_NODATA
    
    elif args.product in INDEX_PRODUCTS:
        algorithm_type = "index"
        nodata = INDEX_NODATA

    elif args.product in COMPOSITE_PRODUCTS:
        algorithm_type = "composite"
        nodata = COMPOSITE_NODATA

    elif args.product in CLOUD_MASK_PRODUCTS:
        algorithm_type = "cloud_mask"
        nodata = CLOUD_MASK_NODATA

    else:
        raise ValueError(
            f"Unsupported Sentinel-2 product: {args.product}"
        )

    # -----------------------------------------------------------------
    # Load metadata
    # -----------------------------------------------------------------

    metadata = load_metadata_json(
        args.metadata_json
    )

    # The DPS job passes only ACTIVATION_EVENT and SOURCE. A value the
    # caller did set (the notebooks do) is kept.
    if metadata is not None:
        metadata.setdefault("PROCESSOR", PROCESSOR_STRING)

    # -----------------------------------------------------------------
    # Print configuration
    # -----------------------------------------------------------------

    print()
    print("=" * 70)
    print("Sentinel-2 Processing")
    print("=" * 70)

    print(f"Product:        {args.product}")
    print(f"Product type:   {algorithm_type}")
    print(f"Start date:     {args.start_date}")
    print(f"End date:       {args.end_date}")
    print(f"Bounding box:   {args.bbox}")
    print(f"Cloud cover:    {args.cloud_cover}%")
    print(f"STAC API:       {args.stac_api}")
    print(f"Processing level: {args.level}")
    print(f"STAC collection:  {collection_id}")
    print(f"Algorithm file: {args.algorithm_file}")
    print(f"Output:         {args.output}")
    print(f"NoData:         {nodata}")
    print(f"Compression:    {COMPRESSION}")
    print(f"Compression lvl: {COMPRESSION_LEVEL}")
    print(f"Cloud mask:     {args.cloud_mask}")
    print(f"Merge tiles:    {args.merge}")

    if algorithm_type == "water_extent":
        print(f"WE nstd:        {args.we_nstd}")

    print()

    # -----------------------------------------------------------------
    # Load algorithm
    # -----------------------------------------------------------------

    if algorithm_type == "cloud_mask":

        # The cloud mask is just the SCL classes; there is nothing to
        # configure, so it has no algorithm catalog entry.
        algorithm = {}

        print("Cloud-mask product: no algorithm catalog entry needed.")

    else:

        print("Loading Sentinel-2 algorithm...")

        algorithm = get_algorithm(
            algorithm_type=algorithm_type,
            algorithm_name=args.product,
            algorithm_file=args.algorithm_file,
        )

        print(
            f"Algorithm '{args.product}' loaded successfully."
        )

    # -----------------------------------------------------------------
    # Search Sentinel-2
    # -----------------------------------------------------------------

    print()
    print("Searching for Sentinel-2 imagery...")

    items = search_sentinel2(
        start_date=args.start_date,
        end_date=args.end_date,
        bbox=args.bbox,
        cloud_cover=args.cloud_cover,
        stac_api_url=args.stac_api,
        collection_id=collection_id,
    )

    if not items:
        raise FileNotFoundError(
            "No Sentinel-2 scenes found for the requested "
            "date range, bounding box, and cloud-cover threshold."
        )

    print(
        f"Found {len(items)} Sentinel-2 scene(s)."
    )

    # The same acquisition can be listed at more than one processing
    # baseline; keep the newest per tile so the copies don't overwrite
    # each other's per-tile output.
    items = drop_superseded_baselines(items)

    # Everything is built in a scratch directory inside --output, and the
    # COGs are moved out of it under their product names only once the
    # whole run has succeeded. A file in --output under a product name is
    # therefore always a finished, tagged COG -- after an exception, a
    # SIGTERM or an OOM kill alike -- which matters because the caller (a
    # notebook upload cell, a DPS job) publishes by filename. A failed
    # re-run also leaves an earlier run's COGs as they were.
    os.makedirs(args.output, exist_ok=True)
    work_dir = tempfile.mkdtemp(prefix=WORK_DIR_PREFIX, dir=args.output)

    try:
        cog_paths = _produce_cogs(
            args,
            items,
            algorithm,
            algorithm_type,
            nodata,
            metadata,
            work_dir,
        )

    finally:
        # Takes the per-tile cloud-mask sidecars with it (they live in
        # work_dir/_cloud_masks). A run that is killed outright leaves
        # this directory behind; it is safe to delete.
        shutil.rmtree(work_dir, ignore_errors=True)

    # -----------------------------------------------------------------
    # Summary
    # -----------------------------------------------------------------

    print()
    print("=" * 70)
    print("Sentinel-2 processing complete")
    print("=" * 70)

    print(
        f"Created {len(cog_paths)} COG(s)."
    )

    for cog_path in cog_paths:
        print(f"  {cog_path}")

    print()


def _produce_cogs(
    args,
    items,
    algorithm,
    algorithm_type,
    nodata,
    metadata,
    work_dir,
):
    """
    Generate one product GeoTIFF per scene, mosaic per acquisition if
    requested, convert the results to COGs, and move them into --output.
    Returns the COG paths.

    Everything is written in `work_dir` until the last COG is finished;
    see the note in main(). The one exception is the water-extent
    land-cover cache, which is large and shared between runs.
    """

    reference_dir = os.path.join(args.output, "water_extent_reference")

    # -----------------------------------------------------------------
    # Generate product GeoTIFF(s), one per scene
    # -----------------------------------------------------------------

    # Each entry is (variant, item, outfile). `variant` is a filename
    # token distinguishing several parameterisations of the same product
    # on the same scene (currently only water extent's NSTD), or None.
    # Merging groups by variant so an `--we-nstd 1 1.5` run mosaics
    # nstd=1 tiles together and nstd=1.5 tiles together, rather than
    # mixing thresholds into one raster.
    local_paths = []

    # Water extent: ONE NIR threshold per acquisition. Each tile's water
    # sample is gathered first and pooled over every tile of its satellite
    # pass, so the tiles of one pass -- the same observation -- classify
    # with the same threshold instead of seaming at their overlap
    # (shared_utils.landcover.pooled_water_statistics).
    water_stats = {}

    if algorithm_type == "water_extent":

        parts = {}

        for item in items:
            print(f"\nGathering water-threshold sample: {item.id}")
            parts.setdefault(acquisition_key(item), []).append(
                generate_water_extent(
                    item=item,
                    algorithm=algorithm,
                    algorithm_name=args.product,
                    output_dir=work_dir,
                    cloud_mask=args.cloud_mask,
                    sample_only=True,
                    reference_dir=reference_dir,
                )
            )

        for acquisition, acquisition_parts in parts.items():
            print(f"\nPooled water statistics for {acquisition}:")
            water_stats[acquisition] = pooled_water_statistics(
                acquisition_parts
            )

    for i, item in enumerate(items, start=1):

        print()
        print("=" * 70)
        print(
            f"Generating scene {i}/{len(items)}: "
            f"{item.id}"
        )
        print("=" * 70)

        if algorithm_type == "water_extent":

            produced = []

            for nstd in args.we_nstd:

                print(f"\n-- water extent at nstd={nstd}")

                produced.append(
                    (
                        _nstd_variant_token(nstd),
                        generate_water_extent(
                            item=item,
                            algorithm=algorithm,
                            algorithm_name=args.product,
                            output_dir=work_dir,
                            reference_dir=reference_dir,
                            cloud_mask=args.cloud_mask,
                            nstd=nstd,
                            water_stats=water_stats[
                                acquisition_key(item)
                            ],
                        ),
                    )
                )

        elif algorithm_type == "index":

            produced = [
                (
                    None,
                    generate_index(
                        item=item,
                        algorithm=algorithm,
                        algorithm_name=args.product,
                        output_dir=work_dir,
                        nodata=nodata,
                        cloud_mask=args.cloud_mask,
                    ),
                )
            ]

        elif algorithm_type == "cloud_mask":

            produced = [
                (
                    None,
                    generate_cloud_mask(
                        item=item,
                        output_dir=work_dir,
                    ),
                )
            ]

        else:

            produced = [
                (
                    None,
                    generate_composite(
                        item=item,
                        algorithm=algorithm,
                        algorithm_name=args.product,
                        output_dir=work_dir,
                        cloud_mask=args.cloud_mask,
                    ),
                )
            ]

        for variant, outfile in produced:

            if not outfile:
                print(
                    "No output was generated for this scene."
                )
                continue

            print(f"Product GeoTIFF created: {outfile}")

            local_paths.append((variant, item, outfile))

    if not local_paths:
        raise RuntimeError(
            "No product GeoTIFFs were generated for any scene."
        )

    # -----------------------------------------------------------------
    # Merge, if requested
    # -----------------------------------------------------------------

    if args.merge:

        # One mosaic per (acquisition, variant). Grouping by ACQUISITION
        # (datatake, i.e. one satellite pass) keeps every date in the
        # requested range as its own product: the merge is first-wins, so
        # mixing passes would stitch pre-event pixels into a post-event
        # mosaic wherever tiles overlap. Grouping by variant keeps an
        # nstd=1 tile from being merged with an nstd=1.5 tile, which would
        # produce a raster whose threshold varies by location.
        groups = {}

        for variant, item, path in local_paths:
            groups.setdefault(
                (acquisition_key(item), variant), []
            ).append((item, path))

        files_to_cog = []
        items_of = {}

        for (acquisition, variant), group in sorted(
            groups.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")
        ):

            print()
            print("=" * 70)
            print(
                f"Merging {len(group)} tile(s) from {acquisition}"
                + (f" [{variant}]" if variant else "")
            )
            print("=" * 70)

            # Sort by item id for a deterministic merge order and a
            # deterministic choice of "first" item for the merged
            # filename. Within one acquisition, overlapping tiles are the
            # same observation, so the order does not change the science.
            items_sorted, paths_sorted = zip(
                *sorted(group, key=lambda pair: pair[0].id)
            )

            merged_name = _build_output_filename(
                items_sorted[0],
                args.product,
                masked=args.cloud_mask and algorithm_type != "cloud_mask",
                merged=True,
                variant=variant,
            )
            merged_path = os.path.join(work_dir, merged_name)

            # Water extent: cloud in ANY tile wins over a valid class.
            # Cloud mask: "max", so cloud in any tile survives.
            # Everything else: first valid pixel.
            if algorithm_type == "water_extent":
                merge_method = water_extent_merge_method
            elif algorithm_type == "cloud_mask":
                merge_method = "max"
            else:
                merge_method = "first"

            merge_products(
                list(paths_sorted),
                merged_path,
                method=merge_method,
            )

            if args.cloud_mask and algorithm_type == "index":
                apply_cloud_union(
                    merged_path,
                    [cloud_mask_sidecar_path(p) for p in paths_sorted],
                )

            elif algorithm_type == "composite":
                finalize_composite_rgba(
                    merged_path,
                    (
                        [cloud_mask_sidecar_path(p) for p in paths_sorted]
                        if args.cloud_mask
                        else None
                    ),
                )

            print(f"Merged product created: {merged_path}")

            # Remove the pre-merge per-tile GeoTIFFs now that the
            # mosaic exists; only the merged file proceeds to COG
            # conversion.
            for path in paths_sorted:
                if path != merged_path and os.path.exists(path):
                    os.remove(path)

            files_to_cog.append(merged_path)
            items_of[merged_path] = list(items_sorted)

    else:
        files_to_cog = [path for _, _, path in local_paths]
        items_of = {path: [item] for _, item, path in local_paths}

        if algorithm_type == "composite":
            for path in files_to_cog:
                finalize_composite_rgba(
                    path,
                    (
                        [cloud_mask_sidecar_path(path)]
                        if args.cloud_mask
                        else None
                    ),
                )

    # Cloud-mask product: attach the gray / transparent colour table.
    if algorithm_type == "cloud_mask":
        for path in files_to_cog:
            finalize_cloud_mask(path)

    # Record how each composite was rendered. After the last step that
    # rewrites the file (RGBA conversion, merge), before the COG conversion,
    # which carries the tags through.
    if algorithm_type == "composite":
        for outfile in files_to_cog:
            stamp_composite_profile(
                outfile, items_of[outfile], algorithm, args.product, args.cloud_mask
            )

    # -----------------------------------------------------------------
    # Convert to COG(s)
    # -----------------------------------------------------------------

    finished = []

    for outfile in files_to_cog:

        print("\nConverting to COG...")

        cog_path = convert_to_cog(
            outfile,
            nodata=nodata,
            dst_crs=DST_CRS,
            compression=COMPRESSION,
            compression_level=COMPRESSION_LEVEL,
            metadata=metadata,
        )

        if not cog_path:
            raise RuntimeError(
                f"COG conversion failed for {outfile}"
            )

        print(f"COG created: {os.path.basename(cog_path)}")

        finished.append(cog_path)

    # Every COG of this run exists: hand them over under their names.
    cog_paths = []

    for cog_path in finished:
        final_path = os.path.join(args.output, os.path.basename(cog_path))
        os.replace(cog_path, final_path)
        cog_paths.append(final_path)

    return cog_paths


if __name__ == "__main__":
    main()