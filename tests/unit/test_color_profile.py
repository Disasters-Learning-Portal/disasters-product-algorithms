"""Colour Interpretation Profiles: the registry, the stamping, the ODR composites and the wiring.

A profile is only worth carrying if it (a) is the recipe the renderer really
implements, (b) survives to the published COG, and (c) cannot be stamped
half-complete. Fidelity to the renderer's pixels is proved against the research
repository's forward model (see docs/COLOR_PROFILES.md); these tests pin what this
repository owns: the registry, the tags, the constants the ODR profiles read, the
per-scene parameters and the call sites.
"""

import ast
import datetime as dt
import json
import pathlib

import numpy as np
import pytest

pytest.importorskip("osgeo")
rasterio = pytest.importorskip("rasterio")

from osgeo import gdal, osr  # noqa: E402

from shared_utils import color_profile as cp  # noqa: E402
from shared_utils.product_paths import PRODUCT_DIRS  # noqa: E402

SRC = pathlib.Path(__file__).resolve().parents[2] / "src"
SHIPPED = sorted(p.stem for p in cp.PROFILE_DIR.glob("*.json"))


def _geotiff(path, bands=4):
    """Small RGBA GeoTIFF standing in for a rendered composite."""
    ds = gdal.GetDriverByName("GTiff").Create(str(path), 600, 600, bands, gdal.GDT_Byte)
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(32617)
    ds.SetProjection(srs.ExportToWkt())
    ds.SetGeoTransform((500000.0, 30.0, 0.0, 3000000.0, 0.0, -30.0))
    rng = np.random.default_rng(7)
    for b in range(1, 4):
        ds.GetRasterBand(b).WriteArray(rng.integers(1, 255, (600, 600)).astype("uint8"))
    if bands == 4:
        ds.GetRasterBand(4).WriteArray(np.full((600, 600), 255, "uint8"))
        ds.GetRasterBand(4).SetColorInterpretation(gdal.GCI_AlphaBand)
    ds = None
    return str(path)


class TestShippedProfiles:

    @pytest.mark.parametrize("pid", SHIPPED)
    def test_profile_is_well_formed(self, pid):
        doc = json.loads((cp.PROFILE_DIR / f"{pid}.json").read_text())
        assert doc["id"] == pid, "the id is how a COG's CIP_PROFILE tag finds its file"
        assert doc["cip_version"] == cp.CIP_VERSION
        for key in ("product_type", "inputs", "channels", "chain", "alpha"):
            assert key in doc, f"{pid} lacks {key}"

    def test_files_are_shipped_as_package_data(self):
        text = (pathlib.Path(cp.__file__).resolve().parents[2] / "pyproject.toml").read_text()
        assert 'shared_utils = ["color_profiles/*.json"]' in text, (
            "an installed copy has no .git and no source tree: without this entry the "
            "profiles are absent on the hub and in the DPS image"
        )

    def test_registry_and_directory_agree(self):
        assert sorted(cp.PROFILE_FOR.values()) == SHIPPED, (
            "a shipped profile nothing stamps is dead data; a registry entry without a file fails at run time"
        )

    def test_registry_names_real_products(self):
        for sensor, product, _level in cp.PROFILE_FOR:
            assert (sensor, product) in PRODUCT_DIRS, (
                f"({sensor}, {product}) is not a product in product_paths.PRODUCT_DIRS"
            )

    def test_load_returns_a_private_copy(self):
        pid = SHIPPED[0]
        a = cp.load_profile(pid)
        a["chain"].clear()
        assert cp.load_profile(pid)["chain"], "mutating a loaded profile leaked into the cache"


class TestTags:

    def _resolved(self):
        profile = cp.load_profile("satellogic_tc_p2p98_g22")
        profile["resolved"] = {"percentiles": [[0.1, 0.4]] * 3}
        return profile

    def test_tags_carry_id_version_and_full_document(self):
        profile = self._resolved()
        tags = cp.profile_tags(profile)
        assert tags["CIP_PROFILE"] == profile["id"]
        assert tags["CIP_VERSION"] == cp.CIP_VERSION
        assert json.loads(tags["CIP"]) == profile

    def test_scene_adaptive_profile_without_resolved_values_is_refused(self):
        profile = cp.load_profile("satellogic_tc_p2p98_g22")
        assert profile["scene_adaptive"] and not profile["resolved"]
        with pytest.raises(ValueError, match="scene-adaptive"):
            cp.profile_tags(profile)


class TestStamp:

    @pytest.mark.parametrize("with_metadata", [False, True], ids=["gdalwarp+rio", "cog_translate"])
    def test_stamp_survives_convert_to_cog(self, tmp_path, with_metadata):
        """Both engine paths of convert_to_cog carry source tags, so stamping the intermediate suffices."""
        from shared_utils.cog_utils import convert_to_cog

        profile = TestTags()._resolved()
        tif = _geotiff(tmp_path / "tc.tif")
        assert cp.stamp_profile(tif, profile) == profile["id"]
        cog = convert_to_cog(
            tif, nodata=False, dst_crs=None, compression="ZSTD", compression_level=9,
            metadata={"ACTIVATION_EVENT": "202601_Flood_TX"} if with_metadata else None,
        )
        with rasterio.open(cog) as src:
            tags = src.tags()
        assert tags["CIP_PROFILE"] == profile["id"]
        assert json.loads(tags["CIP"]) == profile

    def test_unregistered_level_is_reported_not_stamped(self, tmp_path, capsys):
        tif = _geotiff(tmp_path / "tc.tif")
        assert cp.profile_for("satellogic", "truecolor", "L1B") is None
        assert cp.note_unregistered(tif, "satellogic", "truecolor", "L1B") is None
        assert cp.read_stamp(tif) == (None, None)
        assert "none registered" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# STAC/ODR composites
# ---------------------------------------------------------------------------

class Asset:
    """A pystac-style asset: the fields live in `extra_fields`."""

    def __init__(self, scale, offset, wavelength=0.6, name="band"):
        self.extra_fields = {
            "eo:bands": [{"common_name": name, "center_wavelength": wavelength}],
            "raster:bands": [{"scale": scale, "offset": offset, "nodata": 0, "data_type": "uint16"}],
        }


class Item:
    def __init__(self, item_id, assets):
        self.id = item_id
        self.assets = assets
        self.properties = {}
        self.datetime = dt.datetime(2025, 8, 13, tzinfo=dt.timezone.utc)


def s2_item(offset=-0.1, item_id="S2C_T15TVG_20250813T170704_L2A"):
    names = ("red", "green", "blue")
    return Item(item_id, {n: Asset(0.0001, offset, name=n) for n in names})


def landsat_item():
    names = ("red", "green", "blue")
    return Item("LC09_L2SP_022040_20240919_02_T1",
                {n: Asset(2.75e-05, -0.2, name=n) for n in names})


@pytest.fixture
def s2():
    pytest.importorskip("pystac_client")
    from sentinel2 import sentinel2_odr_functions as odr
    return odr, odr.get_algorithm(
        "composite", "true_color", str(SRC / "sentinel2" / "algorithms-sentinel2.json"))


@pytest.fixture
def landsat():
    pytest.importorskip("pystac_client")
    from landsat import landsat_odr_functions as odr
    return odr, odr.get_algorithm("composite", "true_color", odr.DEFAULT_ALGORITHM_FILE)


def _stamped(tmp_path, odr, algorithm, items, cloud_mask=False, name="algo"):
    tif = _geotiff(tmp_path / f"{name}.tif")
    pid = odr.stamp_composite_profile(tif, items, algorithm, "true_color", cloud_mask)
    return pid, cp.read_stamp(tif)[1]


class TestOdrComposites:

    def test_sentinel2_profile_reads_the_renderers_own_constants(self, tmp_path, s2):
        odr, algorithm = s2
        pid, doc = _stamped(tmp_path, odr, algorithm, [s2_item()])
        profile = json.loads(doc)
        assert pid == profile["id"] == "sentinel2_odr_true_color"
        (stretch,) = [op for op in profile["chain"] if op["op"] == "log_stretch"]
        assert (stretch["lo"], stretch["hi"]) == (odr.COMPOSITE_LOG_LOW, odr.COMPOSITE_LOG_HIGH)
        assert profile["channels"] == algorithm["assets"], "output R, G, B order is the catalog's"

    def test_landsat_profile_reads_the_renderers_own_constants(self, tmp_path, landsat):
        odr, algorithm = landsat
        pid, doc = _stamped(tmp_path, odr, algorithm, [landsat_item()])
        profile = json.loads(doc)
        assert pid == profile["id"] == "landsat_odr_true_color"
        (stretch,) = [op for op in profile["chain"] if op["op"] == "log_stretch"]
        assert (stretch["lo"], stretch["hi"]) == (odr.COMPOSITE_LOG_LOW, odr.COMPOSITE_LOG_HIGH)
        assert {(i["scale"], i["offset"]) for i in profile["inputs"]} == {(2.75e-05, -0.2)}

    def test_every_catalog_composite_gets_its_own_channels(self, tmp_path, s2):
        """true_color, color_infrared, swir and natural_color differ only in which assets they read."""
        odr, _ = s2
        for product in ("true_color", "color_infrared", "swir", "natural_color"):
            algorithm = odr.get_algorithm("composite", product, str(SRC / "sentinel2" / "algorithms-sentinel2.json"))
            item = Item("S2C_T15TVG_20250813T170704_L2A",
                        {a: Asset(0.0001, -0.1, name=a) for a in algorithm["assets"]})
            tif = _geotiff(tmp_path / f"{product}.tif")
            odr.stamp_composite_profile(tif, [item], algorithm, product)
            profile = json.loads(cp.read_stamp(tif)[1])
            assert profile["channels"] == algorithm["assets"]
            assert profile["id"] == f"sentinel2_odr_{product}"

    def test_offset_is_the_items_not_a_constant(self, tmp_path, s2):
        """Processing baseline 03.00 publishes offset 0, 05.00 publishes -0.1: reading the wrong one
        biases every decoded reflectance by 0.1."""
        odr, algorithm = s2
        _, doc = _stamped(tmp_path, odr, algorithm, [s2_item(offset=0)])
        assert {i["offset"] for i in json.loads(doc)["inputs"]} == {0}

    def test_mosaic_of_items_with_different_offsets_is_not_stamped(self, tmp_path, s2, capsys):
        odr, algorithm = s2
        items = [s2_item(offset=0, item_id="S2A_T15TVG_20250813T170704_L2A"),
                 s2_item(offset=-0.1, item_id="S2C_T15TWG_20250813T170704_L2A")]
        pid, doc = _stamped(tmp_path, odr, algorithm, items)
        assert pid is None and doc is None
        assert "differs across the items" in capsys.readouterr().out

    def test_level_1c_is_not_stamped(self, tmp_path, s2, capsys):
        """L1C subtracts a per-scene Rayleigh term that is not recorded."""
        odr, algorithm = s2
        pid, doc = _stamped(tmp_path, odr, algorithm, [s2_item(item_id="S2A_16SED_20260423_1_L1C")])
        assert pid is None and doc is None
        assert "none registered" in capsys.readouterr().out

    def test_cloud_masked_product_says_what_opaque_gray_means(self, tmp_path, landsat):
        odr, algorithm = landsat
        _, plain = _stamped(tmp_path, odr, algorithm, [landsat_item()], name="plain")
        _, masked = _stamped(tmp_path, odr, algorithm, [landsat_item()], cloud_mask=True, name="masked")
        assert "cloud" not in json.loads(plain)["alpha"]["table"]["255"]
        assert "cloud" in json.loads(masked)["alpha"]["table"]["255"]

    def test_profile_survives_the_cog_conversion(self, tmp_path, landsat):
        from shared_utils.cog_utils import convert_to_cog

        odr, algorithm = landsat
        tif = _geotiff(tmp_path / "scene.tif")
        odr.stamp_composite_profile(tif, [landsat_item()], algorithm, "true_color")
        cog = convert_to_cog(tif, nodata=False, dst_crs=None, compression="ZSTD", compression_level=9)
        with rasterio.open(cog) as src:
            assert src.tags()["CIP_PROFILE"] == "landsat_odr_true_color"

    def test_rgba_conversion_drops_the_tags_so_stamping_must_follow_it(self, tmp_path, landsat):
        """Why the CLIs stamp after finalize_composite_rgba and not inside generate_composite."""
        odr, algorithm = landsat
        rgb = tmp_path / "rgb.tif"
        with rasterio.open(rgb, "w", driver="GTiff", count=3, dtype="uint8", height=8, width=8,
                           crs="EPSG:32616", transform=rasterio.transform.from_origin(0, 0, 30, 30)) as dst:
            dst.write(np.full((3, 8, 8), 7, "uint8"))
            dst.update_tags(CIP_PROFILE="landsat_odr_true_color")
        odr.finalize_composite_rgba(str(rgb), mask_paths=None, gray=odr.CLOUD_GRAY)
        assert cp.read_stamp(rgb) == (None, None)


class TestSatellogicTrueColor:
    """genTrueColor records the per-scene values its stretch used."""

    IN_FILE = "20260627_140714_051_SN33_L1D_MS_19N_724_1158_analytic.tif"

    def _run(self, tmp_path, monkeypatch, level="L1D", gamma=2.2, scale=1e-4, bands=None):
        from satellogic import satellogic_v2

        path = str(tmp_path / "scene.tif")
        rng = np.random.default_rng(1234)
        bands = bands or [rng.integers(3000 + 900 * i, 5000 + 900 * i, (32, 32)).astype(np.uint16)
                          for i in range(4)]
        ds = gdal.GetDriverByName("GTiff").Create(path, 32, 32, 4, gdal.GDT_UInt16)
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(32617)
        ds.SetProjection(srs.ExportToWkt())
        ds.SetGeoTransform((500000.0, 10.0, 0.0, 3200000.0, 0.0, -10.0))
        for i, arr in enumerate(bands, start=1):
            ds.GetRasterBand(i).WriteArray(arr)
        ds.FlushCache()
        monkeypatch.setattr(
            satellogic_v2, "prepare_scene",
            lambda paths, meta, use_mask=True, download_dir=None: (ds, None, self.IN_FILE, level, scale, None),
        )
        out = satellogic_v2.genTrueColor([], {}, str(tmp_path), gamma=gamma)
        return out, bands

    def _profile(self, out):
        pid, doc = cp.read_stamp(out)
        assert pid == "satellogic_tc_p2p98_g22"
        return json.loads(doc)

    def test_resolved_percentiles_are_the_bounds_the_stretch_used(self, tmp_path, monkeypatch):
        out, bands = self._run(tmp_path, monkeypatch)
        profile = self._profile(out)
        # Channel order is the recipe's (red, green, blue) = L1D bands 3, 2, 1.
        for ch, band_idx in enumerate((2, 1, 0)):
            refl = np.clip(bands[band_idx].astype(np.float32) * np.float32(1e-4), 0, 1)
            lo, hi = np.percentile(refl, 2), np.percentile(refl, 98)
            assert profile["resolved"]["percentiles"][ch] == [float(lo), float(hi)]

    def test_scene_scale_factor_and_gamma_replace_the_recipe_defaults(self, tmp_path, monkeypatch):
        out, _ = self._run(tmp_path, monkeypatch, gamma=1.8, scale=2e-4)
        profile = self._profile(out)
        assert {i["scale"] for i in profile["inputs"]} == {2e-4}
        (power,) = [op for op in profile["chain"] if op["op"] == "power"]
        assert power["g"] == pytest.approx(1 / 1.8)

    def test_gamma_one_drops_the_power_step(self, tmp_path, monkeypatch):
        """apply_gamma is a no-op at 1.0; a profile that still raised to 1/1 would be wrong only by luck."""
        out, _ = self._run(tmp_path, monkeypatch, gamma=1.0)
        assert all(op["op"] != "power" for op in self._profile(out)["chain"])

    def test_empty_band_is_recorded_as_null_bounds(self, tmp_path, monkeypatch):
        bands = [np.full((32, 32), 5000, np.uint16) for _ in range(4)]
        bands[2][:] = 0  # red: no valid sample
        out, _ = self._run(tmp_path, monkeypatch, bands=bands)
        assert self._profile(out)["resolved"]["percentiles"][0] == [None, None]

    def test_level_without_a_recipe_is_not_stamped(self, tmp_path, monkeypatch, capsys):
        """L1B adds a sun-angle step the recipe does not have."""
        out, _ = self._run(tmp_path, monkeypatch, level="L1B")
        assert cp.read_stamp(out) == (None, None)
        assert "none registered for (satellogic, truecolor, L1B)" in capsys.readouterr().out

    def test_normalize_band_is_unchanged_by_precomputed_bounds(self):
        from satellogic.satellogic_v2 import normalize_band, percentile_bounds

        band = np.random.default_rng(3).random((40, 40)).astype(np.float32)
        band[:4] = np.nan
        np.testing.assert_array_equal(
            normalize_band(band), normalize_band(band, bounds=percentile_bounds(band)))


class TestCallSites:
    """The CLIs are scripts that cannot be imported, so pin their wiring from the AST."""

    def _linenos(self, relpath):
        calls = {}
        for node in ast.walk(ast.parse((SRC / relpath).read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                calls.setdefault(node.func.id, []).append(node.lineno)
        return calls

    @pytest.mark.parametrize("relpath", ["landsat/process_landsat_odr.py",
                                         "sentinel2/process_sentinel2_odr.py"])
    def test_cli_stamps_once_after_the_last_rewrite_and_before_the_cog(self, relpath):
        calls = self._linenos(relpath)
        (stamp,) = calls["stamp_composite_profile"]
        assert max(calls["finalize_composite_rgba"]) < stamp < min(calls["convert_to_cog"]), (
            "the RGBA conversion and the merge rewrite the file and drop dataset tags; "
            "convert_to_cog is what carries them to the COG"
        )
