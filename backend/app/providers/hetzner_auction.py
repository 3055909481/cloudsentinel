"""Hetzner Server Auction（拍卖机）监控 Provider。

直接消费官方公开 JSON 数据源（零反爬），按价格上限、内存、硬盘容量/类型、
CPU 关键词、ECC 与机房多条件筛选，命中即秒推直达搜索链接。
"""
from __future__ import annotations

from typing import Any

import httpx

from ..models import Account, Task
from .base import AttemptResult, BaseProvider, SpecOption

DEFAULT_FEED_URL = "https://www.hetzner.com/_resources/app/data/app/live_data_sb_EUR.json"


class HetznerAuctionProvider(BaseProvider):
    type = "hetzner_auction"
    label = "Hetzner · Server Auction 拍卖机"
    default_interval = 120

    def spec_options(self) -> list[SpecOption]:
        return [
            SpecOption("any", "不限硬盘类型"),
            SpecOption("nvme", "仅 NVMe"),
            SpecOption("ssd", "SSD / NVMe"),
            SpecOption("hdd", "仅 HDD"),
        ]

    def config_fields(self) -> list[dict[str, Any]]:
        return [
            {"key": "max_price_eur", "label": "最高月费上限（EUR）", "type": "number", "default": 35},
            {"key": "min_ram_gb", "label": "最小内存（GB）", "type": "number", "default": 32},
            {"key": "min_disk_gb", "label": "最小总硬盘（GB）", "type": "number", "default": 1000},
            {"key": "disk_type", "label": "硬盘类型", "type": "select", "default": "any",
             "options": [s.__dict__ for s in self.spec_options()]},
            {"key": "cpu_keyword", "label": "CPU 关键词（可选，如 Ryzen / 3600 / i9）", "type": "text"},
            {"key": "datacenter", "label": "机房过滤（逗号分隔，如 FSN,NBG,HEL）", "type": "text"},
            {"key": "require_ecc", "label": "仅看 ECC 内存", "type": "switch", "default": False},
            {"key": "exclude_setup_fee", "label": "排除有安装费的机器", "type": "switch", "default": True},
            {"key": "feed_url", "label": "数据源 URL（可选，默认官方 JSON）", "type": "text", "placeholder": DEFAULT_FEED_URL},
            {"key": "proxy", "label": "代理 URL（可选）", "type": "text"},
            {"key": "notify_mode", "label": "通知模式", "type": "select", "default": "edge", "options": [
                {"value": "edge", "label": "边沿触发（推荐）"},
                {"value": "cooldown", "label": "固定冷却"},
            ]},
            {"key": "cooldown_sec", "label": "通知冷却（秒）", "type": "number", "default": 86400},
        ]

    def validate(self, config: dict[str, Any]) -> tuple[bool, str]:
        try:
            max_price = float(config.get("max_price_eur") or 0)
        except (TypeError, ValueError):
            return False, "最高月费上限必须是数字"
        if max_price <= 0:
            return False, "请设置大于 0 的最高月费上限（EUR）"
        return True, ""

    @staticmethod
    def _disk_total_gb(server: dict[str, Any]) -> int:
        # 优先使用 hdd_count * hdd_size；若无则尝试解析 hdd_arr
        try:
            hdd_size = int(server.get("hdd_size") or 0)
            hdd_count = int(server.get("hdd_count") or 1)
            if hdd_size > 0:
                return hdd_size * max(1, hdd_count)
        except (TypeError, ValueError):
            pass
        arr = server.get("hdd_arr") or []
        total = 0
        for item in arr:
            s = str(item).upper()
            import re

            m = re.search(r"(\d+(?:\.\d+)?)\s*(TB|GB)", s)
            if m:
                val = float(m.group(1))
                total += int(val * 1000 if m.group(2) == "TB" else val)
        return total

    @classmethod
    def filter_servers(cls, servers: list[dict[str, Any]], cfg: dict[str, Any]) -> list[dict[str, Any]]:
        """按任务条件筛选 Hetzner 拍卖机并按价格升序排列。"""
        max_price = float(cfg.get("max_price_eur") or 0)
        min_ram = float(cfg.get("min_ram_gb") or 0)
        min_disk = float(cfg.get("min_disk_gb") or 0)
        disk_type = str(cfg.get("disk_type") or "any").lower()
        cpu_kw = str(cfg.get("cpu_keyword") or "").strip().lower()
        dc_raw = str(cfg.get("datacenter") or "").strip()
        dcs = [x.strip().upper() for x in dc_raw.replace(";", ",").split(",") if x.strip()]
        require_ecc = bool(cfg.get("require_ecc"))
        exclude_setup = cfg.get("exclude_setup_fee", True)

        matched: list[dict[str, Any]] = []
        for s in servers:
            try:
                price = float(s.get("price") or 0)
            except (TypeError, ValueError):
                continue
            if max_price > 0 and price > max_price:
                continue
            if exclude_setup:
                try:
                    if float(s.get("setup_price") or 0) > 0:
                        continue
                except (TypeError, ValueError):
                    pass
            try:
                ram = float(s.get("ram_size") or 0)
            except (TypeError, ValueError):
                ram = 0.0
            if ram < min_ram:
                continue
            if require_ecc and not bool(s.get("is_ecc")):
                continue
            cpu = str(s.get("cpu") or "")
            if cpu_kw and cpu_kw not in cpu.lower():
                continue
            dc = str(s.get("datacenter") or "").upper()
            if dcs and not any(dc.startswith(d) for d in dcs):
                continue
            disk_gb = cls._disk_total_gb(s)
            if disk_gb < min_disk:
                continue
            hdd_text = " ".join(str(x) for x in (s.get("hdd_arr") or [])).lower() + " " + str(s.get("hdd_hr") or "").lower()
            if disk_type == "nvme" and "nvme" not in hdd_text:
                continue
            if disk_type == "ssd" and ("ssd" not in hdd_text and "nvme" not in hdd_text):
                continue
            if disk_type == "hdd" and ("nvme" in hdd_text or "ssd" in hdd_text):
                continue
            matched.append({
                "id": s.get("id"),
                "price": price,
                "cpu": cpu,
                "ram_gb": int(ram),
                "disk_gb": disk_gb,
                "datacenter": dc,
                "is_ecc": bool(s.get("is_ecc")),
                "hdd_hr": s.get("hdd_hr") or "",
            })

        matched.sort(key=lambda x: x["price"])
        return matched

    def attempt(self, task: Task, account: Account, credentials: dict[str, Any]) -> AttemptResult:
        cfg = task.config or {}
        ok, err = self.validate(cfg)
        if not ok:
            return AttemptResult(ok=False, message=err)
        feed_url = str(cfg.get("feed_url") or DEFAULT_FEED_URL).strip()
        proxy = cfg.get("proxy") or (credentials or {}).get("proxy") or None
        try:
            with httpx.Client(timeout=20, follow_redirects=True, proxy=proxy) as client:
                resp = client.get(feed_url)
                if resp.status_code >= 400:
                    return AttemptResult(ok=False, message=f"拉取 Hetzner 数据失败 (HTTP {resp.status_code})")
                data = resp.json()
        except Exception as exc:  # noqa: BLE001
            return AttemptResult(ok=False, message=f"拉取 Hetzner 数据异常：{str(exc)[:180]}")

        servers = data.get("server") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        matches = self.filter_servers(servers or [], cfg)
        if not matches:
            return AttemptResult(ok=True, in_stock=False, message=f"扫描 {len(servers or [])} 台拍卖机，暂无符合条件的目标")

        best = matches[0]
        action_url = f"https://www.hetzner.com/sb/#search={best['id']}"
        msg = (
            f"Hetzner 拍卖机命中 {len(matches)} 台：最低 €{best['price']:.2f}/月 · "
            f"{best['cpu']} · {best['ram_gb']}G · {best['disk_gb']}G · {best['datacenter']}"
        )
        detail = {"action_url": action_url, "best": best, "matches": matches[:5], "total_matches": len(matches)}
        return AttemptResult(
            ok=True,
            in_stock=True,
            won=False,
            message=msg,
            detail=detail,
            acquisition={
                "shape": f"{best['cpu']} / {best['ram_gb']}G",
                "region": best["datacenter"],
                "identifier": str(best["id"]),
                "detail": detail,
            },
        )

    def stop_all(self, account: Account, credentials: dict[str, Any]) -> int:
        return 0
