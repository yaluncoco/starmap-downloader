"""Viewport, scrolling and filtered selection in the actual Edge application."""
import os
from pathlib import Path

import pytest

from conftest import BBOX, feature
from scripts.browser_flow import open_data_page


@pytest.mark.browser
@pytest.mark.parametrize("size", [(1366, 768), (1920, 1080)])
def test_large_list_filter_resize_and_return_preserve_selection(client, provider, server, tmp_path, size):
    pw = pytest.importorskip("playwright.sync_api")
    client.post("connect", {"client_id": "mock-client", "client_secret": "mock-secret"})
    provider.catalogue = [feature(f"S2A_MSIL2A_202501{day:02d}T030531_N0510_R075_T50TMK_202501{day:02d}T081949.SAFE",
                                  f"2025-01-{day:02d}T03:16:50Z", cloud=1) for day in range(1, 29)]
    with pw.sync_playwright() as driver:
        browser = driver.chromium.launch(channel=os.environ.get("STARMAP_TEST_BROWSER", "msedge"), headless=True)
        page = browser.new_page(viewport={"width": size[0], "height": size[1]})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        open_data_page(page, server.origin)
        page.locator("#sourceProfile").select_option("s2-process")
        page.locator('[data-tab="coordinates"]').click()
        page.locator("#coordinates").fill(BBOX)
        page.locator("#applyCoordinates").click()
        page.locator("#timeMode").select_option("monthly")
        page.locator("#startMonth").fill("2025-01")
        page.locator("#endMonth").fill("2025-01")
        page.locator("#searchScenes").click()
        page.wait_for_function("()=>!state.busy&&state.plan?.storage_mode==='compact'", timeout=30000)
        page.locator("#selectAll").click()
        page.wait_for_function("()=>!state.busy&&state.selected.size===28", timeout=30000)
        normal = page.locator("#scenesTableWrap").bounding_box()["height"]
        assert normal >= 180
        page.locator("#expandScenes").click()
        pw.expect(page.locator(".map-panel")).to_be_hidden()
        expanded = page.locator("#scenesTableWrap").bounding_box()["height"]
        assert expanded >= 240
        page.locator("#sceneFilter").fill("2025-01-17")
        pw.expect(page.locator("#scenesBody tr:visible")).to_have_count(1)
        assert page.evaluate("state.selected.size") == 28
        page.locator("#scenesBody tr:visible input").uncheck()
        page.wait_for_function("()=>!state.busy&&state.selected.size===27", timeout=30000)
        page.locator("#clearSceneFilter").click()
        page.locator("#selectedScenesOnly").check()
        pw.expect(page.locator("#scenesBody tr:visible")).to_have_count(27)
        page.locator("#clearSceneFilter").click()
        page.locator("#scenesTableWrap").focus()
        page.keyboard.press("PageDown")
        page.wait_for_function("()=>document.querySelector('#scenesTableWrap').scrollTop>0")
        page.wait_for_function("()=>!state.busy&&state.plan?.scene_count===27&&Spatial.summary?.selected_count===27", timeout=30000)
        while page.locator(".toast .icon-button").count():
            page.locator(".toast .icon-button").first.click()
        screenshot = Path("verification") / f"scene-list-{size[0]}x{size[1]}.png"
        page.screenshot(path=str(screenshot), full_page=True)
        page.keyboard.press("Escape")
        pw.expect(page.locator(".map-panel")).to_be_visible()
        assert page.locator(".map-panel").bounding_box()["height"] >= 360
        # Check real hit targets without saving an AOI edit (which invalidates search).
        page.locator("#editBoundary").click(trial=True)
        page.locator("#mapDeleteAoi").click(trial=True)
        assert page.evaluate("state.selected.size") == 27
        grip = page.locator("#sceneListResize")
        grip.focus()
        before = page.locator(".scenes-panel").bounding_box()["height"]
        page.keyboard.press("ArrowUp")
        after = page.locator(".scenes-panel").bounding_box()["height"]
        assert after > before
        page.reload()
        page.wait_for_function("()=>!!state.aoi&&!state.busy&&state.plan", timeout=30000)
        assert page.locator(".scenes-panel").bounding_box()["height"] >= after - 1
        assert not errors
        browser.close()
