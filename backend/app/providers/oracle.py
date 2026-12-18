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

TRANSIENT_PATTERNS = [
    "out of host capacity",
    "out of capacity",
    "too many requests",
    "internal error",
    "bad gateway",
    "service unavailable",
    "temporarily unavailable",
]


def _is_transient(msg: str) -> bool:
    low = (msg or "").lower()
    return any(p in low for p in TRANSIENT_PATTERNS) or "429" in low or "502" in low


class OracleProvider(BaseProvider):
    type = "oracle"
    label = "Oracle Cloud · 免费机 / PAYG"
    default_interval = 45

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
            {"key": "shape", "label": "规格", "type": "select", "options": [s.__dict__ for s in self.spec_options()]},
            {"key": "region", "label": "区域 (region)", "type": "text", "placeholder": "ap-tokyo-1"},
            {"key": "availability_domains", "label": "可用域（逗号分隔，留空自动探测）", "type": "text"},
            {"key": "allow_high_spec", "label": "允许高规格 3+18 / 4+24（可能计费）", "type": "switch", "default": False},
            {"key": "subnet_id", "label": "子网 OCID（留空自动探测）", "type": "text"},
            {"key": "image_id", "label": "镜像 OCID（留空自动选择 Ubuntu）", "type": "text"},
            {"key": "boot_volume_gb", "label": "引导卷 GB（≥47）", "type": "number", "default": 50},
            {"key": "display_name_prefix", "label": "实例名前缀", "type": "text", "default": "grab"},
            {"key": "protected_instance_ids", "label": "保护实例 OCID（熔断时不停，逗号分隔）", "type": "text"},
        ]

    def validate(self, config: dict[str, Any]) -> tuple[bool, str]:
        shape = config.get("shape", "")
        if not shape:
            return False, "请选择规格"
        if shape.startswith("A1:"):
            parts = shape.split(":")
            if len(parts) != 3:
                return False, "ARM 规格格式应为 A1:OCPU:内存"
            ocpu, mem = int(parts[1]), int(parts[2])
            allow = bool(config.get("allow_high_spec")) or ARM_ALLOW_HIGH_SPEC
            if ocpu > 2 and not allow:
                return False, "3+18 / 4+24 属高规格（可能计费），请先在任务配置中手动开启 allow_high_spec"
            if mem != ocpu * 6:
                return False, "ARM 内存需为 OCPU × 6（如 2:12）"
        if not config.get("region"):
            return False, "请填写区域 region"
        return True, ""

    # ---------- OCI 客户端 ----------
    def _clients(self, credentials: dict[str, Any], region: str | None = None):
        import oci  # 惰性导入

        signer = oci.signer.Signer(
            tenancy=credentials["tenancy_ocid"],
            user=credentials["user_ocid"],
            fingerprint=credentials["fingerprint"],
            private_key=credentials["private_key"],
            private_key_passphrase=credentials.get("private_key_passphrase") or "",
        )
        region = region or credentials.get("region")
        cfg = {"region": region, "user": credentials["user_ocid"], "tenancy": credentials["tenancy_ocid"]}
        compute = oci.core.ComputeClient(cfg, signer=signer)
        identity = oci.identity.IdentityClient(cfg, signer=signer)
        try:
            budget = oci.budget.BudgetClient(cfg, signer=signer)
        except Exception:  # noqa: BLE001 老版本 SDK 可能无 budget 模块
            budget = None
        try:
            usage = oci.usage_api.UsageApiClient(cfg, signer=signer)
        except Exception:  # noqa: BLE001
            usage = None
        return compute, identity, budget, usage

    @staticmethod
    def _compartment(credentials: dict[str, Any], task: Task) -> str:
        return (task.config or {}).get("compartment_id") or credentials.get("compartment_ocid") or credentials["tenancy_ocid"]

    def _list_ad_names(self, credentials: dict[str, Any], task: Task) -> list[str]:
        raw = (task.config or {}).get("availability_domains") or ""
        if isinstance(raw, str):
            names = [x.strip() for x in re.split(r"[,\s]+", raw) if x.strip()]
        elif isinstance(raw, list):
            names = [str(x) for x in raw]
        else:
            names = []
        if names:
            return names
        _, identity, _, _ = self._clients(credentials, task.config.get("region"))
        ads = identity.list_availability_domains(compartment_id=credentials["tenancy_ocid"]).data
        return [ad.name for ad in ads]

    def _find_subnet(self, credentials: dict[str, Any], task: Task) -> str | None:
        configured = (task.config or {}).get("subnet_id")
        if configured:
            return configured
        # 复用已有子网：从 tenancy 下查找第一个 subnet 所在 VCN
        import oci

        _, identity, _, _ = self._clients(credentials, task.config.get("region"))
        compartment = self._compartment(credentials, task)
        vcns = identity.list_vcns(compartment_id=compartment).data
        for vcn in vcns:
            nets = identity.list_subnets(compartment_id=compartment, vcn_id=vcn.id).data
            if nets:
                return nets[0].id
        return None

    def _find_image(self, credentials: dict[str, Any], task: Task, arch: str) -> str | None:
        configured = (task.config or {}).get("image_id")
        if configured:
            return configured
        import oci

        compute, _, _, _ = self._clients(credentials, task.config.get("region"))
        compartment = self._compartment(credentials, task)
        images = compute.list_images(compartment_id=compartment, shape=task.config.get("shape")).data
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

    def _parse_shape(self, config: dict[str, Any]) -> dict[str, Any]:
        shape = config.get("shape", "")
        if shape.startswith("A1:"):
            _, ocpu, mem = shape.split(":")
            return {
                "shape": "VM.Standard.A1.Flex",
                "ocpu": int(ocpu),
                "mem": int(mem),
                "arch": "aarch64",
            }
        return {"shape": shape, "ocpu": None, "mem": None, "arch": "x86_64"}

    def attempt(self, task: Task, account: Account, credentials: dict[str, Any]) -> AttemptResult:
        ok, err = self.validate(task.config)
        if not ok:
            return AttemptResult(ok=False, message=err)

        import oci
        from oci.core.models import (
            InstanceSourceViaImageDetails,
            LaunchInstanceDetails,
            LaunchInstanceShapeConfigDetails,
            CreateVnicDetails,
        )

        cfg = task.config
        parsed = self._parse_shape(cfg)
        region = cfg.get("region")
        compute, _, _, _ = self._clients(credentials, region)
        compartment = self._compartment(credentials, task)

        ads = self._list_ad_names(credentials, task)
        if not ads:
            return AttemptResult(ok=False, message="未找到可用域")
        ad = random.choice(ads)

        subnet = self._find_subnet(credentials, task)
        if not subnet:
            return AttemptResult(
                ok=False,
                message="未找到子网，请在 OCI 创建 VCN/子网后填写 subnet_id",
            )
        image = self._find_image(credentials, task, parsed["arch"])
        if not image:
            return AttemptResult(ok=False, message="未找到匹配的 Ubuntu 镜像，请手动填写 image_id")

        boot_gb = max(47, int(cfg.get("boot_volume_gb") or 50))
        shape_config = None
        if parsed["ocpu"]:
            shape_config = LaunchInstanceShapeConfigDetails(
                ocpus=parsed["ocpu"],
                memory_in_gbs=parsed["mem"],
            )

        ssh_key = credentials.get("ssh_public_key") or cfg.get("ssh_public_key") or ""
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
                    "detail": {"display_name": name, "ad": ad, "ocpu": parsed["ocpu"], "memory": parsed["mem"]},
                },
            )
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            transient = _is_transient(msg)
            return AttemptResult(
                ok=transient,
                in_stock=False,
                message=msg[:300],
                detail={"ad": ad, "transient": transient},
            )

    # ---------- 预算 / 熔断 ----------
    def check_budget(self, credentials: dict[str, Any], compartment: str, limit: float) -> tuple[float, bool]:
        """返回 (本月费用, 是否超预算)。优先 Budgets API，回退 Usage API。"""
        amount = 0.0
        try:
            _, _, budget_client, usage = self._clients(credentials)
            if budget_client is not None:
                budgets = budget_client.list_budgets(compartment_id=compartment).data
                for b in budgets:
                    if b.actual_spend is not None:
                        amount = max(amount, float(b.actual_spend))
            if amount <= 0 and usage is not None:
                amount = self._usage_cost(usage, compartment)
        except Exception as exc:  # noqa: BLE001
            emit("warning", f"预算核对失败：{str(exc)[:200]}", provider=self.type)
            return 0.0, False
        return amount, amount >= limit

    @staticmethod
    def _usage_cost(usage_client, compartment: str) -> float:
        """用 OCI Usage API 查询本月至今费用（USD）。"""
        now = datetime.now(timezone.utc)
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        query = (
            'SELECT SUM("cost/estimatedCost") AS cost FROM "UsageCosts" '
            f"WHERE \"usage/startTime\" >= TIMESTAMP '{start.strftime('%Y-%m-%d %H:%M:%S')}'"
        )
        req = usage_client.create_query_details(
            query=query,
            billing_start=start,
            billing_end=now,
            granularity="TOTAL",
            compartment_id=compartment,
        )
        # OCI SDK 版本差异：部分版本用 create_query_details，部分直接传 dict
        try:
            resp = usage_client.request_summarized_usages(
                request_summarized_usages_details={
                    "query": query,
                    "compartment_id": compartment,
                    "billing_start": start.isoformat(),
                    "billing_end": now.isoformat(),
                    "granularity": "TOTAL",
                }
            )
        except Exception:  # noqa: BLE001
            resp = usage_client.request_summarized_usages(request_summarized_usages_details=req)
        items = resp.data.items or []
        total = 0.0
        for item in items:
            for row in item.rows or []:
                for val in row:
                    try:
                        total += float(val)
                    except (TypeError, ValueError):
                        continue
        return total

    def stop_all(self, account: Account, credentials: dict[str, Any]) -> int:
        """熔断：停止该账号下所有运行中的实例（只停不删），跳过保护名单。"""
        from oci.core.models import InstanceActionDetails

        compute, _, _, _ = self._clients(credentials)
        compartment = credentials.get("compartment_ocid") or credentials["tenancy_ocid"]
        protected = set()
        # 保护名单可能来自账号凭证或各任务配置
        for raw in [credentials.get("protected_instance_ids", "")]:
            if isinstance(raw, str):
                protected |= {x.strip() for x in raw.split(",") if x.strip()}

        instances = compute.list_instances(compartment_id=compartment).data
        stopped = 0
        for inst in instances:
            if inst.id in protected or inst.lifecycle_state != "RUNNING":
                continue
            try:
                compute.instance_action(
                    instance_id=inst.id,
                    instance_action_details=InstanceActionDetails(action="STOP", type="instance"),
                )
                stopped += 1
                emit("warning", f"熔断停机：{inst.display_name} ({inst.id})", provider=self.type)
            except Exception as exc:  # noqa: BLE001
                emit("danger", f"停机失败 {inst.id}：{str(exc)[:200]}", provider=self.type)
        return stopped
