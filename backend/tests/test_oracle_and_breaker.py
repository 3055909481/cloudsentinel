"""Oracle Provider、熔断器与流量策略修复回归测试。"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from app import bandwidth_policy, breaker, cloudstate
from app.models import Account, BreakerState, Setting, SshKey, Task
from app.providers.oracle import OracleProvider, brief_error, friendly_error
from app.security import encrypt_json


def test_find_subnet_uses_network_client(monkeypatch):
    op = OracleProvider()
    called = {"vcns": 0, "subnets": 0}

    class FakeNetwork:
        def list_vcns(self, compartment_id):
            called["vcns"] += 1
            return SimpleNamespace(data=[SimpleNamespace(id="vcn-1")])

        def list_subnets(self, compartment_id, vcn_id):
            called["subnets"] += 1
            assert vcn_id == "vcn-1"
            return SimpleNamespace(data=[SimpleNamespace(id="subnet-1")])

    monkeypatch.setattr(op, "_network_client", lambda creds, region=None: FakeNetwork())
    task = SimpleNamespace(config={"region": "ap-tokyo-1"})
    creds = {"tenancy_ocid": "t-1"}
    assert op._find_subnet(creds, task) == "subnet-1"
    assert called == {"vcns": 1, "subnets": 1}


def test_stop_all_and_selective_stop_multi_region_and_protected(temp_db, monkeypatch):
    db = temp_db()
    try:
        acc = Account(provider="oracle", name="oci-1", enabled=True, credentials=encrypt_json({"tenancy_ocid": "t1"}))
        db.add(acc)
        db.commit()
        db.refresh(acc)
        db.add(Task(name="t1", provider="oracle", account_id=acc.id, config={"protected_instance_ids": "inst-task-prot"}))
        db.commit()
        acc_id = acc.id
    finally:
        db.close()

    stopped_calls: list[tuple[str, str, str]] = []

    def make_compute(region):
        if region == "ap-tokyo-1":
            insts = [
                SimpleNamespace(id="inst-acc-prot", display_name="p1", shape="VM.Standard.A1.Flex", lifecycle_state="RUNNING", shape_config=SimpleNamespace(ocpus=2, memory_in_gbs=12), time_created=datetime(2026, 1, 1, tzinfo=timezone.utc)),
                SimpleNamespace(id="inst-task-prot", display_name="p2", shape="VM.Standard.E2.1.Micro", lifecycle_state="RUNNING", shape_config=None, time_created=datetime(2026, 1, 2, tzinfo=timezone.utc)),
                SimpleNamespace(id="inst-paid", display_name="paid", shape="VM.Standard.E4.Flex", lifecycle_state="RUNNING", shape_config=SimpleNamespace(ocpus=1, memory_in_gbs=8), time_created=datetime(2026, 2, 1, tzinfo=timezone.utc)),
            ]
        else:
            insts = [
                SimpleNamespace(id="inst-arm-old", display_name="a-old", shape="VM.Standard.A1.Flex", lifecycle_state="RUNNING", shape_config=SimpleNamespace(ocpus=2, memory_in_gbs=12), time_created=datetime(2026, 1, 3, tzinfo=timezone.utc)),
                SimpleNamespace(id="inst-arm-new", display_name="a-new", shape="VM.Standard.A1.Flex", lifecycle_state="RUNNING", shape_config=SimpleNamespace(ocpus=2, memory_in_gbs=12), time_created=datetime(2026, 3, 1, tzinfo=timezone.utc)),
            ]

        class FakeCompute:
            def list_instances(self, compartment_id):
                return SimpleNamespace(data=insts)

            def instance_action(self, instance_id, action):
                stopped_calls.append((region, instance_id, action))

        return FakeCompute()

    op = OracleProvider()
    monkeypatch.setattr(op, "_clients", lambda creds, region=None: (make_compute(region), None, None, None))
    creds = {
        "tenancy_ocid": "t1",
        "regions": "ap-tokyo-1,ap-seoul-1",
        "protected_instance_ids": "inst-acc-prot",
    }

    res = op.selective_stop_for_budget(creds, stop_paid=True, account_id=acc_id)
    assert [x["id"] for x in res["paid_stopped"]] == ["inst-paid"]
    assert ("ap-tokyo-1", "inst-paid", "STOP") in stopped_calls
    assert all(x[1] not in ("inst-acc-prot", "inst-task-prot") for x in stopped_calls)

    stopped_calls.clear()
    count = op.stop_all(SimpleNamespace(id=acc_id), creds)
    assert count == 3  # inst-paid, inst-arm-old, inst-arm-new
    assert all(action == "STOP" for _, _, action in stopped_calls)


def test_dry_run_unified_across_breaker_and_bandwidth(temp_db):
    db = temp_db()
    try:
        st = db.query(BreakerState).first()
        st.dry_run = True
        db.commit()
        assert breaker.is_dry_run(db) is True
        assert bandwidth_policy.dry_run(db) is True

        st.dry_run = False
        db.commit()
        assert breaker.is_dry_run(db) is False
        assert bandwidth_policy.dry_run(db) is False
    finally:
        db.close()


def test_bandwidth_policy_get_policy_formats_and_restore_keeps_failures(temp_db, monkeypatch):
    db = temp_db()
    try:
        acc1 = Account(provider="oracle", name="a1", enabled=True, credentials=encrypt_json({"tenancy_ocid": "t1", "private_key": "pk1"}))
        acc2 = Account(provider="oracle", name="a2", enabled=True, credentials=encrypt_json({"tenancy_ocid": "t2", "private_key": "pk2"}))
        db.add_all([acc1, acc2])
        db.commit()
        db.refresh(acc1)
        db.refresh(acc2)

        row = db.query(Setting).filter(Setting.key == "bandwidth_policy").first()
        row.value = {"levels": [{"pct": 80, "action": "notify"}]}
        db.commit()
        assert bandwidth_policy.get_policy(db)["levels"] == [{"pct": 80, "action": "notify"}]

        db.add(Setting(key="bandwidth_cut_state", value={
            "month": "2026-11",
            "saved": [
                {"account_id": acc1.id, "instance_id": "i1", "private_ip_id": "pip-1", "region": "ap-tokyo-1"},
                {"account_id": acc2.id, "instance_id": "i2", "private_ip_id": "pip-2", "region": "ap-seoul-1"},
            ],
        }))
        db.commit()
    finally:
        db.close()

    def fake_restore(self, creds, saved):
        if creds["tenancy_ocid"] == "t1":
            return {"restored": [{"instance_id": "i1", "public_ip": "1.2.3.4"}], "restored_ids": ["pip-1"], "errors": []}
        return {"restored": [], "restored_ids": [], "errors": [{"instance_id": "i2", "error": "boom"}]}

    monkeypatch.setattr(OracleProvider, "restore_network", fake_restore)
    res = bandwidth_policy.restore_network_if_new_month(force=True)
    assert res["ok"] is False
    assert res["restored"] == 1
    assert res["remaining"] == 1

    db = temp_db()
    try:
        saved = db.query(Setting).filter(Setting.key == "bandwidth_cut_state").first().value["saved"]
        assert len(saved) == 1 and saved[0]["private_ip_id"] == "pip-2"
    finally:
        db.close()


def test_oracle_attempt_does_not_leak_ssh_key_on_failure(temp_db, monkeypatch):
    op = OracleProvider()

    class FakeComputeFail:
        def create_compute_capacity_report(self, create_compute_capacity_report_details):
            raise RuntimeError("no report")

        def list_instances(self, compartment_id):
            return SimpleNamespace(data=[])

        def launch_instance(self, launch_instance_details):
            raise RuntimeError("Out of host capacity.")

    monkeypatch.setattr(op, "_clients", lambda creds, region=None: (FakeComputeFail(), None, None, None))
    monkeypatch.setattr(op, "_list_ad_names", lambda creds, task, region=None: ["AD-1"])
    monkeypatch.setattr(op, "_find_subnet", lambda creds, task, region=None: "subnet-1")
    monkeypatch.setattr(op, "_find_image", lambda creds, task, arch, shape=None, region=None: "img-1")

    task = SimpleNamespace(id=1, name="t-arm", config={"shape": "A1:2:12", "region": "ap-tokyo-1"})
    creds = {"tenancy_ocid": "t1", "user_ocid": "u1", "fingerprint": "fp", "private_key": "pk",
             "region": "ap-tokyo-1", "home_region": "ap-tokyo-1"}

    res = op.attempt(task, SimpleNamespace(id=1), creds)
    assert res.won is False
    db = temp_db()
    try:
        assert db.query(SshKey).count() == 0, "launch 失败不能在数据库留下孤儿 SSH 密钥"
    finally:
        db.close()


def test_oracle_validate_reads_db_arm_high_spec(temp_db):
    op = OracleProvider()
    assert op.validate({"shape": "A1:4:24"})[0] is False

    db = temp_db()
    try:
        row = db.query(Setting).filter(Setting.key == "arm_allow_high_spec").first()
        row.value = {"value": True}
        db.commit()
    finally:
        db.close()

    assert op.validate({"shape": "A1:4:24"})[0] is True


def test_oracle_bandwidth_daily_dedup_and_multi_account_quota(temp_db, monkeypatch):
    op = OracleProvider()
    items = [
        SimpleNamespace(service="VCN", sku_name="Outbound Data Transfer", unit="GB", computed_quantity=10.0, time_usage_started="2026-12-01T00:00:00Z"),
        SimpleNamespace(service="VCN", sku_name="Outbound Data Transfer", unit="GB", computed_quantity=10.0, time_usage_started="2026-12-01T00:00:00Z"),  # 同日多币种重复
        SimpleNamespace(service="VCN", sku_name="Outbound Data Transfer", unit="GB", computed_quantity=10.0, time_usage_started="2026-12-02T00:00:00Z"),  # 不同日同量，不能误去重
    ]
    monkeypatch.setattr(OracleProvider, "_clients", lambda self, creds, region=None: (None, None, None, object()))
    monkeypatch.setattr(OracleProvider, "_usage_request", lambda self, *a, **kw: SimpleNamespace(data=SimpleNamespace(items=items)))

    bw = op.check_bandwidth({"tenancy_ocid": "t1"}, "t1")
    assert bw["used_gb"] == 20.0

    # 多账号配额累加
    db = temp_db()
    try:
        db.add(Account(provider="oracle", name="a1", enabled=True, credentials=encrypt_json({"tenancy_ocid": "t1", "private_key": "k"})))
        db.add(Account(provider="oracle", name="a2", enabled=True, credentials=encrypt_json({"tenancy_ocid": "t2", "private_key": "k"})))
        db.commit()
        result = cloudstate.fetch_bandwidth(db)
        assert result["used_gb"] == 40.0
        assert result["quota_gb"] == 20480.0
    finally:
        db.close()


def test_probe_capacities_matches_by_shape_not_index():
    """OCI 容量报告不指定 fault_domain 时会按 FD 展开多条，顺序与入参不一致。"""
    op = OracleProvider()

    class FakeCompute:
        def create_compute_capacity_report(self, create_compute_capacity_report_details):
            rows = [
                # 第一条是 ARM 缺货，若按索引对齐会误判给 AMD
                SimpleNamespace(
                    instance_shape="VM.Standard.A1.Flex",
                    instance_shape_config=SimpleNamespace(ocpus=2.0, memory_in_gbs=12.0),
                    availability_status="OUT_OF_HOST_CAPACITY",
                ),
                SimpleNamespace(
                    instance_shape="VM.Standard.E2.1.Micro",
                    instance_shape_config=None,
                    availability_status="AVAILABLE",
                ),
                # 另一 fault domain 的 ARM 有货
                SimpleNamespace(
                    instance_shape="VM.Standard.A1.Flex",
                    instance_shape_config=SimpleNamespace(ocpus=2.0, memory_in_gbs=12.0),
                    availability_status="AVAILABLE",
                ),
            ]
            return SimpleNamespace(data=SimpleNamespace(shape_availabilities=rows))

    parsed = [op._parse_shape("VM.Standard.E2.1.Micro"), op._parse_shape("A1:2:12")]
    out = op.probe_capacities(FakeCompute(), "t1", "AD-1", parsed)
    assert out == {"VM.Standard.E2.1.Micro": "AVAILABLE", "A1:2:12": "AVAILABLE"}


def _setup_attempt_probe(monkeypatch, shape: str, *, all_unavailable: bool = True):
    op = OracleProvider()
    probed_ads = []
    launched = []

    class FakeCompute:
        def list_instances(self, compartment_id):
            return SimpleNamespace(data=[])

        def launch_instance(self, launch_instance_details):
            launched.append(launch_instance_details.availability_domain)
            raise RuntimeError("Out of host capacity.")

    monkeypatch.setattr(op, "_clients", lambda creds, region=None: (FakeCompute(), None, None, None))
    monkeypatch.setattr(op, "_list_ad_names", lambda creds, task, region=None: ["AD-1", "AD-2", "AD-3"])

    def fake_probe(compute, tenancy, ad, parsed_list):
        probed_ads.append(ad)
        return {
            p["label"]: ("UNAVAILABLE" if all_unavailable else "UNKNOWN") for p in parsed_list
        }

    monkeypatch.setattr(op, "probe_capacities", fake_probe)
    monkeypatch.setattr(op, "_find_subnet", lambda creds, task, region=None: "subnet-1")
    monkeypatch.setattr(op, "_find_image", lambda creds, task, arch, shape=None, region=None: "img-1")
    monkeypatch.setattr(op, "_within_free_quota", lambda compute, compartment, chosen, credentials=None, ad=None, allow_high=False: True)
    task = SimpleNamespace(id=1, name="t-amd", attempts=0, config={"shape": shape, "region": "ap-tokyo-1"})
    creds = {"tenancy_ocid": "t1", "user_ocid": "u1", "fingerprint": "fp", "private_key": "pk",
             "region": "ap-tokyo-1", "home_region": "ap-tokyo-1"}
    return op, task, creds, probed_ads, launched


def test_attempt_scans_all_ads_and_launches_amd_despite_capacity_report(monkeypatch):
    """AMD 固定规格：轮转探测全部 AD，且不被容量报告一票否决。"""
    op, task, creds, probed_ads, launched = _setup_attempt_probe(
        monkeypatch, "VM.Standard.E2.1.Micro", all_unavailable=True
    )
    res = op.attempt(task, SimpleNamespace(id=1), creds)
    assert probed_ads == ["AD-1", "AD-2", "AD-3"]
    assert launched == ["AD-1"], "AMD 固定规格必须保留直接 launch 兜底"
    assert res.kind == "capacity"
    assert "ad_statuses" in res.detail


def test_attempt_arm_all_unavailable_skips_launch(monkeypatch):
    """ARM 全部 AD 均报无货时保留省 API 行为，不额外 launch。"""
    op, task, creds, probed_ads, launched = _setup_attempt_probe(
        monkeypatch, "A1:2:12", all_unavailable=True
    )
    task.config["shape"] = "A1:2:12"
    res = op.attempt(task, SimpleNamespace(id=1), creds)
    assert probed_ads == ["AD-1", "AD-2", "AD-3"]
    assert launched == []
    assert res.in_stock is False


def test_probe_capacities_distinguishes_multiple_a1_shapes():
    """A1 多档混探时按 OCPU/内存区分，不能串位。"""
    op = OracleProvider()
    rows = [
        SimpleNamespace(instance_shape="VM.Standard.A1.Flex",
                        instance_shape_config=SimpleNamespace(ocpus=1.0, memory_in_gbs=6.0),
                        availability_status="AVAILABLE"),
        SimpleNamespace(instance_shape="VM.Standard.A1.Flex",
                        instance_shape_config=SimpleNamespace(ocpus=2.0, memory_in_gbs=12.0),
                        availability_status="OUT_OF_HOST_CAPACITY"),
        SimpleNamespace(instance_shape="VM.Standard.A1.Flex",
                        instance_shape_config=SimpleNamespace(ocpus=4.0, memory_in_gbs=24.0),
                        availability_status="AVAILABLE"),
    ]

    class FakeCompute:
        def create_compute_capacity_report(self, create_compute_capacity_report_details):
            return SimpleNamespace(data=SimpleNamespace(shape_availabilities=rows))

    parsed = [op._parse_shape(s) for s in ("A1:1:6", "A1:2:12", "A1:4:24")]
    assert op.probe_capacities(FakeCompute(), "t1", "AD-1", parsed) == {
        "A1:1:6": "AVAILABLE", "A1:2:12": "UNAVAILABLE", "A1:4:24": "AVAILABLE",
    }


def test_attempt_forces_home_region_for_free_shapes(temp_db, monkeypatch):
    """免费规格任务配了非主区域时强制切回 Home Region，避免跨区计费。"""
    op = OracleProvider()
    seen_regions = []
    launched = []

    class FakeCompute:
        def list_instances(self, compartment_id):
            return SimpleNamespace(data=[])

        def launch_instance(self, launch_instance_details):
            launched.append(launch_instance_details)
            return SimpleNamespace(data=SimpleNamespace(id="inst-new"))

    monkeypatch.setattr(op, "_clients", lambda creds, region=None: (FakeCompute(), None, None, None))
    monkeypatch.setattr(op, "_list_ad_names", lambda creds, task, region=None: (seen_regions.append(("ad", region)), ["AD-1"])[1])
    monkeypatch.setattr(op, "probe_capacities", lambda compute, tenancy, ad, parsed_list: {})
    monkeypatch.setattr(op, "_find_subnet", lambda creds, task, region=None: (seen_regions.append(("subnet", region)), "subnet-1")[1])
    monkeypatch.setattr(op, "_find_image", lambda creds, task, arch, shape=None, region=None: (seen_regions.append(("image", region)), "img-1")[1])
    monkeypatch.setattr(op, "_within_free_quota", lambda compute, compartment, chosen, credentials=None, ad=None, allow_high=False: True)

    task = SimpleNamespace(id=1, name="amd", attempts=0,
                           config={"shape": "VM.Standard.E2.1.Micro", "region": "ap-tokyo-1"})
    creds = {"tenancy_ocid": "t1", "user_ocid": "u1", "fingerprint": "fp", "private_key": "pk",
             "region": "ap-tokyo-1", "home_region": "us-ashburn-1"}
    res = op.attempt(task, SimpleNamespace(id=1), creds)
    assert res.won is True
    assert res.acquisition["region"] == "us-ashburn-1"
    assert all(r == "us-ashburn-1" for _, r in seen_regions), seen_regions


def test_attempt_refuses_free_when_home_region_unknown(monkeypatch):
    """无法识别 Home Region 时拒绝创建免费规格，防止跨区计费。"""
    op = OracleProvider()
    launched = []

    class FakeCompute:
        def launch_instance(self, launch_instance_details):
            launched.append(launch_instance_details)
            raise RuntimeError("should not launch")

    monkeypatch.setattr(op, "_clients", lambda creds, region=None: (FakeCompute(), None, None, None))
    monkeypatch.setattr(op, "_home_region", lambda identity, creds: "")
    task = SimpleNamespace(id=1, name="amd", attempts=0,
                           config={"shape": "VM.Standard.E2.1.Micro", "region": "ap-tokyo-1"})
    creds = {"tenancy_ocid": "t1", "user_ocid": "u1", "fingerprint": "fp", "private_key": "pk",
             "region": "ap-tokyo-1"}
    res = op.attempt(task, SimpleNamespace(id=1), creds)
    assert res.won is False
    assert launched == []
    assert res.detail.get("reason") == "home_region_unknown"


def test_within_free_quota_arm_limit_depends_on_payg_switch():
    """Always Free 2/12；PAYG 高规格开关开启后按 4/24 免费池判定。"""
    op = OracleProvider()
    inst = SimpleNamespace(
        shape="VM.Standard.A1.Flex", lifecycle_state="RUNNING",
        shape_config=SimpleNamespace(ocpus=2, memory_in_gbs=12),
    )

    class FakeCompute:
        def list_instances(self, compartment_id):
            return SimpleNamespace(data=[inst])

    assert op._within_free_quota(FakeCompute(), "t1", op._parse_shape("A1:1:6")) is False
    assert op._within_free_quota(FakeCompute(), "t1", op._parse_shape("A1:2:12")) is False
    # PAYG 开关开启：现有 2/12 + 目标 2/12 = 4/24，落在免费额度内
    assert op._within_free_quota(FakeCompute(), "t1", op._parse_shape("A1:2:12"), allow_high=True) is True
    assert op._within_free_quota(FakeCompute(), "t1", op._parse_shape("A1:4:24"), allow_high=True) is False


def test_fallback_launch_respects_payg_allow_high(monkeypatch):
    """PAYG 高规格开关开启时，4+24 属 4/24 免费池，按候选优先级兜底 launch。"""
    op = OracleProvider()
    launched_shapes = []

    class FakeCompute:
        def list_instances(self, compartment_id):
            return SimpleNamespace(data=[])

        def launch_instance(self, launch_instance_details):
            sc = launch_instance_details.shape_config
            launched_shapes.append((launch_instance_details.shape, int(sc.ocpus) if sc else None))
            raise RuntimeError("Out of host capacity.")

    monkeypatch.setattr(op, "_clients", lambda creds, region=None: (FakeCompute(), None, None, None))
    monkeypatch.setattr(op, "_list_ad_names", lambda creds, task, region=None: ["AD-1"])
    monkeypatch.setattr(op, "probe_capacities", lambda compute, tenancy, ad, parsed_list: {
        p["label"]: "UNAVAILABLE" for p in parsed_list
    })
    monkeypatch.setattr(op, "_find_subnet", lambda creds, task, region=None: "subnet-1")
    monkeypatch.setattr(op, "_find_image", lambda creds, task, arch, shape=None, region=None: "img-1")
    monkeypatch.setattr(op, "_within_free_quota", lambda compute, compartment, chosen, credentials=None, ad=None, allow_high=False: True)

    task = SimpleNamespace(id=1, name="mixed", attempts=0, config={
        "candidates": "A1:4:24,A1:2:12,VM.Standard.E2.1.Micro",
        "allow_high_spec": True, "region": "us-ashburn-1",
    })
    creds = {"tenancy_ocid": "t1", "user_ocid": "u1", "fingerprint": "fp", "private_key": "pk",
             "region": "us-ashburn-1", "home_region": "us-ashburn-1"}
    assert op.validate(task.config)[0] is True  # 任务级开关已开启，4+24 合法
    op.attempt(task, SimpleNamespace(id=1), creds)
    assert launched_shapes == [("VM.Standard.A1.Flex", 4)]  # PAYG 4/24 免费池内按优先级选 4+24
    assert op.validate({"candidates": "A1:4:24,A1:2:12"})[0] is False  # 未开启时拒绝高规格


def test_brief_error_extracts_oci_service_error():
    raw = ("{'target_service': 'compute', 'status': 500, 'code': 'InternalError', "
           "'opc-request-id': 'EEFF61F4878145768936A5B13E20FB5B/35EC21A3BDD240EDB4BB306', "
           "'message': 'Out of host capacity.', 'operation_name': 'launch_instance', "
           "'timestamp': '2026-12-27T07:18:13.468'}")
    assert brief_error(raw) == "500 InternalError Out of host capacity."
    # 原文被截断时用正则兜底
    assert brief_error(raw[:raw.index("'message'")] + "'message': 'Out of host capacity.'") == (
        "500 InternalError Out of host capacity."
    )
    assert brief_error("普通错误") == "普通错误"


def test_friendly_error_describes_in_plain_chinese():
    raw = ("{'target_service': 'compute', 'status': 500, 'code': 'InternalError', "
           "'opc-request-id': 'EEFF61F4878145768936A5B13E20FB5B', "
           "'message': 'Out of host capacity.', 'operation_name': 'launch_instance'}")
    assert friendly_error(raw) == "无可用主机（容量不足，等待释放后重试）"
    assert friendly_error(raw, "OTRyAP-OSAKA-1-AD-1") == "OTRyAP-OSAKA-1-AD-1 无可用主机（容量不足，等待释放后重试）"
    assert friendly_error("{'status': 429, 'message': 'Too many requests'}") == "OCI 接口限流，进入冷却等待"
    assert friendly_error("{'status': 400, 'code': 'LimitExceeded', 'message': 'Service limit exceeded'}") == "租户配额超限，请检查免费额度"
    assert friendly_error("普通中文提示") == "普通中文提示"


def test_resize_instance_enforces_free_quota_and_home_region(temp_db, monkeypatch):
    op = OracleProvider()
    updated = []

    def make_inst(iid, ocpu):
        return SimpleNamespace(
            id=iid, shape="VM.Standard.A1.Flex", lifecycle_state="RUNNING",
            display_name=iid, shape_config=SimpleNamespace(ocpus=ocpu, memory_in_gbs=ocpu * 6),
        )

    class FakeCompute:
        def __init__(self, insts):
            self.insts = insts

        def get_instance(self, instance_id):
            return SimpleNamespace(data=next(i for i in self.insts if i.id == instance_id))

        def list_instances(self, compartment_id):
            return SimpleNamespace(data=self.insts)

        def update_instance(self, instance_id, update_instance_details):
            updated.append((instance_id, update_instance_details.shape_config.ocpus,
                            update_instance_details.shape_config.memory_in_gbs,
                            update_instance_details.update_operation_constraint))

    creds = {"tenancy_ocid": "t1", "user_ocid": "u1", "fingerprint": "fp",
             "private_key": "pk", "region": "us-ashburn-1", "home_region": "us-ashburn-1"}
    insts = [make_inst("i1", 1), make_inst("i2", 2)]
    monkeypatch.setattr(op, "_clients", lambda creds, region=None: (FakeCompute(insts), None, None, None))

    # 跨区扩容直接拒绝
    assert op.resize_instance(creds, "i1", "ap-tokyo-1", 2, 12)["ok"] is False
    # 目标超出 Always Free 2/12
    assert op.resize_instance(creds, "i1", "us-ashburn-1", 4, 24)["ok"] is False
    # PAYG 4/24：其他 A1 已占 2/12，再加目标 4/24 超限
    assert op.resize_instance(creds, "i1", "us-ashburn-1", 4, 24, allow_high=True)["ok"] is False
    assert updated == []

    # 单独一台 1/6 扩到 2/12，允许
    insts = [make_inst("i1", 1)]
    res = op.resize_instance(creds, "i1", "us-ashburn-1", 2, 12, avoid_downtime=True)
    assert res["ok"] is True
    assert updated == [("i1", 2.0, 12.0, "AVOID_DOWNTIME")]


def test_attempt_expand_mode_resizes_existing_instance(temp_db, monkeypatch):
    op = OracleProvider()
    inst = SimpleNamespace(
        id="i1", shape="VM.Standard.A1.Flex", lifecycle_state="RUNNING", display_name="arm-1",
        shape_config=SimpleNamespace(ocpus=1, memory_in_gbs=6),
    )

    class FakeCompute:
        def list_instances(self, compartment_id):
            return SimpleNamespace(data=[inst])

        def launch_instance(self, launch_instance_details):
            raise AssertionError("扩容模式不应新建实例")

    monkeypatch.setattr(op, "_clients", lambda creds, region=None: (FakeCompute(), None, None, None))
    called = {}

    def fake_resize(creds, instance_id, region, ocpu, mem, allow_high=None, avoid_downtime=False, compartment=None):
        called.update(instance_id=instance_id, ocpu=ocpu, mem=mem, region=region)
        return {"ok": True, "instance_id": instance_id, "ocpu": ocpu, "memory_gb": mem,
                "reboot_maybe": True, "message": "arm-1 已扩容至 2C/12G"}

    monkeypatch.setattr(op, "resize_instance", fake_resize)
    task = SimpleNamespace(id=1, name="expand-arm", attempts=0, config={"mode": "expand", "target_ocpu": 2})
    creds = {"tenancy_ocid": "t1", "user_ocid": "u1", "fingerprint": "fp",
             "private_key": "pk", "region": "us-ashburn-1", "home_region": "us-ashburn-1"}
    res = op.attempt(task, SimpleNamespace(id=1), creds)
    assert res.won is True
    assert res.detail["mode"] == "expand"
    assert called == {"instance_id": "i1", "ocpu": 2.0, "mem": 12.0, "region": "us-ashburn-1"}


def test_attempt_expand_uses_selected_instance(temp_db, monkeypatch):
    op = OracleProvider()
    insts = [
        SimpleNamespace(id="i-small", shape="VM.Standard.A1.Flex", lifecycle_state="RUNNING", display_name="small",
                        shape_config=SimpleNamespace(ocpus=1, memory_in_gbs=6)),
        SimpleNamespace(id="i-big", shape="VM.Standard.A1.Flex", lifecycle_state="RUNNING", display_name="big",
                        shape_config=SimpleNamespace(ocpus=2, memory_in_gbs=12)),
    ]

    class FakeCompute:
        def list_instances(self, compartment_id):
            return SimpleNamespace(data=insts)

        def launch_instance(self, d):
            raise AssertionError("扩容模式不应新建实例")

    monkeypatch.setattr(op, "_clients", lambda creds, region=None: (FakeCompute(), None, None, None))
    called = {}

    def fake_resize(creds, instance_id, region, ocpu, mem, allow_high=None, avoid_downtime=False, compartment=None):
        called["id"] = instance_id
        return {"ok": True, "instance_id": instance_id, "ocpu": ocpu, "memory_gb": mem,
                "reboot_maybe": True, "message": "ok"}

    monkeypatch.setattr(op, "resize_instance", fake_resize)
    task = SimpleNamespace(id=1, name="expand-sel", attempts=0,
                           config={"mode": "expand", "target_instance_id": "i-big", "target_ocpu": 4})
    creds = {"tenancy_ocid": "t1", "user_ocid": "u1", "fingerprint": "fp",
             "private_key": "pk", "region": "us-ashburn-1", "home_region": "us-ashburn-1"}
    res = op.attempt(task, SimpleNamespace(id=1), creds)
    assert res.won is True
    assert called["id"] == "i-big"


def test_expandable_instances_api(client, auth_headers, monkeypatch):
    from app import cloudstate

    rows = [
        {"id": "i1", "shape": "VM.Standard.A1.Flex", "lifecycle_state": "RUNNING", "display_name": "arm-1",
         "account": "a1", "account_id": 1, "region": "us-ashburn-1", "ocpu": 1, "memory_gb": 6, "public_ip": "1.2.3.4"},
        {"id": "i2", "shape": "VM.Standard.E2.1.Micro", "lifecycle_state": "RUNNING", "display_name": "amd-1",
         "account": "a1", "account_id": 1, "region": "us-ashburn-1", "ocpu": None, "memory_gb": None},
    ]
    monkeypatch.setattr(cloudstate, "get_cached_instances", lambda db: {"instances": rows})
    r = client.get("/api/instances/expandable", headers=auth_headers)
    assert r.status_code == 200
    assert [x["id"] for x in r.json()] == ["i1"]


def test_attempt_expand_avoid_downtime_default_true(temp_db, monkeypatch):
    """任务扩容默认尽量避免重启；显式关闭才传 False。"""
    op = OracleProvider()
    inst = SimpleNamespace(
        id="i1", shape="VM.Standard.A1.Flex", lifecycle_state="RUNNING", display_name="arm-1",
        shape_config=SimpleNamespace(ocpus=1, memory_in_gbs=6),
    )

    class FakeCompute:
        def list_instances(self, compartment_id):
            return SimpleNamespace(data=[inst])

    monkeypatch.setattr(op, "_clients", lambda creds, region=None: (FakeCompute(), None, None, None))
    seen = []

    def fake_resize(creds, instance_id, region, ocpu, mem, allow_high=None, avoid_downtime=False, compartment=None):
        seen.append(avoid_downtime)
        return {"ok": True, "instance_id": instance_id, "ocpu": ocpu, "memory_gb": mem,
                "reboot_maybe": not avoid_downtime, "message": "ok"}

    monkeypatch.setattr(op, "resize_instance", fake_resize)
    creds = {"tenancy_ocid": "t1", "user_ocid": "u1", "fingerprint": "fp",
             "private_key": "pk", "region": "us-ashburn-1", "home_region": "us-ashburn-1"}
    for cfg, expect in (({"mode": "expand", "target_ocpu": 2}, True),
                        ({"mode": "expand", "target_ocpu": 2, "avoid_downtime": False}, False)):
        task = SimpleNamespace(id=1, name="expand-arm", attempts=0, config=cfg)
        op.attempt(task, SimpleNamespace(id=1), creds)
        assert seen[-1] is expect
