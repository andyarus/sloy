"""Regression for a second tap landing on a new action. python -m qa.touch"""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from sloy.http import make_server
from sloy.ledger import Ledger


def twice(browser, wallet, width, height, offset):
    wallet.settle(wallet.start(10_000, "phone-test")["id"], "succeed")
    with make_server(wallet, 0) as server:
        thread = Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            page = browser.new_page(viewport={"width": width, "height": height},
                                    is_mobile=True, has_touch=True)
            page.on("dialog", lambda dialog: dialog.dismiss())
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            pay = page.locator('#order-A [data-action="pay"]')
            pay.evaluate('button => button.scrollIntoView({block:"center"})')
            box = pay.bounding_box()
            x = round(box["x"] + box["width"] / 2)
            y = round(box["y"] + box["height"] * offset)
            page.touchscreen.tap(x, y)
            expect(page.locator("#order-A .status")).to_have_text("Оплачен")
            page.touchscreen.tap(x, y)
            # Let the second event and any accidental command finish.
            page.wait_for_load_state("networkidle")
            page.close()
        finally:
            server.shutdown()
            thread.join()
    state = wallet.state()
    if (state["balance"] != 2000 or state["orders"][0]["status"] != "paid"
            or len(state["entries"]) != 2):
        raise AssertionError((width, height, offset, state))


if __name__ == "__main__":
    with sync_playwright() as runner, TemporaryDirectory() as tmp:
        chromium = runner.chromium.launch(executable_path=os.getenv("CHROMIUM"))
        for w, h in ((375, 812), (320, 640), (412, 850)):
            for fraction in (0.75, 0.25):
                db = Ledger(Path(tmp) / f"{w}-{fraction}.sqlite3")
                twice(chromium, db, w, h, fraction)
        chromium.close()
    print("Six double-tap checks passed")
