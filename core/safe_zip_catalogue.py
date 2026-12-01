"""Anonymous OData catalogue lookup for exact, whole Sentinel-2 L2A products."""
from __future__ import annotations

from urllib.parse import urlsplit
from uuid import UUID

from shapely.errors import GEOSException
from shapely.geometry import mapping, shape
from shapely.prepared import prep

from .catalogue import cloud_value, date_range, month_chunks
from .errors import UserError
from .http import CATALOGUE_URL, HttpClient, check_cancel
from .process_catalogue import cloud_limit
from .scene_identity import SAFE_ID, utc_text, utc_time
from .spatial_selection import polygon_area

_ENDPOINT = urlsplit(CATALOGUE_URL)
_PAGE_SIZE = 100
_MAX_RESULTS = 500
_MAX_PAGES_PER_MONTH = 100


def _zip_product(product, geometry, prepared, area, begin, stop, max_cloud):
    try:
        name = product["Name"]
        parsed = SAFE_ID.fullmatch(name)
        if parsed is None:
            return None
        identifier = str(UUID(product["Id"]))
        dates = product["ContentDate"]
        acquired = utc_time(dates["Start"])
        if not begin <= acquired.date() < stop:
            return None
        end = utc_time(dates.get("End") or dates["Start"])
        if end < acquired:
            return None
        attributes = product.get("Attributes")
        cloud = cloud_value({"Attributes": [a for a in attributes if isinstance(a, dict)]}) if isinstance(attributes, list) else None
        if cloud is not None and not 0 <= cloud <= 100:
            cloud = None
        if (cloud is None and max_cloud < 100) or (cloud is not None and cloud > max_cloud):
            return None
        region = shape(product["GeoFootprint"])
        if region.geom_type not in ("Polygon", "MultiPolygon") or not region.is_valid or not prepared.intersects(region):
            return None
        overlap = polygon_area(geometry.intersection(region))
        if not overlap:
            return None
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, GEOSException):
        return None

    stem = name.removesuffix(".SAFE")
    name = stem + ".SAFE"
    platform, datatake, tile = parsed.groups()
    utc = utc_text(acquired)
    length = product.get("ContentLength")
    online = product.get("Online") is True
    raw = {"uuid": identifier, "names": [stem, name], "assets": [], "collection": "sentinel-2-l2a",
           "available": online, "product_bytes": length if type(length) is int and length > 0 else None}
    if not online:
        raw["unavailable_reason"] = "官方目录未标为在线，暂不可下载完整 ZIP"
    return {"key": name, "title": name, "platform": platform, "datetime": utc, "date": acquired.date().isoformat(),
            "time": acquired.strftime("%H:%M:%S"), "start_utc": utc, "end_utc": utc_text(end), "tiles": [tile],
            "tile_count": 1, "cloud_min": cloud, "cloud_max": cloud, "overpass_key": platform + "_" + datatake,
            "coverage_percent": round(min(100., 100 * overlap / area), 1), "raw": raw,
            "products": [{"id": name, "name": name, "acquisition_utc": utc, "footprint": mapping(region)}]}


def _page(response):
    try:
        if response.status_code != 200:
            raise UserError(f"官方 ZIP 目录检索失败（HTTP {response.status_code}），请稍后重试。")
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("value"), list):
            raise ValueError
        return data
    except ValueError:
        raise UserError("官方 ZIP 目录未返回产品数据，请检查网络或代理后重试；这不代表没有影像。") from None
    finally:
        response.close()


def _next_page(value):
    if value is None:
        return None
    try:
        if isinstance(value, str) and value.startswith("https://") and not any(c.isspace() for c in value):
            url = urlsplit(value)
            if url.netloc == _ENDPOINT.netloc and url.path == _ENDPOINT.path and url.query and not url.fragment:
                return value
    except ValueError:
        pass
    raise UserError("官方 ZIP 目录返回了异常分页地址，检索已停止。")


def search_zip(geometry, start, end, max_cloud, *, cancel=None, progress=None):
    """Query a small covering box, then keep only positive-area overlaps with the true AOI."""
    first, last = date_range(start, end)
    max_cloud = cloud_limit(max_cloud)
    chunks = month_chunks(first, last)
    check_cancel(cancel)
    prepared, area = prep(geometry), polygon_area(geometry)
    if not area:
        raise UserError("研究区没有可用于检索的面范围。")
    # Uploading the whole geometry can fail for detailed city/SHP boundaries.
    # The envelope is only a server-side prefilter, never the download/crop geometry.
    bounds = geometry.envelope.wkt
    http, rows, names = HttpClient(), {}, {}
    try:
        for index, (begin, stop) in enumerate(chunks):
            condition = ("Collection/Name eq 'SENTINEL-2' and "
                         "Attributes/OData.CSC.StringAttribute/any(a:a/Name eq 'productType' and a/OData.CSC.StringAttribute/Value eq 'S2MSI2A') and "
                         f"OData.CSC.Intersects(area=geography'SRID=4326;{bounds}') and "
                         f"ContentDate/Start ge {begin.isoformat()}T00:00:00Z and ContentDate/Start lt {stop.isoformat()}T00:00:00Z")
            if max_cloud < 100:
                condition += (" and Attributes/OData.CSC.DoubleAttribute/any(a:a/Name eq 'cloudCover' and "
                              f"a/OData.CSC.DoubleAttribute/Value le {max_cloud:g})")
            params = {"$filter": condition, "$top": _PAGE_SIZE, "$orderby": "ContentDate/Start asc",
                      "$select": "Id,Name,ContentDate,GeoFootprint,ContentLength,Online,Attributes", "$expand": "Attributes"}
            url, seen = CATALOGUE_URL, set()
            fraction = index / len(chunks)
            retry_status = (lambda message: progress(f"官方 ZIP 目录 · {message}", fraction)) if progress else None
            while url:
                check_cancel(cancel)
                if progress:
                    progress(f"官方 ZIP 目录 · {begin:%Y-%m} · 已匹配 {len(rows)} 个产品", fraction)
                data = _page(http.request("GET", url, params=params, cancel=cancel, status=retry_status,
                                          timeout=(10, 30), attempts=3))
                check_cancel(cancel)
                for product in data["value"]:
                    check_cancel(cancel)
                    row = _zip_product(product, geometry, prepared, area, begin, stop, max_cloud)
                    if row is None:
                        continue
                    name, identifier = row["key"], row["raw"]["uuid"]
                    if (name in rows and row != rows[name]) or names.get(identifier, name) != name:
                        raise UserError("官方 ZIP 目录返回了相互冲突的产品记录，请重新检索。")
                    rows[name] = row
                    names[identifier] = name
                    if len(rows) > _MAX_RESULTS:
                        raise UserError("匹配的完整 ZIP 超过 500 个，请缩小日期或研究区，或降低云量上限。")
                url, params = _next_page(data.get("@odata.nextLink")), None
                if url:
                    if url in seen or len(seen) >= _MAX_PAGES_PER_MONTH - 1:
                        raise UserError("官方 ZIP 目录分页重复或过多，请缩小日期或研究区后重试。")
                    seen.add(url)
            if progress:
                progress(f"官方 ZIP 目录 · 已完成 {index + 1}/{len(chunks)} 个时间段", (index + 1) / len(chunks))
    finally:
        http.close()
    return sorted(rows.values(), key=lambda row: (row["datetime"], row["key"]), reverse=True)
