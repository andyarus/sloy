"""Run against a fresh database: python qa/browser.py http://127.0.0.1:8000.

Requires Playwright for Python and Chromium (set CHROMIUM to override).
Intercepted writes reach the real server and lose their replies.
"""

import argparse
import os

from playwright.sync_api import expect, sync_playwright


def check_layout(page):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    expect(page.locator("#balance")).to_be_visible()


def start(page, amount):
    page.get_by_label("Сумма в долларах США").fill(amount)
    page.get_by_role("button", name="Пополнить", exact=True).click()


def test_shop(url, browser):
    errors = []
    pc = browser.new_context(viewport={"width": 1360, "height": 900})
    phone = browser.new_context(viewport={"width": 375, "height": 812})
    for context in (pc, phone):
        context.on("page", lambda page: page.on("pageerror", lambda exc: errors.append(str(exc))))
    shop, mobile = pc.new_page(), phone.new_page()

    def unavailable(route):
        route.abort()

    shop.route("**/api/state", unavailable)
    shop.goto(url)
    expect(shop.locator("#offline")).to_be_visible()
    expect(shop.locator("#race")).to_be_disabled()
    shop.unroute("**/api/state", unavailable)
    shop.locator("#refresh").click()
    mobile.goto(url)
    expect(shop.locator("#balance")).to_have_text("$0")
    check_layout(shop)
    check_layout(mobile)
    start(shop, "0.001")
    expect(shop.locator("#amount-error")).to_be_visible()

    # The first creation succeeded. Recover its identity even after closing the page.
    def lose_reply(route):
        assert route.fetch().ok
        route.abort()

    shop.route("**/api/payments", lose_reply, times=1)
    start(shop, "60")
    expect(shop.locator("#retry")).to_be_visible()
    shop.close()
    shop = pc.new_page()
    shop.goto(url)
    # A changed amount in the new form must never replace a retry's amount.
    shop.locator("#amount").fill("10")
    shop.locator("#retry").click()
    expect(shop.locator("#retry")).to_have_count(0)
    attempts = shop.locator("#payments > li")
    expect(attempts).to_have_count(1)
    expect(attempts.first.locator(".status")).to_have_text("В обработке")
    expect(shop.locator("#balance")).to_have_text("$0")
    confirm = attempts.first.get_by_role("button", name="Подтвердить", exact=True)
    confirm.focus()
    shop.keyboard.press("Enter")
    expect(shop.locator("#balance")).to_have_text("$60")
    attempts.first.get_by_role("button", name="Повторить подтверждение").click()
    expect(shop.locator('#results > [data-outcome="succeeded"]')).to_have_count(2)
    mobile.reload()
    expect(mobile.locator("#payments .status")).to_have_text("Зачислено")
    expect(mobile.locator("#balance")).to_have_text("$60")

    start(shop, "12,35")
    expect(attempts.first).to_contain_text("$12.35")
    attempts.first.get_by_role("button", name="Отклонить").click()
    expect(attempts.first.locator(".status")).to_have_text("Отклонено")
    shop.reload()
    expect(attempts.first.locator(".status")).to_have_text("Отклонено")
    expect(shop.locator("#balance")).to_have_text("$60")
    start(shop, "40")
    confirm.click()
    expect(shop.locator("#balance")).to_have_text("$100")

    # Two different orders compete. Don't assume which order wins.
    shop.locator("#race").click()
    expect(shop.locator('#results > [data-outcome="insufficient"]')).to_contain_text(
        "Недостаточно средств"
    )
    expect(shop.locator("#balance")).to_have_text("$20")
    expect(mobile.locator("#balance")).to_have_text("$20", timeout=10_000)
    winner = shop.locator('#results > [data-outcome="paid"]').get_attribute("data-id")
    assert winner in ("A", "B")
    other = "B" if winner == "A" else "A"
    paid = shop.locator(f"#order-{winner}")
    expect(paid.locator(".status")).to_have_text("Оплачен")
    paid.get_by_role("button", name="Повторить оплату").click()
    expect(shop.locator('#results > [data-outcome="paid"]')).to_have_count(2)
    expect(shop.locator('#entries > [data-kind="debit"]')).to_have_count(1)
    shop.once("dialog", lambda dialog: dialog.dismiss())
    paid.get_by_role("button", name="Отменить заказ").click()
    expect(paid.locator(".status")).to_have_text("Оплачен")
    shop.once("dialog", lambda dialog: dialog.accept())
    paid.get_by_role("button", name="Отменить заказ").click()
    expect(shop.locator("#balance")).to_have_text("$100")
    mobile.locator("#refresh").click()
    closed = mobile.locator(f"#order-{winner}")
    closed.get_by_role("button", name="Повторить отмену").click()
    expect(mobile.locator('#results > [data-outcome="refunded"]')).to_have_count(1)
    expect(closed.locator(".status")).to_have_text("Возвращён")
    expect(mobile.locator("#balance")).to_have_text("$100")

    second = mobile.locator(f"#order-{other}")
    mobile.route(f"**/api/orders/{other}/pay", lose_reply, times=1)
    second.locator('[data-action="pay"]').click()
    expect(mobile.locator('#results > [data-outcome="unknown"]')).to_contain_text("Ответ не получен")
    second.get_by_role("button", name="Повторить оплату").click()
    expect(mobile.locator('#results > [data-outcome="paid"]')).to_have_count(1)
    # The second tap on Pay can land on the newly inserted Deliver button.
    delivery = second.get_by_role("button", name="Получить издание")
    mobile.once("dialog", lambda dialog: dialog.dismiss())
    delivery.click()
    mobile.locator("#refresh").click()
    expect(second.locator(".status")).to_have_text("Оплачен")
    actual = mobile.request.get(url.rstrip("/") + "/api/state").json()["orders"]
    assert {order["id"]: order["status"] for order in actual}[other] == "paid"
    mobile.once("dialog", lambda dialog: dialog.accept())
    delivery.click()
    expect(second.locator(".status")).to_have_text("Выдан")
    expect(second.locator('[data-action="cancel"]')).to_have_count(0)
    expect(mobile.locator("#balance")).to_have_text("$20")
    expect(mobile.locator("#payments > li")).to_have_count(3)
    shop.locator("#refresh").click()
    previous = shop.locator(f"#order-{other}")
    expect(previous.locator(".status")).to_have_text("Выдан")
    expect(previous.locator(".note")).not_to_contain_text("Пополните кошелёк", timeout=1200)
    history = mobile.locator("#entries > li")
    expect(history).to_have_count(5)
    assert history.evaluate_all("items => items.map(item => item.dataset.kind)") == [
        "debit", "refund", "debit", "credit", "credit"
    ]
    # Hold both real writes and make cancellation reach the server first.
    # The later accepted payment reaches the browser before the refusal.
    held = {}

    def reverse(route):
        held[route.request.url.rsplit("/", 1)[-1]] = route
        if len(held) == 2:
            cancel = held["cancel"].fetch()
            pay = held["pay"].fetch()
            held["pay"].fulfill(response=pay)
            held["cancel"].fulfill(response=cancel)

    shop.route("**/api/orders/C/*", reverse)
    last = shop.locator("#order-C")
    last.locator('[data-action="race"]').click()
    expect(last.locator(".status")).to_have_text("Оплачен")
    expect(last.locator(".note")).to_contain_text("до оплаты")
    expect(shop.locator("#balance")).to_have_text("$0")
    expect(shop.locator('#entries [data-ref="C"]')).to_have_count(1)
    mobile.locator("#refresh").click()
    mobile.once("dialog", lambda dialog: dialog.accept())
    mobile.locator('#order-C [data-action="cancel"]').click()
    expect(mobile.locator("#balance")).to_have_text("$20")
    expect(mobile.locator('#entries [data-ref="C"]')).to_have_count(2)
    check_layout(mobile)
    mobile.set_viewport_size({"width": 320, "height": 640})
    check_layout(mobile)
    assert not errors, errors
    phone.close()
    pc.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    with sync_playwright() as runner:
        browser = runner.chromium.launch(executable_path=os.getenv("CHROMIUM"))
        test_shop(parser.parse_args().url, browser)
        browser.close()
    print("Browser checks passed")
