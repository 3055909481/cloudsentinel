"""Oracle Cloud Provider：AMD/ARM 抢机 + 预算核对 + 熔断停机。

设计要点：
- ARM A1.Flex 默认只提供 1+6 / 2+12；3+18 / 4+24 标记为 premium，
  仅在任务配置 allow_high_spec=true 时才允许抢（对应页面"手动开启高规格"）。
- 抢机循环由 engine 驱动，本类的 attempt() 每次只做一次 launch 尝试。
- 熔断停机只停不删，且跳过 protected_instance_ids（避免停掉面板自身所在的机器）。
"""
from __future__ import annotations

import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ..config import ARM_ALLOW_HIGH_SPEC
from ..events import emit
from ..models import Account, Task
from .base import AttemptResult, BaseProvider, SpecOption

# 错误分类关键词（参考 oracle-watch 实战策略）
RATE_LIMIT_MARKERS = (
    "too many requests", "toomanyrequests", "429", "rate limit",
    "rate limit exceeded", "user-rate limit exceeded", "throttl",
)
CAPACITY_MARKERS = (
    "out of host capacity", "outofhostcapacity", "out of capacity",
    "capacity", "incorrectstate",
)
FATAL_MARKERS = (
    "notauthorized", "not authorized", "not authenticated",
    "invalidparameter", "invalid parameter", "authentication",
)
# 配额类错误：只针对当前规格，换更小规格可能成功（如 4+24 超租户上限）
QUOTA_MARKERS = ("limitexceeded", "limit exceeded", "quota")
# 2026-06 起 Oracle Always Free ARM 额度减半：2 OCPU / 12 GB（1500 OCPU 小时 + 9000 GB 小时）
FREE_ARM_MAX_OCPU = 2
FREE_ARM_MAX_MEM_GB = 12
FREE_AMD_MAX_COUNT = 2


def classify_error(msg: str) -> str:
    """把 OCI 错误归类，供调度引擎决定退避策略。

    返回 rate_limit / fatal / quota / capacity / unknown
    """
    low = (msg or "").lower()
    if any(m in low for m in FATAL_MARKERS):
        return "fatal"
    if any(m in low for m in RATE_LIMIT_MARKERS):
        return "rate_limit"
    if any(m in low for m in QUOTA_MARKERS):
        return "quota"
    if any(m in low for m in CAPACITY_MARKERS):
        return "capacity"
    return "unknown"


def brief_error(raw: str) -> str:
    """把 OCI ServiceError 的字典 repr 压成一行摘要；完整原文存 detail.raw_error。"""
    import ast

    s = str(raw or "").strip()
    if s.startswith("{"):
        try:
            d = ast.literal_eval(s)
            if isinstance(d, dict):
                parts = [str(d[k]) for k in ("status", "code") if d.get(k)]
                if d.get("message"):
                    parts.append(str(d["message"]))
                if parts:
                    return " ".join(parts)[:300]
        except Exception:  # noqa: BLE001
            pass
        # 原文被截断时无法 literal_eval，正则兜底提取关键字段
        m = re.search(r"['\"]message['\"]\s*:\s*['\"]([^'\"]+)['\"]", s)
        st = re.search(r"['\"]status['\"]\s*:\s*(\d+)", s)
        cd = re.search(r"['\"]code['\"]\s*:\s*['\"]([^'\"]+)['\"]", s)
        if m:
            parts = [x for x in (st.group(1) if st else "", cd.group(1) if cd else "", m.group(1)) if x]
            return " ".join(parts)[:300]
    return s[:300]


def friendly_error(raw: str, ad: str = "") -> str:
    """把 OCI 错误转成易读中文；原始返回保留在 detail.raw_error。"""
    s = brief_error(raw)
    low = s.lower()
    where = f"{ad} " if ad else ""
    if "out of host capacity" in low or "outofhostcapacity" in low:
        return f"{where}无可用主机（容量不足，等待释放后重试）"
    if "too many requests" in low or "429" in low or "rate limit" in low:
        return f"{where}OCI 接口限流，进入冷却等待"
    if "limit exceeded" in low or "limitexceeded" in low or "quota" in low:
        return f"{where}租户配额超限，请检查免费额度"
    if any(k in low for k in ("notauthorized", "not authorized", "not authenticated",
                              "invalidparameter", "invalid parameter")):
        return f"{where}凭证或参数错误，请检查账号配置"
    if any(k in low for k in ("timed out", "timeout", "connection reset", "connection error")):
        return f"{where}网络请求异常，稍后自动重试"
    return s


class OracleProvider(BaseProvider):
    type = "oracle"
    label = "Oracle Cloud · 免费机 / PAYG"
    # 300 秒是社区实测的安全下限；45 秒约 2900 次/天，两周后必撞 429
    default_interval = 300
    RATE_LIMIT_COOLDOWN = 900  # 命中 429 后至少冷却 15 分钟
    MAX_JITTER = 30  # 默认抖动上限（秒）

    def spec_options(self) -> list[SpecOption]:
        return [
            SpecOption("VM.Standard.E2.1.Micro", "AMD · E2.1.Micro (1/8 OCPU, 1GB)"),
            SpecOption("A1:1:6", "ARM · 1 OCPU / 6 GB"),
            SpecOption("A1:2:12", "ARM · 2 OCPU / 12 GB（免费默认）"),
            SpecOption("A1:3:18", "ARM · 3 OCPU / 18 GB（高规格，可能计费）", premium=True),
            SpecOption("A1:4:24", "ARM · 4 OCPU / 24 GB（高规格，可能计费）", premium=True),
        ]

    def config_fields(self) -> list[dict[str, Any]]:
        return [
            {"key": "mode", "label": "执行模式", "type": "select", "default": "launch",
             "options": [
                 {"value": "launch", "label": "抢新机（默认）"},
                 {"value": "expand", "label": "扩容现有机器（不新建）"},
             ]},
            {"key": "target_instance_id", "label": "指定扩容实例（下拉选择）", "type": "select", "default": "",
             "options": [{"value": "", "label": "自动选择（规格最小）"}]},
            {"key": "target_ocpu", "label": "扩容目标 OCPU（扩容模式，留空用免费上限）", "type": "number", "default": 2},
            {"key": "avoid_downtime", "label": "扩容时尽量避免重启（需重启则不改动实例）", "type": "switch", "default": True},
            {"key": "candidates", "label": "候选规格（逗号分隔，按优先级，一次探测全部）", "type": "text",
             "placeholder": "A1:4:24,A1:2:12,A1:1:6,VM.Standard.E2.1.Micro（留空则只用下方单规格）"},
            {"key": "shape", "label": "单规格（候选为空时生效）", "type": "select", "options": [s.__dict__ for s in self.spec_options()]},
            {"key": "region", "label": "区域 (region)（免费规格自动强制主区域）", "type": "text", "placeholder": "留空用账号主区域；填了非主区域时免费规格也会强制 Home Region 防计费"},
            {"key": "availability_domains", "label": "可用域（逗号分隔，留空自动探测）", "type": "text"},
            {"key": "allow_high_spec", "label": "允许高规格 3+18 / 4+24（可能计费）", "type": "switch", "default": False},
            {"key": "subnet_id", "label": "子网 OCID（留空自动探测）", "type": "text"},
            {"key": "image_id", "label": "镜像 OCID（留空自动选择 Ubuntu）", "type": "text"},
            {"key": "boot_volume_gb", "label": "引导卷 GB（≥47）", "type": "number", "default": 50},
            {"key": "display_name_prefix", "label": "实例名前缀", "type": "text", "default": "grab"},
            {"key": "protected_instance_ids", "label": "保护实例 OCID（熔断时不停，逗号分隔）", "type": "text"},
            {"key": "jitter_sec", "label": "随机抖动上限（秒，打散机器节奏）", "type": "number", "default": 30},
            {"key": "rest_probability", "label": "长休概率（0~1，每轮额外休约 10 分钟防风控）", "type": "number", "default": 0.05},
        ]

    @staticmethod
    def _candidate_shapes(config: dict[str, Any]) -> list[str]:
        """解析候选规格列表；为空时回退到单规格（向后兼容）。"""
        raw = config.get("candidates")
        if isinstance(raw, str):
            shapes = [s.strip() for s in raw.split(",") if s.strip()]
        elif isinstance(raw, list):
            shapes = [str(s).strip() for s in raw if str(s).strip()]
        else:
            shapes = []
        if not shapes:
            single = config.get("shape", "")
            shapes = [single] if single else []
        return shapes

    def _validate_shape(self, shape: str, allow_high: bool) -> tuple[bool, str]:
        if shape.startswith("A1:"):
            parts = shape.split(":")
            if len(parts) != 3:
                return False, f"ARM 规格格式应为 A1:OCPU:内存，实际：{shape}"
            try:
                ocpu, mem = int(parts[1]), int(parts[2])
            except ValueError:
                return False, f"ARM 规格 OCPU/内存必须为数字：{shape}"
            if not (1 <= ocpu <= 4):
                return False, f"ARM OCPU 需在 1~4 之间，实际：{ocpu}"
            if ocpu > FREE_ARM_MAX_OCPU and not allow_high:
                return False, "3+18 / 4+24 属高规格（可能计费），请先在任务配置中手动开启 allow_high_spec"
            if mem != ocpu * 6:
                return False, "ARM 内存需为 OCPU × 6（如 2:12）"
        return True, ""

    def _allow_high_spec(self, config: dict[str, Any]) -> bool:
        """高规格/PAYG 开关：任务级 allow_high_spec、全局设置或环境变量任一开启即为 True。"""
        db_allow_high = False
        try:
            from ..database import SessionLocal
            from ..models import Setting

            db = SessionLocal()
            try:
                row = db.query(Setting).filter(Setting.key == "arm_allow_high_spec").first()
                if row and row.value is not None:
                    val = row.value.get("value") if isinstance(row.value, dict) and "value" in row.value else row.value
                    db_allow_high = val if isinstance(val, bool) else str(val).lower() in ("true", "1", "yes", "on")
            finally:
                db.close()
        except Exception:  # noqa: BLE001
            pass
        return bool(config.get("allow_high_spec")) or db_allow_high or ARM_ALLOW_HIGH_SPEC

    @staticmethod
    def _free_arm_limits(allow_high: bool) -> tuple[int, int]:
        """ARM 免费额度：PAYG 开启时 3000 OCPU 小时 + 18000 GB 小时 ≈ 4/24；
        未开启（Always Free）1500 OCPU 小时 + 9000 GB 小时 ≈ 2/12。"""
        return (4, 24) if allow_high else (2, 12)

    def validate(self, config: dict[str, Any]) -> tuple[bool, str]:
        if (config or {}).get("mode") == "expand":
            return True, ""
        shapes = self._candidate_shapes(config)
        if not shapes:
            return False, "请选择规格或填写候选规格"
        allow_high = self._allow_high_spec(config)
        for shape in shapes:
            ok, err = self._validate_shape(shape, allow_high)
            if not ok:
                return False, err
        # region 可选：留空时在 _clients() 中回退到账号凭证里的 region（账户主区域）
        return True, ""

    # ---------- OCI 客户端 ----------
    def _retry_strategy(self, oci):
        """显式配置 SDK 退避，不依赖 SDK 版本默认行为漂移。"""
        from oci.retry import RetryStrategyBuilder

        return RetryStrategyBuilder(
            max_attempts_check=True,
            max_attempts=5,
            total_elapsed_time_check=True,
            total_elapsed_time_seconds=300,
            retry_base_sleep_time_seconds=2,
            retry_max_wait_between_calls_seconds=60,
            service_error_check=True,
            # 只重试 429；500 InternalError（如 Out of host capacity）是业务结果，
            # 重试 5 次只会把单次尝试拖到十几秒并浪费 API 调用。
            service_error_retry_on_any_5xx=False,
            service_error_retry_config={429: []},
            backoff_type=oci.retry.BACKOFF_FULL_JITTER_EQUAL_ON_THROTTLE_VALUE,
        ).get_retry_strategy()

    def _clients(self, credentials: dict[str, Any], region: str | None = None):
        import oci  # 惰性导入

        # OCI SDK 2.x 的 Signer 签名：
        #   Signer(tenancy, user, fingerprint, private_key_file_location,
        #          pass_phrase=None, private_key_content=None)
        # 凭证里存的是 PEM 文本内容（非文件路径），所以必须走 private_key_content。
        signer = oci.signer.Signer(
            credentials["tenancy_ocid"],     # tenancy
            credentials["user_ocid"],        # user
            credentials["fingerprint"],      # fingerprint
            "",                              # private_key_file_location：位置必填，空占位即可
            credentials.get("private_key_passphrase") or None,  # pass_phrase
            private_key_content=credentials["private_key"],     # 凭证存 PEM 文本，走 content
        )
        region = region or credentials.get("region")
        # validate_config 要求 key_file/fingerprint 存在；signer 已显式传入，
        # key_file 不会被真正读取，仅用于通过配置校验。
        cfg = {
            "region": region,
            "user": credentials["user_ocid"],
            "tenancy": credentials["tenancy_ocid"],
            "fingerprint": credentials["fingerprint"],
            "key_file": "",  # 占位：私钥走 signer 的 private_key_content
        }
        retry = self._retry_strategy(oci)
        compute = oci.core.ComputeClient(cfg, signer=signer, retry_strategy=retry)
        identity = oci.identity.IdentityClient(cfg, signer=signer)

        # 关键：Usage / Budget 账单类 API 的数据只在租户 home region 提供。
        # 用抢机区域（如 ap-seoul-1）建 client 会返回
        # 404 NotAuthorizedOrNotFound / target_service=usageapi。
        # 优先用凭证显式配置的 home_region，否则从 identity 查询并缓存；
        # 两者都拿不到时回退到凭证 region（此时可能 404，由调用方提示用户补配）。
        home = credentials.get("home_region") or self._home_region(identity, credentials)
        billing_cfg = dict(cfg)
        if home:
            billing_cfg["region"] = home

        try:
            budget = oci.budget.BudgetClient(billing_cfg, signer=signer)
        except Exception:  # noqa: BLE001 老版本 SDK 可能无 budget 模块
            budget = None
        try:
            # SDK 2.x 类名为 UsageapiClient（不是 UsageApiClient）
            usage_cls = getattr(oci.usage_api, "UsageapiClient", None) or getattr(
                oci.usage_api, "UsageApiClient", None
            )
            usage = usage_cls(billing_cfg, signer=signer) if usage_cls else None
        except Exception:  # noqa: BLE001
            usage = None
        return compute, identity, budget, usage

    _home_region_cache: dict[str, str] = {}

    def _home_region(self, identity, credentials: dict[str, Any]) -> str:
        """查询租户 home region（进程内缓存），Usage/Budget API 必须用该区域。"""
        tenancy = credentials["tenancy_ocid"]
        if tenancy in self._home_region_cache:
            return self._home_region_cache[tenancy]
        if identity is None:
            return ""
        try:
            subs = identity.list_region_subscriptions(tenancy).data
            # 首选 is_home_region 标记；部分 SDK 版本该字段缺失，回退到
            # 订阅列表第一个 region（OCI 通常把 home region 排在最前）。
            home = ""
            for s in subs:
                if getattr(s, "is_home_region", False):
                    home = getattr(s, "region_name", "") or ""
                    break
            if not home and subs:
                home = getattr(subs[0], "region_name", "") or ""
            if home:
                self._home_region_cache[tenancy] = home
            return home
        except Exception as exc:  # noqa: BLE001 查询失败留痕，返回空由调用方回退凭证 region
            emit(
                "warning",
                f"Home Region 自动识别失败（{type(exc).__name__}）：请在账号凭证手动填写 home_region，"
                "否则费用/流量查询可能 404。",
                provider=self.type,
            )
            return ""

    _warned_keys: set[str] = set()

    def _warn_once(self, key: str, level: str, msg: str) -> None:
        if key in self._warned_keys:
            return
        self._warned_keys.add(key)
        try:
            emit(level, msg, provider=self.type)
        except Exception:  # noqa: BLE001
            pass

    def _resolve_home_region(self, identity, credentials: dict[str, Any]) -> str:
        """解析租户 Home Region：优先凭证显式配置，否则查询 region subscription。"""
        manual = (credentials.get("home_region") or "").strip()
        return manual or self._home_region(identity, credentials)

    def _is_free_shape(self, parsed: dict[str, Any], allow_high: bool = False) -> bool:
        """判断规格是否落在免费额度内：PAYG 开关开启按 4/24，否则按 2/12。"""
        shape = parsed.get("shape", "")
        if shape == "VM.Standard.E2.1.Micro":
            return True
        if shape == "VM.Standard.A1.Flex":
            limit_ocpu, limit_mem = self._free_arm_limits(allow_high)
            return (float(parsed.get("ocpu") or 0) <= limit_ocpu
                    and float(parsed.get("mem") or 0) <= limit_mem)
        return False

    def diagnose_budget(self, credentials: dict[str, Any]) -> dict:
        """分阶段诊断费用/流量 API，返回每步结果，供面板「诊断」按钮定位 404 根因。

        重点展示：凭证 region、手动 home_region、自动识别 home_region、实际用于
        Usage/Budget 的 region，以及 Usage 与 Budget 各自调用是否成功。
        """
        steps: list[dict] = []

        def step(name: str, ok: bool, detail: str) -> None:
            steps.append({"step": name, "ok": ok, "detail": str(detail)[:800]})

        cfg_region = credentials.get("region") or ""
        manual_home = credentials.get("home_region") or ""
        step("凭证配置", True, f"region={cfg_region or '(空)'} home_region={manual_home or '(空)'}")

        try:
            _, identity, budget_client, usage = self._clients(credentials)
        except Exception as exc:  # noqa: BLE001
            step("创建 OCI 客户端", False, f"{type(exc).__name__}: {exc}")
            return {"ok": False, "steps": steps,
                    "suggestion": "客户端创建失败：检查凭证 OCID/指纹/私钥是否正确"}

        # 自动识别 home region（用同一 identity 客户端；命中缓存则直接返回）
        auto_home = self._home_region(identity, credentials)
        used_billing = manual_home or auto_home or cfg_region
        step("Home Region 识别", bool(manual_home or auto_home),
             f"手动={manual_home or '(空)'} 自动识别={auto_home or '(空)'} → 实际使用={used_billing or '(空)'}")
        if not manual_home and not auto_home:
            step("Home Region 识别", False,
                 "自动识别为空且未手动配置，费用/流量查询会 404——请在账号凭证填 home_region")

        compartment = credentials.get("compartment_ocid") or credentials.get("tenancy_ocid") or ""
        # Usage API 实测
        if usage is None:
            step("Usage API", False, "Usage 客户端不可用（SDK 版本或凭证问题）")
        else:
            try:
                by_cur = self._usage_cost_by_currency(usage, compartment, self._tenant_ocid(credentials))
                step("Usage API", True, f"查询成功，币种金额={by_cur}")
            except Exception as exc:  # noqa: BLE001
                raw = str(exc)
                step("Usage API", False, f"{type(exc).__name__}: {raw}")
                if "404" in raw or "NotAuthorizedOrNotFound" in raw:
                    step("Usage API 诊断", False,
                         f"404（region={used_billing}）：请确认所用 API 密钥用户所属组在 tenancy 根有 "
                         "'read usage-report' 策略；API 密钥用户不走动态组")
        # Budget API 实测
        if budget_client is None:
            step("Budget API", False, "Budget 客户端不可用（SDK 版本问题）")
        else:
            try:
                budgets = budget_client.list_budgets(compartment_id=compartment).data
                step("Budget API", True, f"查询成功，预算条目数={len(budgets)}")
            except Exception as exc:  # noqa: BLE001
                step("Budget API", False, f"{type(exc).__name__}: {exc}")

        # 流量 API 实测（USAGE）——费用(COST)通不代表流量(USAGE)通，是两条独立查询
        if usage is not None:
            try:
                bw = self.check_bandwidth(credentials, compartment)
                if bw.get("error"):
                    step("流量 API(USAGE)", False, f"返回错误：{bw['error']}")
                else:
                    step("流量 API(USAGE)", True,
                         f"本月出站 {bw.get('used_gb')} GB / 配额 {bw.get('quota_gb')} GB；按区域={bw.get('by_region')}")
            except Exception as exc:  # noqa: BLE001
                step("流量 API(USAGE)", False, f"{type(exc).__name__}: {str(exc)[:200]}")
            # 列出 OCI 实际返回的流量相关 USAGE 行，便于定位"没流量显示"根因
            try:
                raw = self._usage_request(usage, self._tenant_ocid(credentials), "USAGE",
                                          ["service", "skuName", "unit", "currency"])
                samples = []
                for it in (raw.data.items or [])[:12]:
                    samples.append(f"{getattr(it, 'service', '')}/{getattr(it, 'sku_name', '')}="
                                   f"{getattr(it, 'computed_quantity', '')}{getattr(it, 'unit', '')}")
                step("流量原始行(最多12条)", True,
                     f"共 {len(raw.data.items or [])} 行：{'; '.join(samples) if samples else '(空)'}")
            except Exception as exc:  # noqa: BLE001
                step("流量原始行(最多12条)", False, f"{type(exc).__name__}: {str(exc)[:200]}")

        usage_ok = any(s["ok"] and s["step"] == "Usage API" for s in steps)
        budget_ok = any(s["ok"] and s["step"] == "Budget API" for s in steps)
        bw_step = next((s for s in steps if s["step"] == "流量 API(USAGE)"), None)
        bw_ok = bool(bw_step and bw_step["ok"])
        ok = (usage_ok or budget_ok) and bw_ok
        step("认证方式", True, "API 密钥用户（user/fingerprint/private_key）——动态组策略对此无效")
        step("tenant_id", True, f"Usage 用 tenancy OCID={self._tenant_ocid(credentials) or '(空)'}（非 compartment OCID）")
        if ok:
            suggestion = "费用/流量查询均正常"
        elif usage_ok or budget_ok:
            suggestion = ("费用查询正常，但流量查询有异常——请看上面「流量 API(USAGE)」/「流量原始行」两项："
                          "若原始行为空说明本月确无出站流量；若有 outbound 行但 used_gb=0，检查 SKU 关键词匹配。")
        else:
            suggestion = (
                "仍 404 时：①所用 API 密钥用户所属组须在 tenancy 根有 'read usage-report' 策略"
                "（动态组只对实例主体有效，对 API 密钥用户无效）；"
                "②确认 home_region 正确；③确认凭证私钥/指纹与 OCI 控制台一致。"
            )
        return {"ok": ok, "steps": steps, "suggestion": suggestion}

    @staticmethod
    def _compartment(credentials: dict[str, Any], task: Task) -> str:
        return (task.config or {}).get("compartment_id") or credentials.get("compartment_ocid") or credentials["tenancy_ocid"]

    def _list_ad_names(self, credentials: dict[str, Any], task: Task, region: str | None = None) -> list[str]:
        raw = (task.config or {}).get("availability_domains") or ""
        if isinstance(raw, str):
            names = [x.strip() for x in re.split(r"[,\s]+", raw) if x.strip()]
        elif isinstance(raw, list):
            names = [str(x) for x in raw]
        else:
            names = []
        if names:
            return names
        _, identity, _, _ = self._clients(credentials, region or task.config.get("region"))
        ads = identity.list_availability_domains(compartment_id=credentials["tenancy_ocid"]).data
        return [ad.name for ad in ads]

    def _network_client(self, credentials: dict[str, Any], region: str | None = None):
        """创建区域级 VirtualNetworkClient。"""
        import oci

        signer = oci.signer.Signer(
            credentials["tenancy_ocid"],
            credentials["user_ocid"],
            credentials["fingerprint"],
            "",
            credentials.get("private_key_passphrase") or None,
            private_key_content=credentials["private_key"],
        )
        region = region or credentials.get("region")
        cfg = {
            "region": region,
            "user": credentials["user_ocid"],
            "tenancy": credentials["tenancy_ocid"],
            "fingerprint": credentials["fingerprint"],
            "key_file": "",
        }
        return oci.core.VirtualNetworkClient(cfg, signer=signer, retry_strategy=self._retry_strategy(oci))

    @staticmethod
    def _regions_for(credentials: dict[str, Any]) -> list[str | None]:
        """解析账号配置中的区域列表，未配置时回退 [None]。"""
        raw = credentials.get("regions") or credentials.get("region") or ""
        if isinstance(raw, list):
            regions = [str(r).strip() for r in raw if str(r).strip()]
        else:
            regions = [r.strip() for r in str(raw).replace(";", ",").split(",") if r.strip()]
        return regions or [None]

    @staticmethod
    def _protected_ids(credentials: dict[str, Any], account_id: int | None = None) -> set[str]:
        """合并账号级与任务级的保护实例 OCID 名单。"""
        protected: set[str] = set()
        raw = credentials.get("protected_instance_ids", "")
        if isinstance(raw, str):
            protected |= {x.strip() for x in raw.split(",") if x.strip()}
        elif isinstance(raw, list):
            protected |= {str(x).strip() for x in raw if str(x).strip()}
        try:
            from ..database import SessionLocal

            db = SessionLocal()
            try:
                q = db.query(Task).filter(Task.provider == "oracle")
                if account_id is not None:
                    q = q.filter(Task.account_id == account_id)
                for t in q.all():
                    traw = (t.config or {}).get("protected_instance_ids", "")
                    if isinstance(traw, str):
                        protected |= {x.strip() for x in traw.split(",") if x.strip()}
                    elif isinstance(traw, list):
                        protected |= {str(x).strip() for x in traw if str(x).strip()}
            finally:
                db.close()
        except Exception:  # noqa: BLE001
            pass
        return protected

    def _find_subnet(self, credentials: dict[str, Any], task: Task, region: str | None = None) -> str | None:
        configured = (task.config or {}).get("subnet_id")
        if configured:
            return configured
        # 复用已有子网：从 tenancy 下查找第一个 subnet 所在 VCN
        network = self._network_client(credentials, region or task.config.get("region"))
        compartment = self._compartment(credentials, task)
        vcns = network.list_vcns(compartment_id=compartment).data
        for vcn in vcns:
            nets = network.list_subnets(compartment_id=compartment, vcn_id=vcn.id).data
            if nets:
                return nets[0].id
        return None

    def _find_image(self, credentials: dict[str, Any], task: Task, arch: str, shape: str | None = None, region: str | None = None) -> str | None:
        configured = (task.config or {}).get("image_id")
        if configured:
            return configured
        import oci

        compute, _, _, _ = self._clients(credentials, region or task.config.get("region"))
        compartment = self._compartment(credentials, task)
        # 用选中规格的 shape 过滤镜像；未传时回退单规格（兼容旧调用）
        list_shape = shape or (task.config or {}).get("shape")
        images = compute.list_images(compartment_id=compartment, shape=list_shape).data
        candidates = [
            img for img in images
            if (img.operating_system or "").lower() == "canonical ubuntu"
            and arch.lower() in (img.display_name or "").lower()
        ]
        if not candidates:
            candidates = [img for img in images if "ubuntu" in (img.display_name or "").lower()]
        if not candidates:
            return None
        # 选择最新版本
        def _ver(img) -> tuple:
            m = re.search(r"(\d{2})\.(\d{2})", img.display_name or "")
            return (int(m.group(1)), int(m.group(2))) if m else (0, 0)

        candidates.sort(key=_ver, reverse=True)
        return candidates[0].id

    def _parse_shape(self, shape: str) -> dict[str, Any]:
        """把规格字符串解析为 OCI shape 参数。"""
        shape = shape or ""
        if shape.startswith("A1:"):
            _, ocpu, mem = shape.split(":")
            return {
                "shape": "VM.Standard.A1.Flex",
                "ocpu": int(ocpu),
                "mem": int(mem),
                "arch": "aarch64",
                "label": shape,
            }
        return {
            "shape": shape,
            "ocpu": None,
            "mem": None,
            "arch": "x86_64",
            "label": shape,
        }

    def probe_capacities(
        self,
        compute,
        tenancy_ocid: str,
        ad: str,
        parsed_list: list[dict[str, Any]],
    ) -> dict[str, str]:
        """一次 API 调用探测多个规格组合，返回 {规格label: 归一化状态}。

        OCI create_compute_capacity_report 支持 shapeAvailabilities 列表，
        一次传入所有候选规格，避免逐个规格重复调用（这是本改造的核心）。
        """
        try:
            from oci.core.models import (
                CreateComputeCapacityReportDetails,
                CreateCapacityReportShapeAvailabilityDetails,
                CapacityReportInstanceShapeConfig,
            )

            availabilities = []
            labels = []
            for parsed in parsed_list:
                shape_cfg = None
                if parsed["ocpu"]:
                    shape_cfg = CapacityReportInstanceShapeConfig(
                        ocpus=float(parsed["ocpu"]),
                        memory_in_gbs=float(parsed["mem"]),
                    )
                availabilities.append(
                    CreateCapacityReportShapeAvailabilityDetails(
                        instance_shape=parsed["shape"],
                        instance_shape_config=shape_cfg,
                    )
                )
                labels.append(parsed["label"])

            details = CreateComputeCapacityReportDetails(
                compartment_id=tenancy_ocid,  # 必须是 root compartment
                availability_domain=ad,
                shape_availabilities=availabilities,
            )
            resp = compute.create_compute_capacity_report(
                create_compute_capacity_report_details=details
            )
            results = (resp.data.shape_availabilities or [])
            out: dict[str, str] = {}

            def _match_label(r) -> str | None:
                """按 OCI 返回的 shape / shape_config 字段对齐候选，绝不能用列表索引。

                不指定 fault_domain 时，容量报告会按 fault domain 展开为多条记录，
                数量和顺序都不保证与 shape_availabilities 入参一致，按索引对齐会
                把 ARM 与 AMD 的状态张冠李戴。
                """
                shape = getattr(r, "instance_shape", None)
                cfg = getattr(r, "instance_shape_config", None)
                r_ocpu = float(getattr(cfg, "ocpus", 0) or 0) if cfg else 0.0
                r_mem = float(getattr(cfg, "memory_in_gbs", 0) or 0) if cfg else 0.0
                for parsed, label in zip(parsed_list, labels):
                    if shape != parsed["shape"]:
                        continue
                    if parsed["ocpu"]:
                        if (abs(r_ocpu - float(parsed["ocpu"])) > 0.01
                                or abs(r_mem - float(parsed["mem"])) > 0.01):
                            continue
                    return label
                return None

            for r in results:
                label = _match_label(r)
                if label is None:
                    continue
                status = (r.availability_status or "UNKNOWN").upper()
                # 同一规格按 fault domain 展开多条时，任一 fd 有货即视为该 AD 有货
                if status == "AVAILABLE":
                    out[label] = "AVAILABLE"
                else:
                    norm = "UNAVAILABLE" if status in ("OUT_OF_HOST_CAPACITY", "HARDWARE_NOT_SUPPORTED") else "UNKNOWN"
                    if label not in out or (out[label] == "UNKNOWN" and norm == "UNAVAILABLE"):
                        out[label] = norm
            return out
        except Exception as exc:  # noqa: BLE001 探测失败返回空，交给 launch 兜底
            try:
                emit("warning", f"批量容量探测失败，降级为直接创建：{str(exc)[:150]}", provider=self.type)
            except Exception:  # noqa: BLE001
                pass
            return {}

    def probe_capacity(
        self,
        compute,
        tenancy_ocid: str,
        ad: str,
        parsed: dict[str, Any],
    ) -> str:
        """单规格探测（兼容旧调用）。新逻辑请用 probe_capacities 批量探测。"""
        result = self.probe_capacities(compute, tenancy_ocid, ad, [parsed])
        return result.get(parsed["label"], "UNKNOWN")

    _limits_unsupported: set[str] = set()

    def _amd_free_available(self, credentials: dict[str, Any], ad: str | None = None) -> int | None:
        """查询租户级 AMD 免费机剩余配额（跨区域共享），不支持/无权限时返回 None。"""
        tenancy = credentials.get("tenancy_ocid") or ""
        if tenancy in self._limits_unsupported:
            return None
        import oci

        try:
            signer = oci.signer.Signer(
                tenancy, credentials["user_ocid"], credentials["fingerprint"], "",
                credentials.get("private_key_passphrase") or None,
                private_key_content=credentials["private_key"],
            )
            cfg = {
                "region": credentials.get("home_region") or credentials.get("region"),
                "user": credentials["user_ocid"],
                "tenancy": tenancy,
                "fingerprint": credentials["fingerprint"],
                "key_file": "",
            }
            limits = oci.limits.LimitsClient(cfg, signer=signer)
            attempts = ([{"availability_domain": ad}] if ad else []) + [{}]
            for kwargs in attempts:
                try:
                    data = limits.get_resource_availability(
                        service_name="compute",
                        limit_name="standard-e2-micro",
                        compartment_id=tenancy,
                        **kwargs,
                    ).data
                    return int(data.available)
                except Exception as exc:  # noqa: BLE001
                    if "400" in str(exc) or "InvalidParameter" in str(exc):
                        continue
                    self._limits_unsupported.add(tenancy)
                    return None
        except Exception:  # noqa: BLE001
            return None

    def _within_free_quota(
        self, compute, compartment: str, chosen: dict[str, Any],
        credentials: dict[str, Any] | None = None, ad: str | None = None,
        allow_high: bool = False,
    ) -> bool:
        """创建前兜底检查免费额度，防止超额产生费用。

        - AMD E2.1.Micro：租户级最多 2 台；优先查 Limits API（跨区域共享），
          不支持时回退当前区域实例计数。
        - ARM A1.Flex：PAYG 开关开启按 4 OCPU / 24 GB（3000+18000 小时），
          未开启按 2 OCPU / 12 GB（1500+9000 小时）；超出该额度的规格属显式付费路径。
        探测异常时返回 True（放行），避免探测故障阻断抢机。
        """
        try:
            instances = [
                i for i in compute.list_instances(compartment_id=compartment).data
                if getattr(i, "lifecycle_state", "") not in ("TERMINATED", "TERMINATING")
            ]
            if chosen["shape"] == "VM.Standard.E2.1.Micro":
                if credentials:
                    avail = self._amd_free_available(credentials, ad)
                    if avail is not None and avail <= 0:
                        self._warn_once(
                            f"amd-limit:{credentials.get('tenancy_ocid')}",
                            "warning",
                            "租户级 AMD 免费机配额已用尽（Limits API available=0），跳过创建",
                        )
                        return False
                amd_count = sum(
                    1 for i in instances
                    if getattr(i, "shape", "") == "VM.Standard.E2.1.Micro"
                )
                if amd_count >= FREE_AMD_MAX_COUNT:
                    try:
                        emit("warning", f"已有 {amd_count} 台 AMD 免费机，达到 Always Free 上限，跳过", provider=self.type)
                    except Exception:  # noqa: BLE001
                        pass
                    return False
                return True

            if chosen["shape"] == "VM.Standard.A1.Flex":
                limit_ocpu, limit_mem = self._free_arm_limits(allow_high)
                if not self._is_free_shape(chosen, allow_high):
                    self._warn_once(
                        f"paid-arm:{chosen['label']}",
                        "warning",
                        f"规格 {chosen['label']} 超出当前免费额度 {limit_ocpu}/{limit_mem}，可能产生费用（已显式开启高规格）",
                    )
                    return True
                ocpu_used = mem_used = 0.0
                for i in instances:
                    if getattr(i, "shape", "") != "VM.Standard.A1.Flex":
                        continue
                    sc = getattr(i, "shape_config", None)
                    ocpu_used += float(getattr(sc, "ocpus", 0) or 0)
                    mem_used += float(getattr(sc, "memory_in_gbs", 0) or 0)
                target_ocpu = float(chosen.get("ocpu") or 0)
                target_mem = float(chosen.get("mem") or 0)
                if (ocpu_used + target_ocpu > limit_ocpu
                        or mem_used + target_mem > limit_mem):
                    try:
                        emit(
                            "warning",
                            f"ARM 免费额度保护（PAYG={'开' if allow_high else '关'}）：现有 {ocpu_used:g}/{mem_used:g}，"
                            f"加目标 {target_ocpu:g}/{target_mem:g} 超过上限 {limit_ocpu}/{limit_mem}，跳过",
                            provider=self.type,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    return False
                return True
            return True
        except Exception:  # noqa: BLE001 探测失败放行，交给后续 launch 兜底
            return True

    def attempt(self, task: Task, account: Account, credentials: dict[str, Any]) -> AttemptResult:
        ok, err = self.validate(task.config)
        if not ok:
            return AttemptResult(ok=False, message=err)
        if (task.config or {}).get("mode") == "expand":
            return self._attempt_expand(task, account, credentials, dict(task.config or {}))

        import oci
        from oci.core.models import (
            InstanceSourceViaImageDetails,
            LaunchInstanceDetails,
            LaunchInstanceShapeConfigDetails,
            CreateVnicDetails,
        )

        cfg = dict(task.config or {})
        allow_high = self._allow_high_spec(cfg)
        shape_keys = self._candidate_shapes(cfg)
        parsed_list = [self._parse_shape(s) for s in shape_keys]
        all_free = all(self._is_free_shape(p, allow_high) for p in parsed_list)
        any_free = any(self._is_free_shape(p, allow_high) for p in parsed_list)

        compute, identity, _, _ = self._clients(credentials, cfg.get("region"))
        compartment = self._compartment(credentials, task)

        # 费用兜底：Always Free 只能在租户 Home Region 创建，跨区会直接计费。
        # 免费规格候选一律强制 Home Region；无法识别 Home Region 时拒绝创建。
        home = self._resolve_home_region(identity, credentials)
        if all_free:
            if not home:
                self._warn_once(
                    f"home-unknown:{credentials.get('tenancy_ocid')}",
                    "warning",
                    "无法确定 Home Region，为防跨区计费已跳过创建；请在账号凭证填写 home_region",
                )
                return AttemptResult(
                    ok=True,
                    in_stock=False,
                    message="无法确定 Home Region，为防跨区计费已跳过；请在账号凭证填 home_region",
                    detail={"reason": "home_region_unknown", "candidates": shape_keys},
                    kind="capacity",
                )
            requested = cfg.get("region")
            if requested != home:
                self._warn_once(
                    f"home-force:{credentials.get('tenancy_ocid')}:{requested}:{home}",
                    "warning",
                    f"任务区域 {requested or '(空)'} 非账号主区域 {home}，Always Free 仅主区域免费，已强制使用 {home}",
                )
                cfg["region"] = home
        elif any_free:
            self._warn_once(
                f"mixed-paid:{credentials.get('tenancy_ocid')}",
                "warning",
                "候选规格含非免费规格（可能产生费用），仅 Home Region 的免费部分受保护",
            )
        region = cfg.get("region")
        if region != (task.config or {}).get("region"):
            compute, _, _, _ = self._clients(credentials, region)

        ads = self._list_ad_names(credentials, task, region)
        if not ads:
            return AttemptResult(ok=False, message="未找到可用域", kind="fatal")
        # 轮转遍历所有 AD：OCI 官方明确 AMD E2.1.Micro 在多 AD 区域只能在
        # 某一个特定 AD 创建，随机只挑一个 AD 会把命中率稀释到 1/N。
        rotation = int(getattr(task, "attempts", 0) or 0) % len(ads)
        ad_order = ads[rotation:] + ads[:rotation]
        ad_statuses: dict[str, dict[str, str]] = {}
        available: tuple[str, dict[str, Any]] | None = None
        for ad in ad_order:
            statuses = self.probe_capacities(compute, credentials["tenancy_ocid"], ad, parsed_list)
            ad_statuses[ad] = statuses
            if not statuses:
                # 探测接口整体不可用（权限/异常），停止重复调用避免告警刷屏，直接降级 launch
                break
            for parsed in parsed_list:
                if statuses.get(parsed["label"]) == "AVAILABLE":
                    available = (ad, parsed)
                    break
            if available:
                break

        if available:
            ad, chosen = available
        else:
            # 固定规格（AMD E2.1.Micro）不受容量报告一票否决：容量报告是快照且不
            # 指定 fault_domain，与 launch_instance 的实际可创建性存在时序差，
            # OCI 官方对 Out of host capacity 的建议是换 AD / 直接重试。
            has_fixed_shape = any(not p["ocpu"] for p in parsed_list)
            all_unavailable = bool(ad_statuses) and all(
                st and all(v == "UNAVAILABLE" for v in st.values())
                for st in ad_statuses.values()
            )
            if all_unavailable and not has_fixed_shape:
                return AttemptResult(
                    ok=True,
                    in_stock=False,
                    message=f"{ad_order[0]} 容量报告：{len(ad_statuses)} 个 AD 均无可用主机",
                    detail={"ad": ad_order[0], "ad_statuses": ad_statuses, "statuses": ad_statuses[ad_order[0]]},
                    kind="capacity",
                )
            ad = next((a for a in ad_order if not ad_statuses.get(a)), ad_order[0])
            # 兜底 launch 只从免费候选里按优先级选，避免混选时误打高规格计费
            fallback_list = [p for p in parsed_list if self._is_free_shape(p, allow_high)] or parsed_list
            chosen = fallback_list[0]

        parsed = chosen
        subnet = self._find_subnet(credentials, task, region)
        if not subnet:
            return AttemptResult(
                ok=False,
                message="未找到子网，请在 OCI 创建 VCN/子网后填写 subnet_id",
                kind="fatal",
            )
        # 镜像按选中规格的架构选择（候选可能混用 ARM/AMD）
        image = self._find_image(credentials, task, parsed["arch"], parsed["shape"], region)
        if not image:
            return AttemptResult(ok=False, message="未找到匹配的 Ubuntu 镜像，请手动填写 image_id", kind="fatal")

        boot_gb = max(47, int(cfg.get("boot_volume_gb") or 50))
        shape_config = None
        if parsed["ocpu"]:
            shape_config = LaunchInstanceShapeConfigDetails(
                ocpus=parsed["ocpu"],
                memory_in_gbs=parsed["mem"],
            )

        # 免费额度保护：创建前累计现有实例资源，超过免费上限就不抢，
        # 防止旧机未终止干净时叠加规格导致计费（参考 oracle-watch 实战设计）。
        if not self._within_free_quota(compute, compartment, chosen, credentials, ad, allow_high):
            return AttemptResult(
                ok=True,
                in_stock=False,
                message="免费额度已满（现有实例叠加后超限），跳过创建",
                detail={"ad": ad, "shape": chosen["label"], "reason": "quota_guard", "ad_statuses": ad_statuses},
                kind="capacity",
            )

        ssh_key = credentials.get("ssh_public_key") or cfg.get("ssh_public_key") or ""
        ssh_key_id = None
        pending_private_pem = ""
        pending_public_ssh = ""
        if not ssh_key:
            # 用户未提供公钥：先在内存中生成 ed25519 密钥对，仅在 launch_instance 成功后才落库，
            # 避免容量不足反复失败产生大量孤儿密钥记录。
            try:
                from ..sshkey import generate_keypair

                pending_private_pem, pending_public_ssh = generate_keypair()
                ssh_key = pending_public_ssh
            except Exception as exc:  # noqa: BLE001 生成失败不阻断抢机（实例仍可创建，只是无公钥）
                emit("warning", f"SSH 密钥自动生成失败，本次不带公钥创建：{str(exc)[:150]}", provider=self.type)
        metadata = {"ssh_authorized_keys": ssh_key} if ssh_key else None
        name = f"{cfg.get('display_name_prefix') or 'grab'}-{int(time.time())}"

        details = LaunchInstanceDetails(
            availability_domain=ad,
            compartment_id=compartment,
            display_name=name,
            shape=parsed["shape"],
            subnet_id=subnet,
            source_details=InstanceSourceViaImageDetails(
                image_id=image,
                boot_volume_size_in_gbs=boot_gb,
            ),
            create_vnic_details=CreateVnicDetails(assign_public_ip=True, subnet_id=subnet),
            shape_config=shape_config,
            metadata=metadata,
        )

        try:
            resp = compute.launch_instance(launch_instance_details=details)
            inst = resp.data
            if pending_private_pem and pending_public_ssh:
                try:
                    from ..database import SessionLocal
                    from ..models import SshKey
                    from ..sshkey import encrypt_private, fingerprint

                    kdb = SessionLocal()
                    try:
                        krow = SshKey(
                            name=f"auto-{task.name}-{int(time.time())}",
                            public_key=pending_public_ssh,
                            private_key_enc=encrypt_private(pending_private_pem),
                            fingerprint=fingerprint(pending_public_ssh),
                        )
                        kdb.add(krow)
                        kdb.commit()
                        kdb.refresh(krow)
                        ssh_key_id = krow.id
                    finally:
                        kdb.close()
                    emit("info", f"已为任务「{task.name}」保存自动生成的 SSH 密钥对（#{ssh_key_id}）", provider=self.type)
                except Exception as kexc:  # noqa: BLE001
                    emit("warning", f"SSH 私钥落库失败（实例已创建 {inst.id}）：{str(kexc)[:150]}", provider=self.type)
            emit(
                "success",
                f"抢到 Oracle {parsed['shape']} {ad} · {inst.id}",
                provider=self.type,
                task_id=task.id,
                data={"instance_id": inst.id, "shape": parsed["shape"], "ad": ad},
            )
            return AttemptResult(
                ok=True,
                won=True,
                in_stock=True,
                message=f"实例创建成功 {inst.id}",
                detail={"instance_id": inst.id, "display_name": name, "ad": ad},
                acquisition={
                    "shape": parsed["shape"],
                    "region": region or "",
                    "identifier": inst.id,
                    "detail": {"display_name": name, "ad": ad, "ocpu": parsed["ocpu"],
                               "memory": parsed["mem"], "ssh_key_id": ssh_key_id},
                },
            )
        except Exception as exc:  # noqa: BLE001
            raw = str(exc)
            msg = friendly_error(raw, ad)
            kind = classify_error(raw + " " + brief_error(raw))
            cooldown = self.RATE_LIMIT_COOLDOWN if kind == "rate_limit" else 0
            return AttemptResult(
                ok=kind in ("capacity", "unknown"),
                in_stock=False,
                message=msg,
                detail={"ad": ad, "kind": kind, "ad_statuses": ad_statuses, "raw_error": raw[:1200]},
                kind=kind,
                cooldown_sec=cooldown,
            )

    def resize_instance(
        self,
        credentials: dict[str, Any],
        instance_id: str,
        region: str | None,
        target_ocpu: float,
        target_mem: float,
        allow_high: bool | None = None,
        avoid_downtime: bool = False,
        compartment: str | None = None,
    ) -> dict[str, Any]:
        """扩容现有 A1.Flex 实例（update_instance shape_config），带免费额度兜底。

        免费扩容仅限 Home Region，避免跨区产生费用；目标规格与账号下其他 A1
        实例合计不能超过当前免费额度（PAYG 开 4/24，关 2/12）。
        """
        from oci.core.models import UpdateInstanceDetails, UpdateInstanceShapeConfigDetails

        effective_region = region or credentials.get("region")
        manual_home = (credentials.get("home_region") or "").strip()
        if manual_home and effective_region and effective_region != manual_home:
            return {"ok": False, "error": f"免费扩容仅支持账号主区域 {manual_home}，当前区域 {effective_region} 的实例可能产生费用"}
        try:
            compute, identity, _, _ = self._clients(credentials, effective_region)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"创建 OCI 客户端失败：{friendly_error(str(exc))}"}
        home = self._resolve_home_region(identity, credentials)
        if not home:
            return {"ok": False, "error": "无法确定账号主区域，请先在账号凭证填写 home_region"}
        if effective_region and effective_region != home:
            return {"ok": False, "error": f"免费扩容仅支持账号主区域 {home}，当前区域 {effective_region} 的实例可能产生费用"}
        if effective_region != home:
            effective_region = home
            compute, _, _, _ = self._clients(credentials, home)

        try:
            target_ocpu = float(target_ocpu)
            target_mem = float(target_mem)
        except (TypeError, ValueError):
            return {"ok": False, "error": "目标 OCPU/内存必须为数字"}
        allow_high = self._allow_high_spec({}) if allow_high is None else allow_high
        limit_ocpu, limit_mem = self._free_arm_limits(allow_high)
        if target_ocpu <= 0 or abs(target_mem - target_ocpu * 6) > 0.01:
            return {"ok": False, "error": "A1.Flex 内存需为 OCPU × 6（如 2/12、4/24）"}
        if target_ocpu > limit_ocpu or target_mem > limit_mem:
            return {"ok": False, "error": f"目标 {target_ocpu:g}/{target_mem:g} 超出当前免费额度 {limit_ocpu}/{limit_mem}（PAYG 开关={'开' if allow_high else '关'}）"}

        try:
            inst = compute.get_instance(instance_id=instance_id).data
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": friendly_error(str(exc), effective_region or "")}
        if getattr(inst, "shape", "") != "VM.Standard.A1.Flex":
            return {"ok": False, "error": "仅 A1.Flex（ARM）实例支持调整 OCPU/内存，AMD E2.1.Micro 为固定规格"}
        if getattr(inst, "lifecycle_state", "") not in ("RUNNING", "STOPPED"):
            return {"ok": False, "error": f"实例当前状态 {getattr(inst, 'lifecycle_state', '')} 不支持扩容"}
        cur_sc = getattr(inst, "shape_config", None)
        cur_ocpu = float(getattr(cur_sc, "ocpus", 0) or 0)
        cur_mem = float(getattr(cur_sc, "memory_in_gbs", 0) or 0)
        if target_ocpu <= cur_ocpu and target_mem <= cur_mem:
            return {"ok": False, "error": f"目标规格不高于当前 {cur_ocpu:g}/{cur_mem:g}，无需扩容"}

        # 统计主区域其他 A1.Flex 已占免费额度，防止扩容后叠加计费
        compartment = compartment or credentials.get("compartment_ocid") or credentials["tenancy_ocid"]
        used_ocpu = used_mem = 0.0
        try:
            c, _, _, _ = self._clients(credentials, home)
            for i in c.list_instances(compartment_id=compartment).data:
                if (getattr(i, "shape", "") != "VM.Standard.A1.Flex"
                        or getattr(i, "id", "") == instance_id
                        or getattr(i, "lifecycle_state", "") in ("TERMINATED", "TERMINATING")):
                    continue
                sc = getattr(i, "shape_config", None)
                used_ocpu += float(getattr(sc, "ocpus", 0) or 0)
                used_mem += float(getattr(sc, "memory_in_gbs", 0) or 0)
        except Exception:  # noqa: BLE001 统计失败仍受目标上限保护
            pass
        if used_ocpu + target_ocpu > limit_ocpu or used_mem + target_mem > limit_mem:
            return {"ok": False, "error": f"其他 A1 实例已占用 {used_ocpu:g}/{used_mem:g}，扩容后超过免费额度 {limit_ocpu}/{limit_mem}"}

        details = UpdateInstanceDetails(
            shape="VM.Standard.A1.Flex",
            shape_config=UpdateInstanceShapeConfigDetails(ocpus=target_ocpu, memory_in_gbs=target_mem),
            update_operation_constraint="AVOID_DOWNTIME" if avoid_downtime else "ALLOW_DOWNTIME",
        )
        name = getattr(inst, "display_name", "") or instance_id
        try:
            compute.update_instance(instance_id=instance_id, update_instance_details=details)
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "error": f"{name} 扩容到 {target_ocpu:g}C/{target_mem:g}G 失败：{friendly_error(str(exc), effective_region or '')}",
            }
        emit("success", f"实例扩容成功 {name}：{cur_ocpu:g}/{cur_mem:g} → {target_ocpu:g}/{target_mem:g}", provider=self.type)
        return {
            "ok": True, "instance_id": instance_id, "region": home,
            "ocpu": target_ocpu, "memory_gb": target_mem,
            "reboot_maybe": not avoid_downtime,
            "message": f"{name} 已扩容至 {target_ocpu:g}C/{target_mem:g}G",
        }

    def _attempt_expand(self, task: Task, account: Account, credentials: dict[str, Any], cfg: dict[str, Any]) -> AttemptResult:
        """扩容模式：不新建实例，把现有 A1.Flex 扩到免费额度上限（或任务指定目标）。"""
        allow_high = self._allow_high_spec(cfg)
        limit_ocpu, limit_mem = self._free_arm_limits(allow_high)
        try:
            target_ocpu = float(cfg.get("target_ocpu") or limit_ocpu)
            target_mem = float(cfg.get("target_mem_gb") or target_ocpu * 6)
        except (TypeError, ValueError):
            return AttemptResult(ok=False, message="扩容目标 OCPU/内存无效", kind="fatal")
        if not (1 <= target_ocpu <= 4):
            return AttemptResult(ok=False, message="扩容目标 OCPU 需在 1~4 之间", kind="fatal")
        try:
            _, identity, _, _ = self._clients(credentials, cfg.get("region"))
            home = self._resolve_home_region(identity, credentials)
        except Exception as exc:  # noqa: BLE001
            return AttemptResult(ok=False, message=f"创建 OCI 客户端失败：{friendly_error(str(exc))}", kind="fatal")
        if not home:
            return AttemptResult(ok=True, in_stock=False, message="无法确定账号主区域，为防计费跳过扩容", kind="capacity")
        compute, _, _, _ = self._clients(credentials, home)
        compartment = self._compartment(credentials, task)
        try:
            insts = compute.list_instances(compartment_id=compartment).data
        except Exception as exc:  # noqa: BLE001
            return AttemptResult(ok=True, in_stock=False, message=friendly_error(str(exc), home), kind=classify_error(str(exc)))
        chosen_id = str(cfg.get("target_instance_id") or "").strip()
        if chosen_id:
            target = next((i for i in insts if getattr(i, "id", "") == chosen_id), None)
            if target is None:
                return AttemptResult(
                    ok=True, in_stock=False,
                    message=f"指定实例 {chosen_id[:16]} 不在账号主区域或不存在，请重新选择",
                    detail={"mode": "expand", "target_instance_id": chosen_id},
                    kind="capacity",
                )
            if (getattr(target, "shape", "") != "VM.Standard.A1.Flex"
                    or getattr(target, "lifecycle_state", "") not in ("RUNNING", "STOPPED")):
                return AttemptResult(
                    ok=True, in_stock=False,
                    message="指定实例不是可扩容的 A1.Flex 或状态不允许",
                    detail={"mode": "expand", "target_instance_id": chosen_id},
                    kind="capacity",
                )
            sc = getattr(target, "shape_config", None)
            cur_ocpu = float(getattr(sc, "ocpus", 0) or 0)
            if cur_ocpu >= target_ocpu:
                return AttemptResult(
                    ok=True, in_stock=False,
                    message=f"指定实例已达到 {cur_ocpu:g}C，无需扩容",
                    detail={"mode": "expand", "target_instance_id": chosen_id},
                    kind="capacity",
                )
            inst = target
        else:
            candidates = []
            for i in insts:
                if (getattr(i, "shape", "") != "VM.Standard.A1.Flex"
                        or getattr(i, "lifecycle_state", "") not in ("RUNNING", "STOPPED")):
                    continue
                sc = getattr(i, "shape_config", None)
                ocpu = float(getattr(sc, "ocpus", 0) or 0)
                if ocpu < target_ocpu:
                    candidates.append((ocpu, i))
            if not candidates:
                return AttemptResult(
                    ok=True, in_stock=False,
                    message=f"现有 A1 实例均已达到 {target_ocpu:g}C/{target_mem:g}G，无需扩容",
                    detail={"mode": "expand", "target_ocpu": target_ocpu, "target_mem": target_mem},
                    kind="capacity",
                )
            candidates.sort(key=lambda x: x[0])
            inst = candidates[0][1]
        # 默认尽量避免重启：需要重启才能扩时直接失败、不改动实例
        avoid_downtime = cfg.get("avoid_downtime")
        if avoid_downtime is None:
            avoid_downtime = True
        res = self.resize_instance(
            credentials, inst.id, home, target_ocpu, target_mem,
            allow_high=allow_high, avoid_downtime=bool(avoid_downtime), compartment=compartment,
        )
        if not res["ok"]:
            return AttemptResult(
                ok=True, in_stock=False, message=res["error"],
                detail={"mode": "expand", "instance_id": inst.id, "target_ocpu": target_ocpu, "target_mem": target_mem},
                kind="capacity",
            )
        return AttemptResult(
            ok=True, won=True, in_stock=True,
            message=res["message"],
            detail={"mode": "expand", "instance_id": inst.id, "ocpu": target_ocpu, "memory_gb": target_mem,
                    "reboot_maybe": res["reboot_maybe"]},
            acquisition={
                "shape": "VM.Standard.A1.Flex", "region": home, "identifier": inst.id,
                "detail": {"display_name": getattr(inst, "display_name", "") or inst.id,
                           "action": "resize", "ocpu": target_ocpu, "memory": target_mem},
            },
        )

    # ---------- 预算 / 熔断 ----------
    def check_budget(self, credentials: dict[str, Any], compartment: str, limit: float) -> tuple[float, bool]:
        """返回 (本月费用折合美元, 是否超预算)。优先 Budgets API，回退 Usage API。

        关键：熔断阈值 limit 以美元计，而 Usage API 在不同账号/账单配置下可能
        返回非美元币种。必须先把查到的金额按 currency 换算成美元再比较，
        否则会出现误触发（如 5 CNY 当 5 USD）或漏触发（如 0.7 CNY 当 0.7 USD）。
        """
        amount = 0.0  # 美元
        try:
            from ..database import SessionLocal
            from ..fx import get_rates, to_usd

            db = SessionLocal()
            try:
                rates = get_rates(db)
            finally:
                db.close()

            _, _, budget_client, usage = self._clients(credentials)
            # Usage API 优先：它带 currency 字段，能可靠换算成美元。
            # Budget.actual_spend 没有币种字段（SDK 模型确认），假设美元会算错，
            # 仅作为对照参考，不作为熔断主依据。
            #
            # 关键：Usage 查询失败（尤其 404 NotAuthorizedOrNotFound，多为 home region
            # 未配置）不能中断整个核对，否则 Budget 兜底完全不执行，只会打印
            # "预算核对失败：{...404...}" 而拿不到任何费用数据。
            # 另外：Usage 失败先记下原因不立即 emit，等 Budget 兜底结果出来后合并成
            # 一条提示，避免每轮核对刷两条 warning（404 + 兜底成功）。
            usage_error = ""
            if usage is not None:
                try:
                    by_currency = self._usage_cost_by_currency(
                        usage, compartment, self._tenant_ocid(credentials))
                    for cur, val in by_currency.items():
                        usd = to_usd(val, cur, rates)
                        if cur.upper() != "USD" and val:
                            emit("info", f"账单币种 {cur} {val:.4f} → 折合 ${usd:.4f}（汇率 1USD={rates.get(cur.upper(), 1):g}）",
                                 provider=self.type)
                        amount += usd
                except Exception as ue:  # noqa: BLE001
                    msg = str(ue)
                    if "404" in msg or "NotAuthorizedOrNotFound" in msg:
                        usage_error = "Usage API 404（费用数据只在 Home Region，需填 home_region 或开通 Usage 权限）"
                    else:
                        usage_error = f"Usage API 查询失败：{msg[:120]}"
            # Budgets API 仅在没有 Usage 数据时兜底（此时无法获知币种，只能原样用）
            if amount <= 0 and budget_client is not None:
                try:
                    budgets = budget_client.list_budgets(compartment_id=compartment).data
                    for b in budgets:
                        if b.actual_spend is not None:
                            amount = max(amount, float(b.actual_spend))
                    if amount > 0:
                        # 兜底成功 → 熔断功能正常，合并成一条 info（不再是两条 warning）
                        if usage_error:
                            emit("info",
                                 f"{usage_error}；已用 Budget.actual_spend ${amount:.4f} 兜底，熔断正常。"
                                 "（币种未知，若为 SGD 等非美元会偏高；可在账号页「诊断费用」定位或用面板填 home_region）",
                                 provider=self.type)
                        else:
                            emit("info", f"Usage 无数据，用 Budget.actual_spend ${amount:.4f} 兜底（币种未知，若为 SGD 等非美元会偏高）",
                                 provider=self.type)
                except Exception as be:  # noqa: BLE001
                    # 兜底也失败才升级为 warning——此时才真正影响准确性
                    prefix = f"{usage_error}；" if usage_error else ""
                    emit("warning", f"{prefix}Budgets 兜底也失败：{str(be)[:160]}。请用「诊断费用」检查 home_region 与账单权限。",
                         provider=self.type)
        except Exception as exc:  # noqa: BLE001
            emit("warning", f"预算核对失败：{str(exc)[:200]}", provider=self.type)
            return 0.0, False
        return amount, amount >= limit

    def _usage_request(self, usage_client, tenant_ocid: str, query_type: str,
                       group_by: list[str], filt=None):
        """构造 OCI Usage API 请求（SDK 2.x 结构化参数）。

        关键：SDK 2.150 的 RequestSummarizedUsagesDetails 合法字段只有
        tenant_id / time_usage_started / time_usage_ended / granularity / query_type /
        group_by / group_by_tag / filter / forecast / compartment_depth / is_aggregate_by_time。
        **没有** query(SQL 字符串)、compartment_id、billing_start/end 这些旧字段——
        旧代码传这些无效字段且漏传必填的 tenant_id，服务端即返回 404 NotAuthorizedOrNotFound。
        tenant_id 必须是 tenancy OCID（ocid1.tenancy.oc1.. 开头），不能是 compartment OCID。
        """
        from oci.usage_api.models import RequestSummarizedUsagesDetails

        now = datetime.now(timezone.utc)
        # OCI Usage API 对时间精度有严格要求（按 granularity）：
        #   MONTHLY → 月初 00:00:00；DAILY → 任意天 00:00:00；HOURLY → 整点。
        # 传带时分秒/微秒的时刻会报 400 "Passed UTC date does not have the right precision"。
        # start 用本月 1 号 00:00:00；end 用「明天」00:00:00（endTime 是 exclusive，
        # 这样才覆盖今天全天）。不能用 now，也不能用今天 00:00:00（会漏今天）。
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        kwargs = dict(
            tenant_id=tenant_ocid,
            time_usage_started=start,
            time_usage_ended=end,
            # TOTAL 虽在 SDK 枚举里，但服务端未实现，传了会报 400 Unknown Granularity。
            # DAILY 按天返回多条，费用由调用方逐条累加，等价于月总额，且最稳。
            granularity="DAILY",
            query_type=query_type,
            group_by=group_by,
        )
        if filt is not None:
            kwargs["filter"] = filt
        req = RequestSummarizedUsagesDetails(**kwargs)
        return usage_client.request_summarized_usages(request_summarized_usages_details=req)

    @staticmethod
    def _tenant_ocid(credentials: dict[str, Any]) -> str:
        """Usage API 的 tenant_id 必须是 tenancy OCID，绝不传 compartment OCID。"""
        return credentials.get("tenancy_ocid") or ""

    def _usage_cost_by_currency(self, usage_client, compartment: str, tenant_ocid: str) -> dict[str, float]:
        """用 Usage API 查询本月至今费用，按币种分组返回 {币种: 金额}。

        SDK 2.x：query_type=COST + group_by=['currency']，从具名的
        UsageSummary.computed_amount / .currency 取值（不是旧的 rows 数组）。
        """
        resp = self._usage_request(usage_client, tenant_ocid, "COST", ["currency"])
        totals: dict[str, float] = {}
        for item in resp.data.items or []:
            amount = getattr(item, "computed_amount", None)
            cur = getattr(item, "currency", "") or "USD"
            if amount is None:
                continue
            try:
                amt = float(amount)
            except (TypeError, ValueError):
                continue
            totals[cur] = totals.get(cur, 0.0) + amt
        return totals

    @staticmethod
    def _usage_cost(usage_client, compartment: str) -> float:
        """费用 fallback：把各币种金额简单相加（当 USD，粗口径）。"""
        # 该静态方法保留给外部调用兼容；实际查询走实例方法 _usage_cost_by_currency。
        return 0.0

    def stop_all(self, account: Account, credentials: dict[str, Any]) -> int:
        """熔断：停止该账号下所有运行中的实例（只停不删），跳过保护名单，覆盖多区域。"""
        compartment = credentials.get("compartment_ocid") or credentials["tenancy_ocid"]
        protected = self._protected_ids(credentials, getattr(account, "id", None))

        stopped = 0
        for region in self._regions_for(credentials):
            try:
                compute, _, _, _ = self._clients(credentials, region)
                instances = compute.list_instances(compartment_id=compartment).data
            except Exception as exc:  # noqa: BLE001
                emit("danger", f"列举实例失败（{region or '默认'}）：{str(exc)[:200]}", provider=self.type)
                continue
            for inst in instances:
                if inst.id in protected or inst.lifecycle_state != "RUNNING":
                    continue
                try:
                    compute.instance_action(instance_id=inst.id, action="STOP")
                    stopped += 1
                    emit("warning", f"熔断停机：{inst.display_name} ({inst.id})", provider=self.type)
                except Exception as exc:  # noqa: BLE001
                    emit("danger", f"停机失败 {inst.id}：{str(exc)[:200]}", provider=self.type)
        return stopped

    def selective_stop_for_budget(
        self,
        credentials: dict[str, Any],
        stop_paid: bool,
        account_id: int | None = None,
    ) -> dict:
        """预算超支的选择性停机（方案 B），返回处理摘要。

        规则（按用户确认的额度模型）：
          - 付费规格实例（非 E2.1.Micro / 非 A1.Flex）→ 产生费用即停对应实例，
            受 stop_paid 开关控制（关闭则只告警不停）。
          - 免费 ARM（A1.Flex，仅 Home Region）→ 所有 A1 共享一个免费池：
            PAYG 高规格开关开启按 4 OCPU / 24GB（3000+18000 小时），未开启按 2/12
            （1500+9000 小时）；超额计费时按创建时间倒序停最新的 ARM，直到回到额度内。
            非 Home Region 的 A1.Flex 属付费规格，按付费规则处理。
          - 免费 AMD（E2.1.Micro）→ 单独算、不占 ARM 池，始终保留不动。
        只停不删，跳过保护名单，覆盖多区域；DRY_RUN 由调用方统一处理。
        """
        compartment = credentials.get("compartment_ocid") or credentials["tenancy_ocid"]
        protected = self._protected_ids(credentials, account_id)
        allow_high = self._allow_high_spec({})
        arm_limit_ocpu, arm_limit_mem = self._free_arm_limits(allow_high)
        try:
            _, identity, _, _ = self._clients(credentials)
            home = self._resolve_home_region(identity, credentials)
        except Exception:  # noqa: BLE001
            home = ""

        instances_with_client: list[tuple[Any, Any, str | None]] = []
        for region in self._regions_for(credentials):
            try:
                compute, _, _, _ = self._clients(credentials, region)
                for i in compute.list_instances(compartment_id=compartment).data:
                    if getattr(i, "lifecycle_state", "") == "RUNNING" and i.id not in protected:
                        instances_with_client.append((i, compute, region))
            except Exception as exc:  # noqa: BLE001
                emit("danger", f"列举实例失败（{region or '默认'}）：{str(exc)[:200]}", provider=self.type)

        def shape_of(i):
            return getattr(i, "shape", "") or ""

        def arm_usage(insts):
            ocpu = mem = 0.0
            for i, _ in insts:
                sc = getattr(i, "shape_config", None)
                ocpu += float(getattr(sc, "ocpus", 0) or 0)
                mem += float(getattr(sc, "memory_in_gbs", 0) or 0)
            return ocpu, mem

        def do_stop(i, compute, bucket):
            try:
                compute.instance_action(instance_id=i.id, action="STOP")
                bucket.append({"id": i.id, "name": getattr(i, "display_name", "") or i.id})
                emit("warning", f"预算区分停机：{getattr(i, 'display_name', i.id)} ({i.shape})", provider=self.type)
                return True
            except Exception as exc:  # noqa: BLE001
                emit("danger", f"停机失败 {i.id}：{str(exc)[:200]}", provider=self.type)
                return False

        result: dict = {
            "paid_stopped": [], "paid_kept": [], "arm_stopped": [],
            "amd_kept": 0, "arm_ocpu": 0.0, "arm_mem": 0.0, "stop_paid": stop_paid,
        }

        def is_free_arm(i, region):
            if shape_of(i) != "VM.Standard.A1.Flex":
                return False
            if not home:
                return True  # 无法识别 home region 时保守按免费池处理
            return region == home or (region is None and not credentials.get("region"))

        # 1) 付费规格：存在即计费，停对应实例（开关控制）
        paid = [
            (i, c) for i, c, r in instances_with_client
            if shape_of(i) != "VM.Standard.E2.1.Micro" and not is_free_arm(i, r)
        ]
        for i, c in paid:
            if stop_paid:
                do_stop(i, c, result["paid_stopped"])
            else:
                result["paid_kept"].append({"id": i.id, "name": getattr(i, "display_name", "") or i.id})

        # 2) ARM 免费池：超额才停，按创建时间倒序停最新，回到当前额度为止
        arms = [(i, c) for i, c, r in instances_with_client if is_free_arm(i, r)]
        ocpu, mem = arm_usage(arms)
        result["arm_ocpu"], result["arm_mem"] = round(ocpu, 2), round(mem, 2)
        if ocpu > arm_limit_ocpu or mem > arm_limit_mem:
            arms_sorted = sorted(
                arms,
                key=lambda x: (getattr(x[0], "time_created", None) or datetime.min.replace(tzinfo=timezone.utc)),
                reverse=True,
            )
            for i, c in arms_sorted:
                if ocpu <= arm_limit_ocpu and mem <= arm_limit_mem:
                    break
                sc = getattr(i, "shape_config", None)
                i_ocpu = float(getattr(sc, "ocpus", 0) or 0)
                i_mem = float(getattr(sc, "memory_in_gbs", 0) or 0)
                if do_stop(i, c, result["arm_stopped"]):
                    ocpu -= i_ocpu
                    mem -= i_mem
            result["arm_ocpu"], result["arm_mem"] = round(max(0, ocpu), 2), round(max(0, mem), 2)

        # 3) AMD 免费：保留不动
        result["amd_kept"] = sum(1 for i, _, _ in instances_with_client if shape_of(i) == "VM.Standard.E2.1.Micro")
        return result

    def list_instances(self, credentials: dict[str, Any], region: str | None = None) -> list[dict[str, Any]]:
        """列出该账号在指定区域的实例，附带主网卡公网 IP 与规格详情。

        供面板「我的机器」展示。只读取，不改动任何实例。
        公网 IP 通过 VNIC attachment → get_vnic 获取（Instance 本身不含 IP）。
        """
        import oci

        signer = oci.signer.Signer(
            credentials["tenancy_ocid"],
            credentials["user_ocid"],
            credentials["fingerprint"],
            "",
            credentials.get("private_key_passphrase") or None,
            private_key_content=credentials["private_key"],
        )
        region = region or credentials.get("region")
        cfg = {
            "region": region,
            "user": credentials["user_ocid"],
            "tenancy": credentials["tenancy_ocid"],
            "fingerprint": credentials["fingerprint"],
            "key_file": "",
        }
        retry = self._retry_strategy(oci)
        compute = oci.core.ComputeClient(cfg, signer=signer, retry_strategy=retry)
        network = oci.core.VirtualNetworkClient(cfg, signer=signer, retry_strategy=retry)
        compartment = credentials.get("compartment_ocid") or credentials["tenancy_ocid"]

        instances = compute.list_instances(compartment_id=compartment).data
        out: list[dict[str, Any]] = []
        for inst in instances:
            sc = getattr(inst, "shape_config", None)
            public_ip = private_ip = ""
            # 公网 IP 在 Vnic 对象上（is_primary 也是 Vnic 的属性，VnicAttachment 没有），
            # 必须遍历 attachment → get_vnic 后判断。优先主 VNIC，兜底取第一个有公网 IP 的。
            try:
                attachments = compute.list_vnic_attachments(
                    compartment_id=compartment, instance_id=inst.id
                ).data
                fallback = None
                for att in attachments:
                    if not getattr(att, "vnic_id", None):
                        continue
                    vnic = network.get_vnic(vnic_id=att.vnic_id).data
                    ip = getattr(vnic, "public_ip", "") or ""
                    priv = getattr(vnic, "private_ip", "") or ""
                    if getattr(vnic, "is_primary", False):
                        public_ip, private_ip = ip, priv
                        break
                    if fallback is None and (ip or priv):
                        fallback = (ip, priv)
                if not public_ip and not private_ip and fallback:
                    public_ip, private_ip = fallback
            except Exception:  # noqa: BLE001 单台 IP 查询失败不影响整批
                pass
            out.append({
                "id": inst.id,
                "display_name": getattr(inst, "display_name", "") or "",
                "shape": getattr(inst, "shape", "") or "",
                "lifecycle_state": getattr(inst, "lifecycle_state", "") or "",
                "availability_domain": getattr(inst, "availability_domain", "") or "",
                "region": region or "",
                "ocpu": float(getattr(sc, "ocpus", 0) or 0) if sc else 0.0,
                "memory_gb": float(getattr(sc, "memory_in_gbs", 0) or 0) if sc else 0.0,
                "public_ip": public_ip,
                "private_ip": private_ip,
                # 实例创建时注入的公钥（来自 metadata），用于导入密钥时自动匹配机器
                "authorized_keys": (getattr(inst, "metadata", None) or {}).get("ssh_authorized_keys", "") or "",
                "time_created": getattr(inst, "time_created", None).isoformat()
                if getattr(inst, "time_created", None) else "",
            })
        return out

    def check_bandwidth(self, credentials: dict[str, Any], compartment: str) -> dict:
        """查询本月公网出站流量（GB），用于面板展示与预警。

        Oracle Always Free 每月前 10TB（10240 GB）出站流量免费，账号级共享。
        免费额度内 computedAmount=0，必须查用量（queryType=USAGE）看 computedQuantity。
        流量行 service=Virtual Cloud Network + skuName 含 Outbound Data Transfer。
        同一 SKU 会因币种重复出现，按 (region,sku,数量) 去重，避免翻倍。
        """
        from datetime import datetime as _dt
        from datetime import timezone as _tz

        now = _dt.now(_tz.utc)
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        _, _, _, usage = self._clients(credentials)
        if usage is None:
            return {"used_gb": 0.0, "quota_gb": 10240.0, "pct": 0.0, "error": "Usage API 不可用"}

        # SDK 2.x 结构化查询：query_type=USAGE + group_by。
        # 关键：不在服务端用 service filter 限定 VCN——OCI 各账号/区域对流量行的
        # service 命名不统一（"Virtual Cloud Network" / "Networking" 等），一旦命名
        # 不匹配会把数据全滤掉，表现为"费用正常但流量永远 0"。改为宽松查询，
        # 在代码里按 SKU 关键词识别出站流量，更可控且便于诊断。
        tenant = self._tenant_ocid(credentials)
        # group_by 字段必须与诊断「流量原始行」一致（4 字段，不含 region）：
        # 实测加 region 维度会让 OCI 返回 400 InvalidParameter，
        # 且 region+skuName 组合会把同一流量拆成多行导致重复计数。
        try:
            resp = self._usage_request(
                usage, tenant, "USAGE",
                ["service", "skuName", "unit", "currency"],
            )
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if "404" in msg or "NotAuthorizedOrNotFound" in msg:
                emit("warning",
                     "流量查询 API 404：请确认账号凭证 home_region 正确，"
                     "且该用户组有 read usage-report 权限（tenancy 根策略）。",
                     provider=self.type)
            raise

        # 出站流量 SKU 关键词（兼容不同命名）；入站流量排除（入站免费且不计费）。
        OUTBOUND_KEYS = ("outbound data transfer", "data transfer out", "egress", "data transfer")
        INBOUND_KEYS = ("inbound", "ingress", "transfer in", "data transfer in")
        seen: set[tuple] = set()
        total_gb = 0.0
        by_region: dict[str, float] = {}
        for item in resp.data.items or []:
            sku = getattr(item, "sku_name", "") or ""
            sku_l = sku.lower()
            if not any(k in sku_l for k in OUTBOUND_KEYS):
                continue
            if any(k in sku_l for k in INBOUND_KEYS):
                continue
            service = getattr(item, "service", "") or ""
            # 不按 region 分组（加了会 400），改用 service 作为分组维度展示
            region = getattr(item, "region", "") or service or "全部"
            unit = (getattr(item, "unit", "") or "").lower()
            qty = getattr(item, "computed_quantity", None)
            if qty is None:
                continue
            try:
                qty = float(qty)
            except (TypeError, ValueError):
                continue
            # 统一换算成 GB（OCI 可能返回 GB/TB/MB/KB/Bytes）
            if "tb" in unit:
                qty *= 1024
            elif "mb" in unit:
                qty /= 1024
            elif "kb" in unit:
                qty /= 1024 * 1024
            elif "byte" in unit:
                qty /= 1024 ** 3
            # 去重：同一 day+service+region+sku+unit+qty 只算一次（多币种重复行，但不误去重不同日期）
            day = str(getattr(item, "time_usage_started", "") or "")
            key = (day, service, region, sku, unit, qty)
            if key in seen:
                continue
            seen.add(key)
            total_gb += qty
            by_region[region] = by_region.get(region, 0.0) + qty

        quota = 10240.0
        # 下月 1 号 UTC 0 点重置
        if start.month == 12:
            reset = start.replace(year=start.year + 1, month=1)
        else:
            reset = start.replace(month=start.month + 1)
        return {
            "used_gb": round(total_gb, 2),
            "quota_gb": quota,
            "pct": round(total_gb / quota * 100, 4) if quota else 0.0,
            "by_region": {k: round(v, 2) for k, v in by_region.items()},
            "reset_at": reset.isoformat(),
        }

    def cut_network(
        self,
        credentials: dict[str, Any],
        instance_ids: list[str] | None = None,
        account_id: int | None = None,
    ) -> dict:
        """断网止血：删除实例主网卡的临时公网 IP（实例保持 RUNNING，IP 会变）。

        跳过保护名单并覆盖多区域。返回 {"cut": [...], "saved": [...], "errors": [...]}。
        saved 里保存了 vnic_id / private_ip_id / region，供 restore_network() 重新分配公网 IP。
        """
        import oci

        compartment = credentials.get("compartment_ocid") or credentials["tenancy_ocid"]
        protected = self._protected_ids(credentials, account_id)

        result: dict = {"cut": [], "saved": [], "errors": []}
        for region in self._regions_for(credentials):
            try:
                compute, _, _, _ = self._clients(credentials, region)
                network = self._network_client(credentials, region)
                instances = compute.list_instances(compartment_id=compartment).data
            except Exception as exc:  # noqa: BLE001
                result["errors"].append({"region": region or "", "error": str(exc)[:200]})
                continue
            for inst in instances:
                if getattr(inst, "lifecycle_state", "") != "RUNNING":
                    continue
                if inst.id in protected:
                    continue
                if instance_ids and inst.id not in instance_ids:
                    continue
                try:
                    atts = compute.list_vnic_attachments(compartment_id=compartment, instance_id=inst.id).data
                    for att in atts:
                        vnic = network.get_vnic(vnic_id=att.vnic_id).data
                        pub_addr = getattr(vnic, "public_ip", "")
                        if not pub_addr:
                            continue
                        pip = network.get_public_ip_by_ip_address(
                            oci.core.models.GetPublicIpByIpAddressDetails(ip_address=pub_addr)
                        ).data
                        # 记录恢复所需信息（private_ip_id 与 region 用于重新分配公网 IP）
                        saved_item = {
                            "instance_id": inst.id,
                            "vnic_id": att.vnic_id,
                            "private_ip_id": getattr(pip, "private_ip_id", "") if pip else "",
                            "old_public_ip": pub_addr,
                            "region": region or credentials.get("region") or "",
                        }
                        if pip and getattr(pip, "id", None):
                            network.delete_public_ip(public_ip_id=pip.id)
                            result["cut"].append(inst.id)
                            result["saved"].append(saved_item)
                            emit("warning", f"流量断网：已移除 {inst.display_name} 的公网 IP {pub_addr}", provider=self.type)
                        else:
                            result["errors"].append({"instance_id": inst.id, "error": f"未找到公网 IP {pub_addr} 的 PublicIp 记录，跳过断网"})
                        break
                except Exception as exc:  # noqa: BLE001
                    result["errors"].append({"instance_id": inst.id, "error": str(exc)[:200]})
        return result

    def restore_network(self, credentials: dict[str, Any], saved: list[dict]) -> dict:
        """恢复网络：按 saved 里的 private_ip_id 和 region 重新分配临时公网 IP。"""
        import oci

        compartment = credentials.get("compartment_ocid") or credentials["tenancy_ocid"]
        clients_by_region: dict[str, Any] = {}
        result: dict = {"restored": [], "errors": [], "restored_ids": []}
        for item in saved:
            pip_id = item.get("private_ip_id")
            if not pip_id:
                continue
            region = item.get("region") or credentials.get("region") or ""
            if region not in clients_by_region:
                clients_by_region[region] = self._network_client(credentials, region or None)
            network = clients_by_region[region]
            try:
                details = oci.core.models.CreatePublicIpDetails(
                    compartment_id=compartment,
                    lifetime=oci.core.models.CreatePublicIpDetails.LIFETIME_EPHEMERAL,
                    private_ip_id=pip_id,
                )
                resp = network.create_public_ip(create_public_ip_details=details)
                result["restored"].append({"instance_id": item.get("instance_id"), "public_ip": resp.data.ip_address})
                result["restored_ids"].append(pip_id)
                emit("success", f"流量恢复：{item.get('instance_id')} 新公网 IP {resp.data.ip_address}", provider=self.type)
            except Exception as exc:  # noqa: BLE001
                result["errors"].append({"instance_id": item.get("instance_id"), "private_ip_id": pip_id, "error": str(exc)[:200]})
        return result
