"""Colour Interpretation Profiles: the shipped recipes, the stamping, and the wiring.

A profile is only worth carrying if it (a) is the recipe the renderer really
implements, (b) survives to the published COG, and (c) cannot be stamped
half-complete. Fidelity to the renderer's pixels is proved in the research
repository (0-DN parity against this code); these tests pin what this repository
owns: the registry, the tags, the per-scene parameters and the call sites.
"""

import ast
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

    def test_every_registered_profile_exists(self):
        for key, pid in cp.PROFILE_FOR.items():
            assert pid in SHIPPED, f"{key} -> {pid} has no file"

    def test_every_shipped_profile_is_stamped_or_explained(self):
        """A profile in the directory that nothing stamps must say why."""
        registered = set(cp.PROFILE_FOR.values())
        for pid in SHIPPED:
            assert (pid in registered) != (pid in cp.NOT_YET_STAMPED), (
                f"{pid}: register it or list it in NOT_YET_STAMPED, not both and not neither"
            )

    def test_unstamped_profiles_are_scene_adaptive(self):
        """The only reason to withhold a profile is a per-scene value we do not record."""
        for pid in cp.NOT_YET_STAMPED:
            assert cp.load_profile(pid)["scene_adaptive"] is True, pid

    def test_registry_names_real_products(self):
        for sensor, product, _level in cp.PROFILE_FOR:
            assert (sensor, product) in PRODUCT_DIRS, (
                f"({sensor}, {product}) is not a product in product_paths.PRODUCT_DIRS"
            )

    def test_load_returns_a_private_copy(self):
        a = cp.load_profile("landsat_tc")
        a["chain"].clear()
        assert cp.load_profile("landsat_tc")["chain"], "mutating a loaded profile leaked into the cache"


class TestTags:

    def test_tags_carry_id_version_and_full_document(self):
        profile = cp.load_profile("landsat_tc")
        tags = cp.profile_tags(profile)
        assert tags["CIP_PROFILE"] == "landsat_tc"
        assert tags["CIP_VERSION"] == cp.CIP_VERSION
        assert json.loads(tags["CIP"]) == profile

    def test_scene_adaptive_profile_without_resolved_values_is_refused(self):
        profile = cp.load_profile("satellogic_tc_p2p98_g22")
        assert profile["scene_adaptive"] and not profile["resolved"]
        with pytest.raises(ValueError, match="scene-adaptive"):
            cp.profile_tags(profile)

    def test_scene_adaptive_profile_with_resolved_values_is_accepted(self):
        profile = cp.load_profile("satellogic_tc_p2p98_g22")
        profile["resolved"] = {"percentiles": [[0.1, 0.4]] * 3}
        assert cp.profile_tags(profile)["CIP_PROFILE"] == profile["id"]


class TestStamp:

    def test_stamp_writes_the_registered_profile(self, tmp_path):
        tif = _geotiff(tmp_path / "tc.tif")
        assert cp.stamp(tif, "landsat", "trueColor", "2") == "landsat_tc"
        pid, doc = cp.read_stamp(tif)
        assert pid == "landsat_tc"
        assert json.loads(doc) == cp.load_profile("landsat_tc")

    def test_unregistered_level_is_reported_and_not_stamped(self, tmp_path, capsys):
        """Landsat Level-1 divides by cos(sun zenith): the Level-2 recipe would be a near-miss."""
        tif = _geotiff(tmp_path / "tc.tif")
        assert cp.stamp(tif, "landsat", "trueColor", "1") is None
        assert cp.read_stamp(tif) == (None, None)
        assert "none registered" in capsys.readouterr().out

    @pytest.mark.parametrize("with_metadata", [False, True], ids=["gdalwarp+rio", "cog_translate"])
    def test_stamp_survives_convert_to_cog(self, tmp_path, with_metadata):
        """Both engine paths of convert_to_cog carry source tags, so stamping the intermediate suffices."""
        from shared_utils.cog_utils import convert_to_cog

        tif = _geotiff(tmp_path / "tc.tif")
        cp.stamp(tif, "landsat", "trueColor", "2")
        cog = convert_to_cog(
            tif, nodata=False, dst_crs=None, compression="ZSTD", compression_level=9,
            metadata={"ACTIVATION_EVENT": "202601_Flood_TX"} if with_metadata else None,
        )
        with rasterio.open(cog) as src:
            tags = src.tags()
        assert tags["CIP_PROFILE"] == "landsat_tc"
        assert json.loads(tags["CIP"]) == cp.load_profile("landsat_tc")


class TestStampMerged:

    def _scenes(self, tmp_path, ids):
        for i, pid in enumerate(ids):
            tif = _geotiff(tmp_path / f"scene{i}.tif")
            if pid:
                cp.stamp_profile(tif, cp.load_profile(pid))
        return _geotiff(tmp_path / "x_merged_2026-01-01.tif")

    def test_mosaic_inherits_the_profile_of_identical_inputs(self, tmp_path):
        merged = self._scenes(tmp_path, ["landsat_tc", "landsat_tc"])
        assert cp.stamp_merged(merged, str(tmp_path)) == "landsat_tc"
        assert cp.read_stamp(merged)[0] == "landsat_tc"

    def test_unstamped_inputs_are_silent(self, tmp_path, capsys):
        """An index directory has no profile; the merge loop calls this for every product."""
        merged = self._scenes(tmp_path, [None, None])
        capsys.readouterr()
        assert cp.stamp_merged(merged, str(tmp_path)) is None
        assert capsys.readouterr().out == ""

    def test_mixed_inputs_are_not_stamped(self, tmp_path, capsys):
        merged = self._scenes(tmp_path, ["landsat_tc", None])
        assert cp.stamp_merged(merged, str(tmp_path)) is None
        assert cp.read_stamp(merged) == (None, None)
        assert "do not all carry the same profile" in capsys.readouterr().out

    def test_scene_adaptive_profile_is_not_spread_over_a_mosaic(self, tmp_path, capsys):
        """One scene's percentile bounds do not describe a mosaic of several scenes."""
        profile = cp.load_profile("satellogic_tc_p2p98_g22")
        profile["resolved"] = {"percentiles": [[0.1, 0.4]] * 3}
        for i in range(2):
            cp.stamp_profile(_geotiff(tmp_path / f"scene{i}.tif"), profile)
        merged = _geotiff(tmp_path / "x_merged_2026-01-01.tif")
        assert cp.stamp_merged(merged, str(tmp_path)) is None
        assert "scene-adaptive" in capsys.readouterr().out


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

    def _calls(self, relpath):
        tree = ast.parse((SRC / relpath).read_text())
        found = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "color_profile"):
                found.append((node.lineno, node.func.attr,
                              [a.value for a in node.args if isinstance(a, ast.Constant)]))
        return [(attr, args) for _, attr, args in sorted(found)]

    def test_landsat_stamps_true_color_and_its_mosaic(self):
        assert self._calls("landsat/process_landsat89.py") == [
            ("stamp", ["landsat", "trueColor"]),
            ("stamp_merged", []),
        ]

    def test_sentinel2_stamps_true_and_natural_color_and_the_mosaic(self):
        assert self._calls("sentinel2/process_sentinel2.py") == [
            ("stamp", ["sentinel2", "trueColor"]),
            ("stamp", ["sentinel2", "naturalColor"]),
            ("stamp_merged", []),
        ]
