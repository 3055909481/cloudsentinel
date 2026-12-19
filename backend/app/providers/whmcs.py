"""通用 WHMCS 补货 Provider。

覆盖绝大多数 WHMCS 商家（搬瓦工、VMISS、ZgoCloud、以及 WAP 等）。
两级检测策略：
  1) 轻量 HTTP：requests/httpx 抓页面，按"缺货关键词"和"有货关键词"判断，秒级、低成本。
  2) 浏览器模式：命中 Cloudflare 质询时，用 Playwright 持久化上下文渲染页面，
     并保留 noVNC 人工接管入口（由前端 noVNC 面板访问 CDP 端口）。
检测到有货后：默认只通知（发付款链接）；若配置 auto_lock 则尝试自动加入购物车锁单。
"""
from __future__ import annotations

import json
import re
import secrets
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup

from ..events import emit
from ..models import Account, Task
from .base import AttemptResult, BaseProvider, SpecOption

CF_CHALLENGE_MARKERS = (
    "just a moment",
    "cf-browser-verification",
    "challenge-platform",
    "attention required! | cloudflare",
    "checking your browser before accessing",
)
CAPTCHA_MARKERS = (
    "cf-turnstile",
    "challenges.cloudflare.com/turnstile",
    "hcaptcha.com",
    "g-recaptcha",
    "recaptcha/api.js",
)

DEFAULT_OOS_KEYWORDS = [
    "out of stock", "sold out", "缺货", "售罄", "暂时无货", "out of stock permanently",
    "unavailable", "无货", "缺貨中",
]
DEFAULT_IN_KEYWORDS = ["add to cart", "加入购物车", "加入購物車", "立即购买", "in stock", "order now"]


class WHMCSProvider(BaseProvider):
    type = "whmcs"
    label = "通用 WHMCS 补货监控"
    default_interval = 120

    def spec_options(self) -> list[SpecOption]:
        return [
            SpecOption("http", "轻量 HTTP 检测（优先 curl_cffi 过基础 CF）"),
            SpecOption("flaresolverr", "FlareSolverr 远程过盾（低内存）"),
            SpecOption("browser", "浏览器渲染（本地 Playwright）"),
            SpecOption("browser+lock", "浏览器 + 自动锁单"),
        ]

    def config_fields(self) -> list[dict[str, Any]]:
        return [
            {"key": "url", "label": "商品页 URL", "type": "text", "placeholder": "https://..."},
            {"key": "mode", "label": "检测模式", "type": "select", "options": [s.__dict__ for s in self.spec_options()]},
            {"key": "css_selector", "label": "限定监测区域 CSS 选择器（可选，防误报）", "type": "text", "placeholder": "如 .product-info, #order-boxes"},
            {"key": "max_price", "label": "最高价格上限（可选，0=不限制）", "type": "number", "default": 0},
            {"key": "promocode", "label": "优惠码（可选，自动拼入购买链接）", "type": "text"},
            {"key": "billingcycle", "label": "账单周期（可选，如 annually / monthly）", "type": "text"},
            {"key": "oos_keywords", "label": "缺货关键词（逗号分隔，留空用默认）", "type": "text"},
            {"key": "in_keywords", "label": "有货关键词（逗号分隔，留空用默认）", "type": "text"},
            {"key": "proxy", "label": "代理 URL（可选）", "type": "text"},
            {"key": "flaresolverr_url", "label": "FlareSolverr 地址（可选，远程过盾）", "type": "text", "placeholder": "http://flaresolverr:8191/v1"},
            {"key": "notify_mode", "label": "通知模式", "type": "select", "default": "edge", "options": [
                {"value": "edge", "label": "边沿触发（缺货→有货立即推，推荐）"},
                {"value": "cooldown", "label": "固定冷却"},
            ]},
            {"key": "cooldown_sec", "label": "通知冷却（秒，防重复推送）", "type": "number", "default": 86400},
            {"key": "auto_lock", "label": "有货时自动锁单（生成未付账单，不自动付款）", "type": "switch", "default": False},
            {"key": "hostname", "label": "锁单主机名（可选）", "type": "text", "placeholder": "vps.local"},
            {"key": "root_password", "label": "锁单 Root 密码（可选，留空随机生成）", "type": "text"},
        ]

    def validate(self, config: dict[str, Any]) -> tuple[bool, str]:
        url = config.get("url", "")
        if not url.startswith("http"):
            return False, "请填写有效的商品页 URL"
        return True, ""

    @staticmethod
    def _keywords(cfg: dict[str, Any], key: str, default: list[str]) -> list[str]:
        raw = cfg.get(key)
        if isinstance(raw, str) and raw.strip():
            return [x.strip() for x in raw.split(",") if x.strip()]
        if isinstance(raw, list) and raw:
            return [str(x) for x in raw]
        return default

    @staticmethod
    def _parse_cookies(raw: Any, url: str) -> list[dict[str, Any]]:
        """将 Cookie 凭证统一解析为 Playwright add_cookies() 所需格式。

        兼容：list[dict]、JSON 字符串、以及 "a=1; b=2" 请求头字符串。
        """
        if not raw:
            return []
        if isinstance(raw, list):
            return [c for c in raw if isinstance(c, dict) and c.get("name") and c.get("value") is not None]
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                return []
            if text.startswith("["):
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, list):
                        return [c for c in parsed if isinstance(c, dict) and c.get("name") and c.get("value") is not None]
                except json.JSONDecodeError:
                    pass
            domain = urlparse(url).hostname or ""
            out: list[dict[str, Any]] = []
            for pair in text.split(";"):
                if "=" not in pair:
                    continue
                k, v = pair.split("=", 1)
                name, value = k.strip(), v.strip()
                if name and domain:
                    out.append({"name": name, "value": value, "domain": domain, "path": "/"})
            return out
        return []

    @staticmethod
    def _build_action_url(url: str, promocode: str = "", billingcycle: str = "") -> str:
        """为购买/通知链接追加优惠码与账单周期参数。"""
        if not url or (not promocode and not billingcycle):
            return url
        parts = urlparse(url)
        q = dict(parse_qsl(parts.query, keep_blank_values=True))
        if promocode and "promocode" not in q:
            q["promocode"] = promocode.strip()
        if billingcycle and "billingcycle" not in q:
            q["billingcycle"] = billingcycle.strip()
        return urlunparse(parts._replace(query=urlencode(q)))

    @staticmethod
    def _check_http_response(status_code: int, text: str, request_url: str, final_url: str) -> None:
        """统一 HTTP 响应状态分流：区分限流、CF/WAF 拦截、登录态失效。"""
        low = (text or "").lower()
        if status_code == 429:
            raise RuntimeError(f"HTTP 429 限流：{request_url}")
        if status_code in (403, 503) or any(m in low for m in CF_CHALLENGE_MARKERS):
            raise RuntimeError(f"命中 Cloudflare/WAF 拦截 (HTTP {status_code})，请切换 FlareSolverr/浏览器模式或配置代理/Cookie")
        if status_code >= 400:
            raise RuntimeError(f"HTTP 请求失败 (HTTP {status_code})")
        # 登录态失效检测：目标并非登录页却被重定向到 login
        req_l = (request_url or "").lower()
        fin_l = (final_url or "").lower()
        if "login" not in req_l and ("login.php" in fin_l or "action=login" in fin_l or "clientarea.php" in fin_l):
            raise RuntimeError("登录态已失效（被重定向至登录页），请重新导入 Cookie")

    def _fetch_via_http(self, url: str, proxy: str | None, parsed_cookies: list[dict[str, Any]]) -> tuple[str, str]:
        """优先使用 curl_cffi 模拟 Chrome TLS 指纹，未安装时回退 httpx。"""
        cookie_dict = {c["name"]: str(c["value"]) for c in parsed_cookies if c.get("name")}
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
        }
        try:
            from curl_cffi import requests as cffi_requests

            proxies = {"http": proxy, "https": proxy} if proxy else None
            with cffi_requests.Session(impersonate="chrome") as session:
                resp = session.get(
                    url,
                    timeout=20,
                    allow_redirects=True,
                    proxies=proxies,
                    cookies=cookie_dict or None,
                    headers=headers,
                )
                final_url = str(resp.url)
                self._check_http_response(resp.status_code, resp.text, url, final_url)
                return resp.text, final_url
        except ImportError:
            pass
        with httpx.Client(
            timeout=20,
            follow_redirects=True,
            proxy=proxy,
            cookies=cookie_dict or None,
            headers=headers,
        ) as client:
            resp = client.get(url)
            final_url = str(resp.url)
            self._check_http_response(resp.status_code, resp.text, url, final_url)
            return resp.text, final_url

    def _fetch_via_flaresolverr(
        self,
        url: str,
        endpoint: str,
        proxy: str | None,
        parsed_cookies: list[dict[str, Any]],
    ) -> tuple[str, str]:
        """通过外部 FlareSolverr 服务远程渲染过盾，降低本容器内存占用。"""
        if not endpoint:
            raise RuntimeError("未配置 FlareSolverr 地址（flaresolverr_url）")
        payload: dict[str, Any] = {"cmd": "request.get", "url": url, "maxTimeout": 45000}
        if proxy:
            payload["proxy"] = {"url": proxy}
        if parsed_cookies:
            payload["cookies"] = [{"name": c["name"], "value": str(c["value"])} for c in parsed_cookies if c.get("name")]
        resp = httpx.post(endpoint, json=payload, timeout=55)
        if resp.status_code >= 400:
            raise RuntimeError(f"FlareSolverr 调用失败 (HTTP {resp.status_code})：{resp.text[:160]}")
        data = resp.json()
        if data.get("status") != "ok":
            raise RuntimeError(f"FlareSolverr 返回异常：{str(data.get('message') or data)[:180]}")
        sol = data.get("solution") or {}
        html = sol.get("response") or ""
        final_url = sol.get("url") or url
        status = int(sol.get("status") or 200)
        self._check_http_response(status, html, url, final_url)
        return html, final_url

    def fetch_html(self, task: Task, credentials: dict[str, Any]) -> tuple[str, str]:
        """返回 (html, 最终URL)。支持 HTTP(curl_cffi)、FlareSolverr 与本地浏览器三种模式。"""
        cfg = task.config
        mode = cfg.get("mode", "http")
        url = cfg["url"]
        proxy = cfg.get("proxy") or credentials.get("proxy") or None
        parsed_cookies = self._parse_cookies(credentials.get("cookies"), url)
        if mode in ("http", "http+lock"):
            return self._fetch_via_http(url, proxy, parsed_cookies)
        if mode == "flaresolverr":
            endpoint = (cfg.get("flaresolverr_url") or credentials.get("flaresolverr_url") or "").strip()
            return self._fetch_via_flaresolverr(url, endpoint, proxy, parsed_cookies)
        # 浏览器模式
        from playwright.sync_api import sync_playwright

        user_data_dir = (credentials.get("browser_profile") or "").strip()
        with sync_playwright() as p:
            ctx_args: dict[str, Any] = {}
            if proxy:
                ctx_args["proxy"] = {"server": proxy}
            if user_data_dir:
                context = p.chromium.launch_persistent_context(
                    user_data_dir, headless=True, args=["--no-sandbox"], **ctx_args
                )
                browser = None
            else:
                browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
                context = browser.new_context(**ctx_args)
            if parsed_cookies:
                context.add_cookies(parsed_cookies)
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3000)
            html = page.content()
            final_url = page.url
            context.close()
            if browser is not None:
                browser.close()
            return html, final_url

    @staticmethod
    def _extract_stock_count(visible: str) -> int | None:
        m = re.search(r"(\d+)\s*(?:available|in stock|remaining|可用|剩余|件有货)", visible, re.I)
        if not m:
            m = re.search(r"(?:仅剩|剩余|库存)\s*[:：]?\s*(\d+)", visible, re.I)
        return int(m.group(1)) if m else None

    @staticmethod
    def _extract_price(visible: str) -> float | None:
        m = re.search(r"(?:[$€£¥]|usd|eur|gbp|cny|rmb)\s*(\d+(?:\.\d{1,2})?)", visible, re.I)
        if not m:
            m = re.search(r"(\d+(?:\.\d{1,2})?)\s*(?:usd|eur|gbp|cny|rmb)", visible, re.I)
        try:
            return float(m.group(1)) if m else None
        except (TypeError, ValueError):
            return None

    def _analyze_detail(self, html: str, cfg: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        """结构化解析库存：支持 CSS 选择器限定、库存数字识别、价格上限校验。"""
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        meta: dict[str, Any] = {}
        selector = str(cfg.get("css_selector") or "").strip()
        scope_text = ""
        if selector:
            nodes = soup.select(selector)
            if nodes:
                scope_text = " ".join(n.get_text(" ", strip=True) for n in nodes)
                meta["css_matched"] = len(nodes)
            else:
                meta["css_matched"] = 0
        visible = (scope_text or soup.get_text(" ", strip=True)).lower()

        stock_count = self._extract_stock_count(visible)
        if stock_count is not None:
            meta["stock_count"] = stock_count
            if stock_count == 0:
                return False, "检测到库存数量为 0", meta

        price = self._extract_price(visible)
        if price is not None:
            meta["price"] = price
        try:
            max_price = float(cfg.get("max_price") or 0)
        except (TypeError, ValueError):
            max_price = 0.0

        oos = self._keywords(cfg, "oos_keywords", DEFAULT_OOS_KEYWORDS)
        in_kw = self._keywords(cfg, "in_keywords", DEFAULT_IN_KEYWORDS)
        hit_oos = [k for k in oos if k.lower() in visible]
        hit_in = [k for k in in_kw if k.lower() in visible]
        if hit_oos:
            return False, f"命中缺货关键词：{', '.join(hit_oos[:3])}", meta
        if max_price > 0 and price is not None and price > max_price:
            return False, f"检测到价格 {price:g} 超过上限 {max_price:g}，已忽略", meta
        if stock_count is not None and stock_count > 0:
            return True, f"检测到剩余库存 {stock_count}" + (f"（参考价 {price:g}）" if price is not None else ""), meta
        if hit_in:
            return True, f"命中有货关键词：{', '.join(hit_in[:3])}" + (f"（参考价 {price:g}）" if price is not None else ""), meta
        # 兜底：存在购物车表单且无缺货标记
        if re.search(r'<form[^>]*id=["\']productForm["\']', html, re.I):
            return True, "检测到购物车表单且无缺货标记", meta
        return False, "未检测到明确库存信号", meta

    def analyze(self, html: str, cfg: dict[str, Any]) -> tuple[bool, str]:
        """返回 (是否有货, 判定说明)。保留 2 元组签名兼容子类。"""
        in_stock, reason, _ = self._analyze_detail(html, cfg)
        return in_stock, reason

    def attempt(self, task: Task, account: Account, credentials: dict[str, Any]) -> AttemptResult:
        if not self.validate(task.config)[0]:
            return AttemptResult(ok=False, message=self.validate(task.config)[1])
        try:
            html, final_url = self.fetch_html(task, credentials)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)[:200]
            kind = "rate_limit" if "429" in msg else "unknown"
            return AttemptResult(ok=False, message=f"抓取失败：{msg}", kind=kind)
        in_stock, reason, meta = self._analyze_detail(html, task.config)
        cfg = task.config
        action_url = self._build_action_url(
            cfg["url"],
            str(cfg.get("promocode") or ""),
            str(cfg.get("billingcycle") or ""),
        )
        detail = {"url": cfg["url"], "action_url": action_url, "reason": reason, "final_url": final_url, **meta}
        if not in_stock:
            return AttemptResult(ok=True, in_stock=False, message=reason, detail=detail)

        # 有货：默认只通知；auto_lock 时尝试锁单（仅生成未付账单，绝不自动付款）
        won = False
        msg = f"检测到有货：{reason}"
        if cfg.get("auto_lock") or cfg.get("mode") in ("browser+lock",):
            lock_result = self.try_lock(task, credentials)
            detail["lock"] = lock_result
            if lock_result.get("status") == "locked":
                won = True
                inv_id = lock_result.get("invoice_id") or ""
                if lock_result.get("invoice_url"):
                    detail["invoice_url"] = lock_result["invoice_url"]
                    detail["action_url"] = lock_result["invoice_url"]
                if inv_id:
                    detail["invoice_id"] = inv_id
                msg = f"已自动锁单（未付账单 #{inv_id or '待确认'}），请尽快付款"
        return AttemptResult(
            ok=True,
            in_stock=True,
            won=won,
            message=msg,
            detail=detail,
            acquisition={
                "shape": cfg.get("plan") or cfg.get("product_name", "WHMCS 补货"),
                "region": "",
                "identifier": detail.get("invoice_id") or cfg["url"],
                "detail": detail,
            },
        )

    @classmethod
    def _has_captcha(cls, html: str) -> bool:
        low = (html or "").lower()
        return any(m in low for m in CAPTCHA_MARKERS)

    @staticmethod
    def _is_login_page(url: str) -> bool:
        low = (url or "").lower()
        return "login.php" in low or "action=login" in low

    @staticmethod
    def _extract_invoice(url: str, html: str) -> tuple[str, str]:
        """从跳转 URL 或页面 HTML 中提取 WHMCS 未付账单号与链接。"""
        m = re.search(r"(https?://[^\s\"'<>]*viewinvoice\.php\?id=(\d+))", url or "", re.I)
        if m:
            return m.group(2), m.group(1)
        m = re.search(r"(https?://[^\s\"'<>]*viewinvoice\.php\?id=(\d+))", html or "", re.I)
        if m:
            return m.group(2), m.group(1)
        m_rel = re.search(r"viewinvoice\.php\?id=(\d+)", html or "", re.I)
        if m_rel:
            inv_id = m_rel.group(1)
            parts = urlparse(url or "")
            base = f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""
            inv_url = f"{base}/viewinvoice.php?id={inv_id}" if base else f"viewinvoice.php?id={inv_id}"
            return inv_id, inv_url
        return "", ""

    def _visible_price(self, html: str) -> float | None:
        soup = BeautifulSoup(html or "", "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        return self._extract_price(soup.get_text(" ", strip=True).lower())

    def try_lock(self, task: Task, credentials: dict[str, Any]) -> dict[str, Any]:
        """自动加购并提交结账生成未付账单（Unpaid Invoice）。

        安全护栏：
          1) 遇 CAPTCHA / 人机验证立即中止并返回 captcha_required（绝不绕过）；
          2) 被重定向到登录页立即中止并返回 login_required；
          3) 金额超过 max_price 立即中止并返回 price_exceeded；
          4) 只锁单不自动付款。
        """
        try:
            from playwright.sync_api import sync_playwright

            cfg = task.config
            target_url = self._build_action_url(
                cfg["url"],
                str(cfg.get("promocode") or ""),
                str(cfg.get("billingcycle") or ""),
            )
            proxy = cfg.get("proxy") or credentials.get("proxy") or None
            user_data_dir = (credentials.get("browser_profile") or "").strip()
            parsed_cookies = self._parse_cookies(credentials.get("cookies"), target_url)
            try:
                max_price = float(cfg.get("max_price") or 0)
            except (TypeError, ValueError):
                max_price = 0.0
            hostname = str(cfg.get("hostname") or "vps.local").strip()
            root_pw = str(cfg.get("root_password") or "").strip() or secrets.token_urlsafe(12)
            promocode = str(cfg.get("promocode") or "").strip()

            with sync_playwright() as p:
                ctx_args: dict[str, Any] = {}
                if proxy:
                    ctx_args["proxy"] = {"server": proxy}
                if user_data_dir:
                    context = p.chromium.launch_persistent_context(
                        user_data_dir, headless=True, args=["--no-sandbox"], **ctx_args
                    )
                    browser = None
                else:
                    browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
                    context = browser.new_context(**ctx_args)
                try:
                    if parsed_cookies:
                        context.add_cookies(parsed_cookies)
                    page = context.new_page()
                    page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(1500)

                    html = page.content()
                    if self._is_login_page(page.url):
                        emit("warning", "自动锁单中止：登录态失效，请重新导入 Cookie", provider=self.type, task_id=task.id)
                        return {"status": "login_required", "cart_url": page.url}
                    if self._has_captcha(html):
                        emit("warning", "自动锁单中止：检测到人机验证，请人工打开链接完成下单", provider=self.type, task_id=task.id)
                        return {"status": "captcha_required", "cart_url": page.url}
                    if max_price > 0:
                        price = self._visible_price(html)
                        if price is not None and price > max_price:
                            emit("warning", f"自动锁单中止：价格 {price:g} 超过上限 {max_price:g}", provider=self.type, task_id=task.id)
                            return {"status": "price_exceeded", "price": price, "max_price": max_price, "cart_url": page.url}

                    # 尝试填写主机名/密码/优惠码（可见时才填）
                    for sel, val in (
                        ('input[name="hostname"]', hostname),
                        ('input[name="rootpw"]', root_pw),
                        ('input[name="promocode"]', promocode),
                    ):
                        if not val:
                            continue
                        try:
                            loc = page.locator(sel).first
                            if loc.is_visible(timeout=500):
                                loc.fill(val)
                        except Exception:  # noqa: BLE001
                            continue

                    # 阶段 A：加入购物车 / 配置页继续
                    for selector in [
                        "#btnCompleteProductConfig",
                        'input[type="submit"][value*="Continue"]',
                        'button[type="submit"]',
                        'input[type="submit"][value*="Cart"]',
                        "#productForm button",
                    ]:
                        try:
                            page.click(selector, timeout=2000)
                            break
                        except Exception:  # noqa: BLE001
                            continue
                    page.wait_for_timeout(1500)

                    # 阶段 B：结账页复核验证码、登录态与价格
                    html = page.content()
                    if self._is_login_page(page.url):
                        return {"status": "login_required", "cart_url": page.url}
                    if self._has_captcha(html):
                        return {"status": "captcha_required", "cart_url": page.url}
                    if max_price > 0:
                        price = self._visible_price(html)
                        if price is not None and price > max_price:
                            return {"status": "price_exceeded", "price": price, "max_price": max_price, "cart_url": page.url}

                    # 勾选服务条款并提交订单（生成未付账单）
                    for tos_sel in ['input[name="accepttos"]', "#accepttos"]:
                        try:
                            loc = page.locator(tos_sel).first
                            if loc.is_visible(timeout=500):
                                loc.check()
                                break
                        except Exception:  # noqa: BLE001
                            continue

                    for order_sel in [
                        "#btnCompleteOrder",
                        'button[id*="CompleteOrder"]',
                        'input[type="submit"][value*="Complete Order"]',
                    ]:
                        try:
                            page.click(order_sel, timeout=2000)
                            break
                        except Exception:  # noqa: BLE001
                            continue
                    page.wait_for_timeout(2000)

                    final_url = page.url
                    final_html = page.content()
                    inv_id, inv_url = self._extract_invoice(final_url, final_html)
                    if inv_id or inv_url:
                        emit("success", f"已自动锁单生成未付账单 #{inv_id}：{inv_url}", provider=self.type, task_id=task.id)
                        return {"status": "locked", "invoice_id": inv_id, "invoice_url": inv_url, "cart_url": final_url}
                    emit("info", f"已加入购物车，请人工确认结账：{final_url}", provider=self.type, task_id=task.id)
                    return {"status": "in_cart", "cart_url": final_url}
                finally:
                    context.close()
                    if browser is not None:
                        browser.close()
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "error": str(exc)[:200]}

    def stop_all(self, account: Account, credentials: dict[str, Any]) -> int:
        """补货监控无实例可停，熔断由 engine 暂停任务实现。"""
        return 0
