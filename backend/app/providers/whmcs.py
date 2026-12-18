"""通用 WHMCS 补货 Provider。

覆盖绝大多数 WHMCS 商家（搬瓦工、VMISS、ZgoCloud、以及 WAP 等）。
两级检测策略：
  1) 轻量 HTTP：requests/httpx 抓页面，按"缺货关键词"和"有货关键词"判断，秒级、低成本。
  2) 浏览器模式：命中 Cloudflare 质询时，用 Playwright 持久化上下文渲染页面，
     并保留 noVNC 人工接管入口（由前端 noVNC 面板访问 CDP 端口）。
检测到有货后：默认只通知（发付款链接）；若配置 auto_lock 则尝试自动加入购物车锁单。
"""
from __future__ import annotations

import re
from typing import Any

import httpx

from ..events import emit
from ..models import Account, Task
from .base import AttemptResult, BaseProvider, SpecOption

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
            SpecOption("http", "轻量 HTTP 检测（默认）"),
            SpecOption("browser", "浏览器渲染（过 CF 质询）"),
            SpecOption("browser+lock", "浏览器 + 自动锁单"),
        ]

    def config_fields(self) -> list[dict[str, Any]]:
        return [
            {"key": "url", "label": "商品页 URL", "type": "text", "placeholder": "https://..."},
            {"key": "mode", "label": "检测模式", "type": "select", "options": [s.__dict__ for s in self.spec_options()]},
            {"key": "oos_keywords", "label": "缺货关键词（逗号分隔，留空用默认）", "type": "text"},
            {"key": "in_keywords", "label": "有货关键词（逗号分隔，留空用默认）", "type": "text"},
            {"key": "proxy", "label": "代理 URL（可选）", "type": "text"},
            {"key": "cooldown_sec", "label": "通知冷却（秒，防重复推送）", "type": "number", "default": 86400},
            {"key": "auto_lock", "label": "有货时自动加入购物车锁单", "type": "switch", "default": False},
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

    def fetch_html(self, task: Task, credentials: dict[str, Any]) -> tuple[str, str]:
        """返回 (html, 最终URL)。支持 HTTP 与浏览器两种模式。"""
        cfg = task.config
        mode = cfg.get("mode", "http")
        url = cfg["url"]
        proxy = cfg.get("proxy") or credentials.get("proxy") or None
        if mode == "http" or mode == "http+lock":
            with httpx.Client(
                timeout=20,
                follow_redirects=True,
                proxy=proxy,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"},
            ) as client:
                resp = client.get(url)
                return resp.text, str(resp.url)
        # 浏览器模式
        from playwright.sync_api import sync_playwright

        user_data_dir = credentials.get("browser_profile") or ""
        with sync_playwright() as p:
            # headless 是 browser.launch() 的参数，不是 new_context() 的；
            # new_context() 只接受 proxy 等上下文参数，传 headless 会报
            # "unexpected keyword argument 'headless'"（Playwright 版本差异）。
            ctx_args: dict[str, Any] = {}
            if proxy:
                ctx_args["proxy"] = {"server": proxy}
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            context = browser.new_context(**ctx_args)
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3000)
            html = page.content()
            final_url = page.url
            context.close()
            browser.close()
            return html, final_url

    def analyze(self, html: str, cfg: dict[str, Any]) -> tuple[bool, str]:
        """返回 (是否有货, 判定说明)。"""
        low = html.lower()
        oos = self._keywords(cfg, "oos_keywords", DEFAULT_OOS_KEYWORDS)
        in_kw = self._keywords(cfg, "in_keywords", DEFAULT_IN_KEYWORDS)
        hit_oos = [k for k in oos if k.lower() in low]
        hit_in = [k for k in in_kw if k.lower() in low]
        if hit_oos:
            return False, f"命中缺货关键词：{', '.join(hit_oos[:3])}"
        if hit_in:
            return True, f"命中有货关键词：{', '.join(hit_in[:3])}"
        # 兜底：存在购物车表单且无缺货标记
        if re.search(r'<form[^>]*id=["\']productForm["\']', html, re.I):
            return True, "检测到购物车表单且无缺货标记"
        return False, "未检测到明确库存信号"

    def attempt(self, task: Task, account: Account, credentials: dict[str, Any]) -> AttemptResult:
        if not self.validate(task.config)[0]:
            return AttemptResult(ok=False, message=self.validate(task.config)[1])
        try:
            html, final_url = self.fetch_html(task, credentials)
        except Exception as exc:  # noqa: BLE001
            return AttemptResult(ok=False, message=f"抓取失败：{str(exc)[:200]}")
        in_stock, reason = self.analyze(html, task.config)
        if not in_stock:
            return AttemptResult(ok=True, in_stock=False, message=reason)

        cfg = task.config
        detail = {"url": cfg["url"], "reason": reason, "final_url": final_url}
        # 有货：默认只通知；auto_lock 时尝试锁单
        if cfg.get("auto_lock") or cfg.get("mode") in ("browser+lock",):
            lock_result = self.try_lock(task, credentials)
            detail["lock"] = lock_result
        return AttemptResult(
            ok=True,
            in_stock=True,
            won=False,  # 补货监控不算"抢到"，只有付款/锁单成功才算
            message=f"检测到有货：{reason}",
            detail=detail,
            acquisition={
                "shape": cfg.get("product_name", "WHMCS 补货"),
                "region": "",
                "identifier": cfg["url"],
                "detail": detail,
            },
        )

    def try_lock(self, task: Task, credentials: dict[str, Any]) -> dict[str, Any]:
        """自动加入购物车锁单。返回状态字典；不自动付款。"""
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
                context = browser.new_context()
                cookies = credentials.get("cookies") or []
                if cookies:
                    context.add_cookies(cookies)
                page = context.new_page()
                page.goto(task.config["url"], wait_until="domcontentloaded", timeout=30000)
                # 常见 WHMCS 加入购物车按钮
                for selector in ['input[type="submit"][value*="Cart"]', 'button[type="submit"]', "#productForm button"]:
                    try:
                        page.click(selector, timeout=3000)
                        break
                    except Exception:  # noqa: BLE001
                        continue
                page.wait_for_timeout(2000)
                cart_url = page.url
                context.close()
                browser.close()
                emit("success", f"已尝试锁单，购物车：{cart_url}", provider=self.type, task_id=task.id)
                return {"status": "attempted", "cart_url": cart_url}
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "error": str(exc)[:200]}

    def stop_all(self, account: Account, credentials: dict[str, Any]) -> int:
        """补货监控无实例可停，熔断由 engine 暂停任务实现。"""
        return 0
