"""WHMCS / 搬瓦工 / Hetzner 拍卖机 Provider 单元测试。"""
from __future__ import annotations

from types import SimpleNamespace

from app.providers.bandwagon import BandwagonProvider
from app.providers.hetzner_auction import HetznerAuctionProvider
from app.providers.registry import list_providers
from app.providers.whmcs import WHMCSProvider


def test_registry_contains_new_providers():
    names = list_providers()
    for p in ("oracle", "dmit", "bandwagon", "wap", "hetzner_auction", "whmcs"):
        assert p in names


def test_whmcs_parse_cookies_all_formats():
    url = "https://www.dmit.io/cart.php?a=add&pid=1"
    # header string
    c1 = WHMCSProvider._parse_cookies("WHMCSxyz=abc123; lang=en", url)
    assert len(c1) == 2 and c1[0]["domain"] == "www.dmit.io"
    # JSON string
    c2 = WHMCSProvider._parse_cookies('[{"name":"sid","value":"1","domain":"dmit.io","path":"/"}]', url)
    assert len(c2) == 1 and c2[0]["name"] == "sid"
    # list[dict]
    c3 = WHMCSProvider._parse_cookies([{"name": "k", "value": "v"}], url)
    assert len(c3) == 1


def test_whmcs_check_http_response_classification():
    wp = WHMCSProvider()
    for code, text, final_url, keyword in (
        (429, "too many requests", "https://shop.test/p", "429"),
        (403, "Just a moment...", "https://shop.test/p", "Cloudflare"),
        (200, "<html>login</html>", "https://shop.test/login.php", "登录态"),
    ):
        try:
            wp._check_http_response(code, text, "https://shop.test/p", final_url)
            assert False, f"expected error for {code}/{final_url}"
        except RuntimeError as exc:
            assert keyword in str(exc)


def test_whmcs_analyze_detail_strips_scripts_checks_stock_and_price():
    wp = WHMCSProvider()
    # script 里含 add to cart 不能误报
    html_oos = """
    <html><body>
      <script>var btn = "Add to Cart";</script>
      <div class="box">0 Available</div>
    </body></html>
    """
    in_stock, _, meta = wp._analyze_detail(html_oos, {"css_selector": ".box"})
    assert in_stock is False and meta["stock_count"] == 0

    # 价格超上限拦截
    html_pricey = '<div class="box">3 Available · $99.00 USD · Add to Cart</div>'
    in_stock, reason, _ = wp._analyze_detail(html_pricey, {"css_selector": ".box", "max_price": 40})
    assert in_stock is False and "超过上限" in reason

    # 正常有货 + 价格合格
    html_ok = '<div class="box">2 Available · $29.90 USD · Add to Cart</div>'
    in_stock, _, meta = wp._analyze_detail(html_ok, {"css_selector": ".box", "max_price": 40})
    assert in_stock is True and meta["stock_count"] == 2 and meta["price"] == 29.9


def test_whmcs_invoice_extraction_and_captcha_detection():
    assert WHMCSProvider._has_captcha('<div class="cf-turnstile"></div>') is True
    assert WHMCSProvider._has_captcha('<div class="normal">ok</div>') is False
    inv_id, inv_url = WHMCSProvider._extract_invoice(
        "https://shop.test/cart.php?a=complete",
        '<a href="viewinvoice.php?id=98765">View Invoice</a>',
    )
    assert inv_id == "98765"
    assert inv_url == "https://shop.test/viewinvoice.php?id=98765"


def test_whmcs_attempt_marks_won_when_invoice_locked(monkeypatch):
    wp = WHMCSProvider()
    monkeypatch.setattr(wp, "fetch_html", lambda task, creds: ("<div>Add to Cart · $19.99</div>", task.config["url"]))
    monkeypatch.setattr(wp, "try_lock", lambda task, creds: {
        "status": "locked",
        "invoice_id": "555",
        "invoice_url": "https://shop.test/viewinvoice.php?id=555",
        "cart_url": "https://shop.test/cart.php?a=complete",
    })
    task = SimpleNamespace(id=1, config={"url": "https://shop.test/cart.php?a=add&pid=9", "auto_lock": True, "promocode": "SAVE10"})
    res = wp.attempt(task, SimpleNamespace(id=1), {})
    assert res.won is True
    assert res.detail["invoice_id"] == "555"
    assert res.detail["action_url"] == "https://shop.test/viewinvoice.php?id=555"


def test_bandwagon_validate_and_hetzner_filter():
    bwh = BandwagonProvider()
    assert bwh.validate({"url": "https://bwh81.net/cart.php?a=add&pid=100"})[0] is True
    assert bwh.validate({"url": "https://example.com/cart"})[0] is False

    servers = [
        {"id": 1, "price": 29.0, "setup_price": 0, "ram_size": 64, "hdd_size": 1000, "hdd_count": 2, "hdd_arr": ["2x 1 TB NVMe"], "cpu": "AMD Ryzen 5 3600", "datacenter": "FSN1-DC14", "is_ecc": True},
        {"id": 2, "price": 45.0, "setup_price": 0, "ram_size": 64, "hdd_size": 2000, "hdd_count": 1, "hdd_arr": ["2 TB NVMe"], "cpu": "AMD Ryzen 7", "datacenter": "NBG1", "is_ecc": False},
        {"id": 3, "price": 25.0, "setup_price": 39.0, "ram_size": 64, "hdd_size": 2000, "hdd_count": 1, "hdd_arr": ["2 TB HDD"], "cpu": "Intel i7", "datacenter": "HEL1", "is_ecc": False},
    ]
    matched = HetznerAuctionProvider.filter_servers(servers, {
        "max_price_eur": 35,
        "min_ram_gb": 32,
        "min_disk_gb": 1500,
        "disk_type": "nvme",
        "require_ecc": True,
        "exclude_setup_fee": True,
        "datacenter": "FSN",
    })
    assert [m["id"] for m in matched] == [1]
