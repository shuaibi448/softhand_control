"""用无头 Chromium 验证手势控制台启动、状态轮询和草稿保护。"""
import argparse
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


def check(url):
    if urlsplit(url).hostname not in ("localhost", "127.0.0.1"):
        raise ValueError("需要本机手势控制台地址")
    with sync_playwright() as driver:
        browser = driver.chromium.launch(channel="msedge", headless=True)
        try:
            page = browser.new_page()
            errors, actions, states = [], [], []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("response", lambda res: states.append(res) if "/api/state?" in res.url else None)

            def intercept(route):
                actions.append(route.request.post_data_json["action"])
                route.fulfill(json={"ok": True})

            # Mount on the real page. All action requests stay inside this browser.
            page.route("**/api/do", intercept)
            page.on("dialog", lambda dialog: dialog.dismiss())
            page.goto(url)
            page.wait_for_function("state.controller.status && pollTimer !== null")
            data = states[0].json()
            for name, item in data["config"]["channels"].items():
                value = page.locator(f'#mapTable [data-ch="{name}"][data-f="closed_delta"]').input_value()
                assert value == ("" if item["closed_delta"] is None else str(item["closed_delta"]))
            with page.expect_response(lambda res: "/api/state?" in res.url):
                page.evaluate("void 0")
            page.locator('#mapTable [data-ch="index"][data-f="closed_delta"]').evaluate(
                "e => { e.value = '123'; e.dispatchEvent(new Event('input', {bubbles: true})); }")
            page.evaluate("armFollow()")
            page.wait_for_function("document.querySelector('#toasts').textContent.includes('未保存')")
            assert actions == ["invalidate_endpoints"], actions
            assert not errors, errors
            print("浏览器启动、六路端点回填、状态轮询及未保存草稿保护通过")
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    check(parser.parse_args().url)
