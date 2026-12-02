"""检查运行中工作台的真实标定取景在桌面与小窗口下的显示。"""
import argparse
from playwright.sync_api import sync_playwright

if __package__:
    from .smoke_object_grasp import live_camera, live_state
else:
    from smoke_object_grasp import live_camera, live_state


def check(url, role):
    live_camera(live_state(url), role)
    with sync_playwright() as driver:
        browser = driver.chromium.launch(channel="msedge", headless=True)
        try:
            page = browser.new_page()
            page.goto(url)
            page.locator('[data-page="intrinsics"]').click()
            page.locator("#calRole").select_option(role)
            page.locator("#calFocus").click()
            page.wait_for_function("calImage.naturalWidth > 0 && !calImage.hidden")
            for width, height in ((1380, 880), (780, 600)):
                page.set_viewport_size(dict(width=width, height=height))
                page.wait_for_function("""() => {
                    const box = calImage.getBoundingClientRect();
                    return box.width > 0 && box.height > 0 && box.left >= -1 &&
                        box.right <= innerWidth + 1 && box.bottom <= innerHeight + 1;
                }""")
            print("实物预览的桌面及小窗口显示均已核对。")
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="已启动的工作台本机地址")
    parser.add_argument("--role", choices=("single", "palm", "elbow"), default="single")
    args = parser.parse_args()
    check(args.url, args.role)
