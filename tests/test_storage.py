"""Storage savings must not change science pixels or trigger repeat transfers."""
from contextlib import ExitStack
import json
from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from rasterio.windows import Window

from core import monthly_scenes
from core.download_cache import ArrayCache
from core.errors import UserError
from core.planning import normalize_options
from core.research_bundle import ResearchBundle, checked_bundle, make_block, NODATA, output_specs
from test_monthly import OPTIONS, prepare
from test_monthly_scenes import january_request
from test_native_mosaic import native_fixture
from test_safe_zip import zip_provider, zip_search


@pytest.mark.parametrize("mode", ("research", "ndvi", "rgb"))
def test_compact_month_matches_full_pixels_and_reuses_sources(client, provider, tmp_path, mode):
    _, request = january_request(client, provider, tmp_path, count=2)
    results = []
    plans = []
    for storage in ("full", "compact"):
        request["months"][0]["options"] = {**OPTIONS, "mode": mode, "storage_mode": storage}
        request, plan = prepare(client, request)
        month = client.wait(client.post("monthly-download", request)["job_id"])["result"]["months"][0]["result"]
        results.append(month)
        plans.append(plan)
    old, new = results
    assert len(provider.process_calls) == 4
    for role in ("path", "scl", "source", "unmasked"):
        a = old["files"][0]["path"] if role == "path" else old["files"][0]["bundle"].get(role)
        b = new["files"][0]["path"] if role == "path" else new["files"][0]["bundle"].get(role)
        if not a:
            assert not b
            continue
        with rasterio.open(a) as ds, rasterio.open(b) as compact:
            assert compact.transform == ds.transform and compact.crs == ds.crs
            assert compact.descriptions == ds.descriptions and compact.dtypes == ds.dtypes
            np.testing.assert_array_equal(compact.read(), ds.read())
    doc = json.loads(Path(new["manifest"]).read_text(encoding="utf-8"))
    intermediates = [source["files"][0] for source in doc["sources"]] + new["whole_mosaic"]["files"]
    for file in intermediates:
        assert file["path"] == file["bundle"]["unmasked"]
        assert not list(Path(file["path"]).parent.glob("*.unmasked.tif"))
        receipt = json.loads(Path(file["path"]).with_suffix(".starmap.json").read_text(encoding="utf-8"))
        assert receipt["bundle"]["storage"] == "single-unmasked"
    assert plans[1]["staging_required_bytes"] < plans[0]["staging_required_bytes"]
    assert plans[1]["whole_mosaic_bytes"] < plans[0]["whole_mosaic_bytes"]
    assert plans[1]["native_source_bytes"] == plans[0]["native_source_bytes"]
    assert not list(Path(new["folder"]).rglob("*.npz"))
    resumed = client.wait(client.post("monthly-download", request)["job_id"])["result"]
    assert len(provider.process_calls) == 4 and resumed["files"][0]["status"] == "skipped"


def test_compact_bundle_keeps_partial_bands_clouds_negative_values_and_audits_tampering(tmp_path):
    opts = {**normalize_options({}), "compact_intermediate": True}
    grid = from_origin(400000, 4400000, 10, 10)
    plan = {"options": opts, "width": 5, "height": 1, "epsg": 32650, "resolution": 10, "fingerprint": "grid"}
    raw = np.full((10, 1, 5), .23, dtype=np.float32)
    raw[0, 0, 0] = -.04
    raw[9, 0, 2] = NODATA
    blocks, counts = make_block(raw, np.array([[9, 11, 4, 0, 4]]), np.ones((1, 5)), np.ones((1, 5), bool), opts)
    target = tmp_path / "source.tif"
    bundle = ResearchBundle(target, plan, grid, "source")
    with ExitStack() as stack:
        bundle.open(stack)
        bundle.write(blocks, counts, Window(0, 0, 5, 1))
        bundle.tag({})
    expected = {"file": target.name, "request_fingerprint": "grid", "source_fingerprint": "source"}
    receipt = bundle.publish(expected, {"sources": [{"index": 1, "catalogue_id": "product", "observed_matches": ["safe_id"]}]})
    with rasterio.open(target) as ds:
        np.testing.assert_array_equal(ds.read(), raw)
        assert ds.tags()["output_role"] == "unmasked" and ds.profile["interleave"] == "band"
    assert receipt["valid_pixels"] == 5
    checked_bundle(target, receipt, plan, grid, "source")
    quality = Path(bundle.result_paths()["scl"])
    quality.write_bytes(quality.read_bytes() + b"changed")
    with pytest.raises(UserError, match="完整性校验失败"):
        checked_bundle(target, receipt, plan, grid, "source")


def test_compact_cache_stores_one_spectrum_and_derives_exact_analysis(tmp_path):
    opts = {**normalize_options({}), "compact_intermediate": True}
    raw = np.full((10, 2, 2), -.02, dtype=np.float32)
    raw[9, 0, 0] = NODATA
    blocks, counts = make_block(raw, np.array([[4, 9], [11, 4]]), np.ones((2, 2)), np.ones((2, 2), bool), opts)
    cache = ArrayCache(tmp_path / "cache", {"grid": "g"}, output_specs(opts), derived_analysis=opts)
    key = [0, 0, 2, 2]
    cache.save(key, blocks, {"counts": counts})
    with np.load(next(tmp_path.rglob("*.npz"))) as saved:
        assert set(saved.files) == {"unmasked", "scl", "source"}
    restored, detail = cache.load(key, (2, 2))
    assert detail["counts"] == counts
    for role in blocks:
        np.testing.assert_array_equal(restored[role], blocks[role])


@pytest.mark.parametrize("phase", ("local_mosaic", "clip_region"))
def test_compact_cancel_then_resume_offline_without_duplicating_source_caches(client, provider, monkeypatch, tmp_path, phase):
    _, request = january_request(client, provider, tmp_path, count=2)
    request["months"][0]["options"] = {**OPTIONS, "storage_mode": "compact"}
    request, _ = prepare(client, request)
    original, stopped = monthly_scenes.download_mosaic, False
    def cancel_once(*args, **kwargs):
        current = "clip_region" if isinstance(kwargs["reader"], monthly_scenes._MonthMosaicReader) else "local_mosaic"
        progress = kwargs["progress"]
        def observe(message, fraction=0, detail=None):
            nonlocal stopped
            progress(message, fraction, detail)
            if current == phase and not stopped and fraction == .94:
                stopped = True
                kwargs["cancel"].set()
        return original(*args, **{**kwargs, "progress": observe})
    monkeypatch.setattr(monthly_scenes, "download_mosaic", cancel_once)
    job_id = client.post("monthly-download", request)["job_id"]
    cancelled = client.wait(job_id, status="cancelled")
    assert len(provider.process_calls) == 2
    assert not list(Path(cancelled["result"]["folder"]).rglob("*.npz"))
    final = client.wait(client.post("retry-download", {"job_id": job_id})["job_id"])
    assert len(provider.process_calls) == 2 and len(final["result"]["files"]) == 1


@pytest.mark.parametrize("monthly", (False, True))
def test_compact_official_zip_keeps_originals_and_can_reuse_local_analysis(client, zip_provider, tmp_path, monthly):
    _, (request, _) = zip_search(client, tmp_path, monthly=monthly, mode="research")
    selection = request["months"][0] if monthly else request
    selection["options"] = {**selection["options"], "storage_mode": "compact"}
    request, plan = prepare(client, request)
    route = "monthly-download" if monthly else "download"
    result = client.wait(client.post(route, request)["job_id"])["result"]
    data = result["months"][0]["result"] if monthly else result
    assert len(zip_provider.archive_gets) == 2
    originals = list(Path(data["folder"]).rglob("*.zip"))
    assert len(originals) == 2
    assert data["whole_mosaic"]["files"][0]["path"] == data["whole_mosaic"]["files"][0]["bundle"]["unmasked"]
    assert data["files"][0]["path"] != data["files"][0]["bundle"]["unmasked"]
    repeated = client.wait(client.post(route, request)["job_id"])["result"]
    assert repeated["files"][0]["status"] == "skipped" and len(zip_provider.archive_gets) == 2
