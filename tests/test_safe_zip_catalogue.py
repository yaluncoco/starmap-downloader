"""Official ZIP search: lean catalogue queries, exact AOI and trustworthy estimates."""
from __future__ import annotations

from copy import deepcopy
from threading import Event
from uuid import UUID

import pytest
from shapely.geometry import box

from conftest import P1, P2, StubResponse
from core import safe_zip_catalogue as catalogue
from core.errors import Cancelled, UserError
from core.http import CATALOGUE_URL, HttpClient
from core.safe_zip import build_zip_plan
from test_safe_zip import AOI, UUIDS, odata_product


def pages(monkeypatch, *responses, cancel=None):
    calls = []

    def request(_, method, url, **kwargs):
        assert method == "GET" and "auth" not in kwargs and "json" not in kwargs
        assert "Authorization" not in kwargs.get("headers", {}) and kwargs.get("cancel") is cancel
        assert len(calls) < len(responses), f"Unexpected request: {url}"
        result = responses[len(calls)]
        calls.append((url, kwargs.get("params")))
        return result

    monkeypatch.setattr(HttpClient, "request", request)
    return calls


def test_detailed_city_aoi_and_pagination_keep_exact_online_and_unavailable_products(monkeypatch):
    outer = box(116, 39, 116.6, 39.6).segmentize(.00005)
    region = outer.difference(box(116.1, 39.1, 116.3, 39.3))
    assert len(region.exterior.coords) > 40_000
    accepted = odata_product(region=box(116, 39, 116.09, 39.09), cloud=20)
    offline_name = P1.replace("T50TMK", "T50TNK")
    offline = odata_product(offline_name, UUIDS[1], region=box(116.4, 39.4, 116.5, 39.5), online=False)
    omitted = [odata_product(P1.replace("T50TMK", f"T50T{suffix}"), str(UUID(int=index)), **changes)
               for index, (suffix, changes) in enumerate([
                   ("MA", {"region": box(116.15, 39.15, 116.2, 39.2)}),   # Inside excluded hole
                   ("MB", {"region": box(115.9, 39.01, 116, 39.02)}),   # Touches only
                   ("MC", {"region": outer, "cloud": 20.01}),
                   ("MD", {"region": outer, "cloud": None}),
                   ("ME", {"region": outer, "acquired": "2024-06-11T00:00:00Z"}),
                   ("MF", {"region": outer, "acquired": "2024-06-09T23:59:59Z"}),
               ], start=1)]
    omitted.append(odata_product(P1.replace("MSIL2A", "MSIL1C"), str(UUID(int=7)), region=outer))
    next_url = CATALOGUE_URL + "?%24skip=100"
    first = StubResponse(data={"value": [accepted, *omitted], "@odata.nextLink": next_url})
    second = StubResponse(data={"value": [accepted, offline]})
    calls = pages(monkeypatch, first, second)
    found = catalogue.search_zip(region, "2024-06-10", "2024-06-10", 20)
    assert {row["key"]: row["raw"]["available"] for row in found} == {P1: True, offline_name: False}
    assert all(row["cloud_max"] <= 20 and row["coverage_percent"] > 0 for row in found)
    assert any("暂不可下载" in row["raw"].get("unavailable_reason", "") for row in found)
    assert calls[0][0] == CATALOGUE_URL and calls[1] == (next_url, None)
    query = calls[0][1]["$filter"]
    assert len(query) < 1000 and region.envelope.wkt in query
    assert all(term in query for term in ("SENTINEL-2", "S2MSI2A", "cloudCover", "Value le 20",
               "ContentDate/Start ge 2024-06-10T00:00:00Z", "ContentDate/Start lt 2024-06-11T00:00:00Z"))
    assert first.closed and second.closed


def test_100_percent_allows_unknown_cloud_and_the_month_boundary_is_not_counted_twice(monkeypatch):
    july_name, june_name = P2.replace("20240605", "20240701"), P1.replace("20240610", "20240630")
    july = odata_product(july_name, UUIDS[1], "2024-07-01T00:00:00Z", cloud=None, size=None)
    june = odata_product(june_name, UUIDS[0], "2024-06-30T23:59:59Z", cloud=100, size=1_240_000_000)
    calls = pages(monkeypatch, StubResponse(data={"value": [june, july]}), StubResponse(data={"value": [june, july]}))
    found = catalogue.search_zip(AOI, "2024-06-30", "2024-07-01", 100)
    assert [row["key"] for row in found] == [july_name, june_name]
    assert found[0]["cloud_max"] is None and all("cloudCover" not in params["$filter"] for _, params in calls)
    plan = build_zip_plan(AOI, found)
    assert plan["native_size_unknown"] and plan["estimated_bytes"] == plan["native_source_bytes"] == 1_240_000_000
    assert not any(target["bytes"] for target in plan["targets"])
    found[0]["raw"]["product_bytes"] = 500_000_000
    revised = build_zip_plan(AOI, found)
    assert revised["folder_name"] == plan["folder_name"] and revised["fingerprint"] == plan["fingerprint"]
    assert not revised["native_size_unknown"] and revised["estimated_bytes"] == 1_740_000_000


def test_legacy_members_and_current_product_size_share_the_exact_archive_target(monkeypatch):
    pages(monkeypatch, StubResponse(data={"value": [odata_product(size=1_227_056_940)]}))
    scenes = catalogue.search_zip(AOI, "2024-06-10", "2024-06-10", 100)
    legacy = deepcopy(scenes)
    legacy[0]["raw"].pop("product_bytes")
    legacy[0]["raw"]["assets"] = [{"bytes": 20_000_000}, {"bytes": 50_000_000}]
    before, now = (build_zip_plan(AOI, rows) for rows in (legacy, scenes))
    assert before["estimated_bytes"] == 70_000_000 and "native_size_unknown" not in before
    assert now["estimated_bytes"] == 1_227_056_940 and not now["native_size_unknown"]
    for key in ("fingerprint", "folder_name", "targets"):
        assert now[key] == before[key]
    assert now["targets"][0]["bytes"] is None


@pytest.mark.parametrize("link", ["https://elsewhere.invalid/odata/v1/Products?$skip=100",
                                 CATALOGUE_URL + "/$value?$skip=100", CATALOGUE_URL + "?$skip=100#fragment"])
def test_rejects_unsafe_pagination(monkeypatch, link):
    response = StubResponse(data={"value": [], "@odata.nextLink": link})
    calls = pages(monkeypatch, response)
    with pytest.raises(UserError, match="异常分页地址"):
        catalogue.search_zip(AOI, "2024-06-10", "2024-06-10", 100)
    assert len(calls) == 1 and response.closed


def test_rejects_repeated_page_and_conflicting_uuid(monkeypatch):
    link = CATALOGUE_URL + "?$skip=100"
    pages(monkeypatch, *(StubResponse(data={"value": [], "@odata.nextLink": link}) for _ in range(2)))
    with pytest.raises(UserError, match="分页重复"):
        catalogue.search_zip(AOI, "2024-06-10", "2024-06-10", 100)
    pages(monkeypatch, StubResponse(data={"value": [odata_product(), odata_product(identifier=UUIDS[1])]}))
    with pytest.raises(UserError, match="冲突的产品记录"):
        catalogue.search_zip(AOI, "2024-06-10", "2024-06-10", 100)


def test_non_json_catalogue_is_failure_not_empty(monkeypatch):
    class Html(StubResponse):
        def json(self):
            raise ValueError("HTML response")

    bad = Html(content=b"<html>not catalogue data</html>")
    pages(monkeypatch, bad)
    with pytest.raises(UserError, match="未返回产品数据.*不代表没有影像"):
        catalogue.search_zip(AOI, "2024-06-10", "2024-06-10", 100)
    assert bad.closed
    pages(monkeypatch, StubResponse(data={"value": []}))
    assert catalogue.search_zip(AOI, "2024-06-10", "2024-06-10", 100) == []


def test_can_cancel_between_catalogue_pages(monkeypatch):
    cancel = Event()

    class StopAfterPage(StubResponse):
        def close(self):
            super().close()
            cancel.set()

    response = StopAfterPage(data={"value": [], "@odata.nextLink": CATALOGUE_URL + "?$skip=100"})
    calls = pages(monkeypatch, response, cancel=cancel)
    with pytest.raises(Cancelled):
        catalogue.search_zip(AOI, "2024-06-10", "2024-06-10", 100, cancel=cancel)
    assert response.closed and len(calls) == 1
