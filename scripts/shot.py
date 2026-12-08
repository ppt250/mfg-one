"""本地预览截图：登录后抓列表页（收起/展开）与移动端。

用法：python scripts/shot.py <base_url> <out_prefix>
"""
import sys

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8793"
OUT = sys.argv[2] if len(sys.argv) > 2 else "logs/shot"


def login(page):
    page.goto(BASE + "/login")
    page.fill("input[name=username]", "pi")
    page.fill("input[name=password]", "mfg2026test")
    page.click("button[type=submit]")
    page.wait_for_load_state("networkidle")


def shoot(page, name):
    page.evaluate("window.scrollTo(0, 0)")
    page.wait_for_timeout(120)
    page.screenshot(path=f"{OUT}-{name}.png")
    trigger = page.query_selector("tr.rec td.exp a")
    if not trigger:
        return
    trigger.click()
    page.wait_for_timeout(300)
    page.evaluate(
        "() => {const el = document.querySelector('tr.rec-detail:target');"
        " if (el) window.scrollBy(0, el.getBoundingClientRect().top - 120);}"
    )
    page.wait_for_timeout(150)
    page.screenshot(path=f"{OUT}-{name}-open.png")


with sync_playwright() as p:
    browser = p.chromium.launch()
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    login(page)

    for name in ("sales", "purchase", "deliveries", "mes"):
        page.goto(BASE + "/" + name)
        page.wait_for_load_state("networkidle")
        shoot(page, name)

    page.goto(BASE + "/")
    page.wait_for_load_state("networkidle")
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=f"{OUT}-home.png")

    mobile = browser.new_page(viewport={"width": 390, "height": 844})
    login(mobile)
    mobile.goto(BASE + "/sales")
    mobile.wait_for_load_state("networkidle")
    mobile.screenshot(path=f"{OUT}-mobile.png")

    browser.close()
print("done")
