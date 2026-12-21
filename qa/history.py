"""Check progressive rendering against real writes. Run with python -m qa.history."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from sloy.http import make_server
from sloy.ledger import Ledger


def verify(page, url, ledger):
    pending = ledger.start(100, "earliest")
    for i in range(51):
        payment = ledger.start(100, f"example-{i}")
        ledger.settle(payment["id"], "succeed")

    # A quick second tap with identical data must require explicit consent.
    # Freeze time only for the double tap, keeping network requests real.
    page.clock.install(time=1_700_000_000)
    page.clock.pause_at(1_700_000_060)
    page.goto(url)
    attempts = page.locator("#payments > li")
    entries = page.locator("#entries > li")
    expect(attempts).to_have_count(50)
    expect(entries).to_have_count(50)

    page.locator("#start").click()
    expect(page.locator("#start-note")).to_contain_text("сохранён")
    decisions = []
    page.once("dialog", lambda d: (decisions.append(d.type), d.dismiss()))
    page.locator("#start").click()
    if decisions != ["confirm"]:
        raise AssertionError("No confirmation for duplicate tap")
    if len(ledger.state()["payments"]) != 53:
        raise AssertionError("Double tap created two payment attempts")
    page.once("dialog", lambda d: d.accept())
    page.locator("#start").click()
    expect(attempts).to_have_count(52)
    page.clock.resume()
    page.locator("#amount").fill("15")
    # A server failure is distinct from a lost response. Keep the original
    # retry key, but let the operator find the rejection in the server log.
    page.route("**/api/payments", lambda route: route.fulfill(
        status=500, headers={"X-Request-ID": "a" * 32}, json={"error": "internal"}), times=1)
    page.locator("#start").click()
    expect(page.locator("#start-note")).to_contain_text("Ошибка сервера")
    expect(page.locator("#start-note")).to_contain_text("a" * 32)
    expect(page.locator("#retry")).to_be_visible()

    # An update to a still hidden payment adds a new entry at the front.
    ledger.settle(pending["id"], "succeed")
    page.locator("#refresh").click()
    expect(page.locator("#balance")).to_have_text("$52")
    more = page.locator("#more-payments")
    more.click()
    expect(more).to_be_hidden()
    expect(attempts.last.locator(".status")).to_have_text("Зачислено")

    page.locator("#more-entries").click()
    expect(page.locator("#more-entries")).to_be_hidden()
    # Inserting after expansion must preserve the earlier rows and their order.
    fresh = ledger.start(5000, "more-data")
    ledger.settle(fresh["id"], "succeed")
    page.locator("#refresh").click()
    expect(page.locator("#balance")).to_have_text("$102")
    state = ledger.state()
    for rows, expected, attr in (
        (attempts, [p["id"] for p in state["payments"]], "id"),
        (entries, [e["ref"] for e in state["entries"]], "data-ref"),
    ):
        actual = rows.evaluate_all("(rows, name) => rows.map(row => row.getAttribute(name))", attr)
        if expected != actual:
            raise AssertionError((expected, actual))
    expect(attempts.first.get_by_role("group", name="Платёж")).to_have_count(1)
    expect(page.locator("#order-A").get_by_role("group", name="Заказ A")).to_have_count(1)
    if page.evaluate("document.documentElement.scrollWidth > innerWidth"):
        raise AssertionError("Horizontal overflow")

    race = page.locator("#race")
    race.focus()
    page.keyboard.press("Enter")
    expect(race).to_be_hidden()
    expect(page.locator("#catalog-title")).to_be_focused()


def verify_refresh(page, url, db):
    # No timer polls while the two manual refreshes are in flight.
    page.clock.install(time=1_700_000_000)
    page.clock.pause_at(1_700_000_060)
    page.goto(url)
    sync = page.locator("#sync")
    expect(sync).to_have_text("Данные актуальны")
    pending = db.start(100, "overlap-read")
    older = db.state()
    db.settle(pending["id"], "succeed")
    newer = db.state()

    # The second GET reads first, but arrives last. Use actual ledger
    # snapshots and control only their delivery to the refresh handler.
    page.evaluate("""async ([older, newer]) => {
        const original = window.fetch;
        let release;
        const delayed = new Promise(resolve => { release = resolve; });
        const responses = [Response.json(newer), delayed];
        window.fetch = () => responses.shift();
        try {
            const first = refresh();
            const second = refresh();
            await first;
            release(Response.json(older));
            await second;
        } finally {
            window.fetch = original;
        }
    }""", [older, newer])
    expect(sync).to_have_attribute("data-revision", str(newer["revision"]))
    expect(sync).to_have_text("Данные актуальны", timeout=1000)
    expect(page.locator("#offline")).to_be_hidden()

    # A snapshot already behind at dispatch is not a normal overlap.
    page.route("**/api/state", lambda route: route.fulfill(json=older), times=1)
    page.evaluate("refresh()")
    expect(page.locator("#offline")).to_be_visible()
    expect(sync).to_have_attribute("data-revision", str(newer["revision"]))
    page.evaluate("refresh()")
    expect(sync).to_have_text("Данные актуальны")

    # A subsequent failed request still needs to warn the buyer.
    page.route("**/api/state", lambda route: route.abort(), times=1)
    page.evaluate("refresh()")
    expect(sync).to_have_text("Нет связи")
    page.evaluate("refresh()")
    expect(sync).to_have_text("Данные актуальны")


def main():
    with TemporaryDirectory() as tmp, sync_playwright() as runner:
        db = Ledger(Path(tmp) / "history.sqlite3")
        with make_server(db, 0) as server:
            thread = Thread(target=server.serve_forever, args=(0.02,))
            thread.start()
            try:
                browser = runner.chromium.launch(executable_path=os.getenv("CHROMIUM"))
                page = browser.new_page(viewport={"width": 320, "height": 700})
                url = f"http://127.0.0.1:{server.server_port}/"
                verify(page, url, db)
                page.close()
                verify_refresh(browser.new_page(), url, db)
                browser.close()
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    main()
    print("History checks passed")
