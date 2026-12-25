"""Tests for the K8s control-plane scraper (gpu-reporter-k8s.py).

Covers the DCGM/cAdvisor/stats-summary parsers, the per-pool device role
maps, the disk-scrape cadence state, and the ingestion-contract payload
shapes on the node error paths.
"""

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

HOST_KEYS = {
    "cpu_util", "cpu_count", "ram_used_bytes",
    "ram_total_bytes", "ram_available_bytes", "disks",
}
DISK_KEYS = {
    "mount_point", "device", "fstype", "role",
    "used_bytes", "total_bytes", "error",
}
PAYLOAD_KEYS = {
    "hostname", "gpus", "host", "reporter_status", "last_error",
    "node_conditions", "xids", "allocatable_gpus", "capacity_gpus",
    "mig_slices", "root_owned_slots",
    "gpu_query_hung", "gpu_query_error", "network_probes", "fabric_ok",
    "fabric_error",
}

CADVISOR_FIXTURE = "\n".join([
    '# HELP container_fs_limit_bytes Number of bytes that can be consumed.',
    'container_fs_limit_bytes{container="",device="/dev/shm",id="/",image="",name="",namespace="",pod=""} 8.93045059584e+11 1788387174142',
    'container_fs_limit_bytes{container="",device="/dev/vda1",id="/",image="",name="",namespace="",pod=""} 2.43379802112e+11 1788387174142',
    'container_fs_limit_bytes{container="",device="/dev/vdc",id="/",image="",name="",namespace="",pod=""} 1.331482083328e+13 1788387174142',
    'container_fs_limit_bytes{container="",device="/run",id="/",image="",name="",namespace="",pod=""} 1.78609012736e+11 1788387174142',
    # non-root cgroup rows must be ignored
    'container_fs_limit_bytes{container="abc",device="/dev/vda1",id="/kubepods.slice/x",image="",name="",namespace="",pod=""} 999 1788387174142',
    'container_fs_usage_bytes{container="",device="/dev/shm",id="/",image="",name="",namespace="",pod=""} 32768 1788387174142',
    'container_fs_usage_bytes{container="",device="/dev/vda1",id="/",image="",name="",namespace="",pod=""} 1.63235065856e+11 1788387174142',
    'container_fs_usage_bytes{container="",device="/dev/vdc",id="/",image="",name="",namespace="",pod=""} 28672 1788387174142',
    'container_fs_usage_bytes{container="",device="/run",id="/",image="",name="",namespace="",pod=""} 1.7690624e+07 1788387174142',
    'container_fs_usage_bytes{container="abc",device="/dev/vda1",id="/kubepods.slice/x",image="",name="",namespace="",pod=""} 123 1788387174142',
    'container_cpu_usage_seconds_total{container="",id="/"} 42 1788387174142',
])

DCGM_FIXTURE = (
    'DCGM_FI_DEV_GPU_UTIL{gpu="0",UUID="GPU-aaaa",modelName="NVIDIA H100 80GB HBM3",Hostname="inf-4x8h100-1"} 55\n'
    'DCGM_FI_DEV_FB_USED{gpu="0",UUID="GPU-aaaa",modelName="NVIDIA H100 80GB HBM3",Hostname="inf-4x8h100-1"} 1000\n'
    'DCGM_FI_DEV_FB_FREE{gpu="0",UUID="GPU-aaaa",modelName="NVIDIA H100 80GB HBM3",Hostname="inf-4x8h100-1"} 80000\n'
    'DCGM_FI_DEV_FB_RESERVED{gpu="0",UUID="GPU-aaaa",modelName="NVIDIA H100 80GB HBM3",Hostname="inf-4x8h100-1"} 480\n'
    'DCGM_FI_DEV_GPU_TEMP{gpu="0",UUID="GPU-aaaa",modelName="NVIDIA H100 80GB HBM3",Hostname="inf-4x8h100-1"} 42\n'
    'DCGM_FI_DEV_POWER_USAGE{gpu="0",UUID="GPU-aaaa",modelName="NVIDIA H100 80GB HBM3",Hostname="inf-4x8h100-1"} 305.5\n'
)

STATS_SUMMARY_FIXTURE = {"node": {
    "cpu": {"usageNanoCores": 111938299,
            "usageCoreNanoSeconds": 41787826675499000},
    "memory": {"availableBytes": 1781885419520,
               "workingSetBytes": 4204699648,
               "usageBytes": 211782303744},
    "fs": {"capacityBytes": 243379802112, "usedBytes": 163235065856},
}}


def make_node(name, gpu="8", unschedulable=False, conditions=None):
    return {
        "metadata": {"name": name},
        "spec": {"unschedulable": unschedulable} if unschedulable else {},
        "status": {
            "capacity": {"cpu": "160", "memory": "1744228632Ki",
                         "nvidia.com/gpu": gpu},
            "conditions": conditions if conditions is not None else [
                {"type": "Ready", "status": "True"},
                {"type": "DiskPressure", "status": "False"},
                {"type": "MemoryPressure", "status": "False"},
                {"type": "PIDPressure", "status": "False"},
            ],
        },
    }


def test_parse_quantities(reporter_k8s):
    assert reporter_k8s.parse_cpu_cores("160") == 160.0
    assert reporter_k8s.parse_cpu_cores("500m") == 0.5
    assert reporter_k8s.parse_mem_bytes("1744228632Ki") == 1744228632 * 1024
    assert reporter_k8s.parse_mem_bytes("2Gi") == 2 * 1024**3
    assert reporter_k8s.parse_mem_bytes("1024") == 1024


def test_node_gpu_count_and_conditions(reporter_k8s):
    cordoned = make_node("dgxb200-15", unschedulable=True, conditions=[
        {"type": "Ready", "status": "True"},
        {"type": "DiskPressure", "status": "False"},
        {"type": "MemoryPressure", "status": "True"},
        {"type": "PIDPressure", "status": "False"},
    ])
    assert reporter_k8s.node_gpu_count(cordoned) == 8
    assert reporter_k8s.node_conditions(cordoned) == {
        "ready": True, "disk_pressure": False, "memory_pressure": True,
        "pid_pressure": False, "unschedulable": True,
    }
    # control-plane node: no GPU capacity -> not in the reporting set
    assert reporter_k8s.node_gpu_count(make_node("cp", gpu="0")) == 0


def test_parse_dcgm_metrics_shape(reporter_k8s):
    by_host = reporter_k8s.parse_metrics(DCGM_FIXTURE)
    gpu = by_host["inf-4x8h100-1"][0]
    assert gpu == {
        "index": 0,
        "uuid": "GPU-aaaa",
        "name": "NVIDIA H100 80GB HBM3",
        "gpu_util": 55.0,
        "mem_used_mb": 1000.0,
        # FB_USED + FB_FREE + FB_RESERVED closes the gap to nvidia-smi total
        "mem_total_mb": 81480.0,
        "temperature_c": 42.0,
        "power_draw_w": 305.5,
    }


def test_parse_stats_summary(reporter_k8s):
    mem_total = reporter_k8s.parse_mem_bytes("1744228632Ki")
    stats = reporter_k8s.parse_stats_summary(STATS_SUMMARY_FIXTURE, 160.0,
                                             mem_total)
    assert stats["cpu_util"] == round(111938299 / (160 * 1e9) * 100, 2)
    assert stats["ram_total_bytes"] == mem_total
    assert stats["ram_available_bytes"] == 1781885419520
    assert stats["ram_used_bytes"] == mem_total - 1781885419520
    assert stats["rootfs_capacity_bytes"] == 243379802112


def test_parse_cadvisor_fs_root_cgroup_only(reporter_k8s):
    fs = reporter_k8s.parse_cadvisor_fs(CADVISOR_FIXTURE)
    assert set(fs) == {"/dev/shm", "/dev/vda1", "/dev/vdc", "/run"}
    assert fs["/dev/vda1"]["total_bytes"] == 243379802112
    assert fs["/dev/vda1"]["used_bytes"] == 163235065856
    assert fs["/dev/shm"]["used_bytes"] == 32768
    assert fs["/dev/vdc"]["total_bytes"] == 13314820833280


def test_h100_device_roles_and_disk_entry_shape(reporter_k8s):
    fs = reporter_k8s.parse_cadvisor_fs(CADVISOR_FIXTURE)
    disks = reporter_k8s.build_disk_entries("inf-4x8h100-1", fs, 243379802112)
    roles = {d["device"]: d["role"] for d in disks}
    assert roles == {"/dev/shm": "workspace", "/dev/vda1": "system",
                     "/dev/vdc": "data", "/run": "other"}
    for d in disks:
        assert set(d) == DISK_KEYS
        # cAdvisor has no mount point or fstype; device is the identity
        assert d["mount_point"] is None
        assert d["fstype"] == "unknown"
        assert d["error"] is None


def test_dgx_device_roles(reporter_k8s):
    fs_map = {
        "/dev/md0": {"used_bytes": 1, "total_bytes": 1800000000000},
        "/dev/md127": {"used_bytes": 2, "total_bytes": 28000000000000},
        "/dev/shm": {"used_bytes": 4, "total_bytes": 1082086498304},
        "/dev/sdz9": {"used_bytes": 3, "total_bytes": 500000000},
    }
    disks = reporter_k8s.build_disk_entries("dgxb200-15", fs_map, 1800000000000)
    roles = {d["device"]: d["role"] for d in disks}
    assert roles == {"/dev/md0": "system", "/dev/md127": "data",
                     "/dev/shm": "workspace", "/dev/sdz9": "other"}


def test_unknown_pool_root_falls_back_to_system(reporter_k8s):
    fs_map = {
        "/dev/md0": {"used_bytes": 1, "total_bytes": 1800000000000},
        "/dev/md127": {"used_bytes": 2, "total_bytes": 28000000000000},
    }
    # rootfs capacity matches /dev/md127 here -> it is system, rest is other
    disks = reporter_k8s.build_disk_entries("mystery-1", fs_map, 28000000000000)
    roles = {d["device"]: d["role"] for d in disks}
    assert roles == {"/dev/md127": "system", "/dev/md0": "other"}


def test_zero_capacity_devices_are_skipped(reporter_k8s):
    # Live failure: inf-4x8h100-4's cAdvisor reports an unbacked /dev/loop0
    # with total_bytes 0, and the ingestion contract requires total >= 1 —
    # the whole node payload was rejected (HTTP 400) until these are dropped.
    fs_map = {
        "/dev/loop0": {"used_bytes": 0, "total_bytes": 0},
        "/dev/vda1": {"used_bytes": 1, "total_bytes": 243379802112},
    }
    disks = reporter_k8s.build_disk_entries("inf-4x8h100-4", fs_map, 243379802112)
    assert [d["device"] for d in disks] == ["/dev/vda1"]


def test_loop_devices_are_skipped(reporter_k8s):
    # dgxb200-12/-14 (host-level buildkite-agent, snap packages) report ~30
    # snap loop mounts via cAdvisor: read-only squashfs, can never fill,
    # pure drill-down noise.
    fs_map = {
        "/dev/loop0": {"used_bytes": 66846720, "total_bytes": 66846720},
        "/dev/loop17": {"used_bytes": 52428800, "total_bytes": 52428800},
        "/dev/md0": {"used_bytes": 1, "total_bytes": 1800000000000},
    }
    disks = reporter_k8s.build_disk_entries("dgxb200-12", fs_map, 1800000000000)
    assert [d["device"] for d in disks] == ["/dev/md0"]


def test_container_plumbing_devices_are_skipped(reporter_k8s):
    # Busy nodes report one overlay row per container (duplicating the root
    # fs usage of /dev/md0) and one tmpfs row per pod sandbox shm /
    # service-account volume — dgxb200-12 had ~20 of these, all empty or
    # duplicates. Real mounts (/dev/md0, /dev/shm, /run) stay the base.
    fs_map = {
        "/dev/md0": {"used_bytes": 1, "total_bytes": 1800000000000},
        "overlay_0-569": {"used_bytes": 1, "total_bytes": 1800000000000},
        "/dev/shm": {"used_bytes": 2, "total_bytes": 1082331758592},
        "/run": {"used_bytes": 3, "total_bytes": 216466350080},
        "/run/lock": {"used_bytes": 4, "total_bytes": 5242880},
        "/run/containerd/io.containerd.grpc.v1.cri/sandboxes/abc123/shm":
            {"used_bytes": 5, "total_bytes": 67108864},
        "/var/lib/kubelet/pods/0102f2e2/volumes/"
        "kubernetes.io~projected/kube-api-access-gjhj7":
            {"used_bytes": 6, "total_bytes": 2164663500800},
    }
    disks = reporter_k8s.build_disk_entries("dgxb200-12", fs_map, 1800000000000)
    assert [d["device"] for d in disks] == ["/dev/md0", "/dev/shm", "/run"]


def test_disk_scrape_cadence(reporter_k8s, monkeypatch):
    calls = []

    def fake_kubectl(*args, timeout=10):
        calls.append(args)
        return CADVISOR_FIXTURE

    monkeypatch.setattr(reporter_k8s, "kubectl", fake_kubectl)
    state = {}
    now = 1000.0
    d1, scraped1 = reporter_k8s.get_node_disks("inf-4x8h100-1", 243379802112,
                                               state, now)
    d2, scraped2 = reporter_k8s.get_node_disks("inf-4x8h100-1", 243379802112,
                                               state, now + 100)
    d3, scraped3 = reporter_k8s.get_node_disks("inf-4x8h100-1", 243379802112,
                                               state, now + 301)
    assert (scraped1, scraped2, scraped3) == (True, False, True)
    assert d1 == d2 == d3
    assert len(calls) == 2  # one scrape per 5-minute window


def test_disk_state_file_roundtrip(reporter_k8s, tmp_path):
    path = str(tmp_path / "k8s-disk-state.json")
    state = {"inf-4x8h100-1": {"scraped_at": 123.0, "disks": [
        {"mount_point": None, "device": "/dev/vda1", "fstype": "unknown",
         "role": "system", "used_bytes": 1, "total_bytes": 2, "error": None},
    ]}}
    reporter_k8s.save_disk_state(path, state)
    assert reporter_k8s.load_disk_state(path) == state
    # missing/corrupt state files degrade to an empty cache
    assert reporter_k8s.load_disk_state(str(tmp_path / "nope.json")) == {}
    (tmp_path / "bad.json").write_text("not json{")
    assert reporter_k8s.load_disk_state(str(tmp_path / "bad.json")) == {}


def _patch_host_metrics(reporter_k8s, monkeypatch):
    def fake_kubectl(*args, timeout=10):
        assert "metrics/cadvisor" in args[-1], args
        return CADVISOR_FIXTURE

    monkeypatch.setattr(reporter_k8s, "kubectl", fake_kubectl)
    monkeypatch.setattr(reporter_k8s, "fetch_stats_summary",
                        lambda name: STATS_SUMMARY_FIXTURE)


def test_process_node_without_exporter_pod_is_degraded(reporter_k8s,
                                                       monkeypatch):
    # A GPU node with no exporter pod must still be reported, degraded.
    _patch_host_metrics(reporter_k8s, monkeypatch)
    payload = reporter_k8s.process_node(make_node("inf-4x8h100-9"), None,
                                        {}, time.time())
    assert set(payload) == PAYLOAD_KEYS
    assert payload["reporter_status"] == "degraded"
    assert payload["last_error"]
    assert "no DCGM exporter pod" in payload["last_error"]
    assert payload["gpus"] == []
    assert set(payload["host"]) == HOST_KEYS
    assert payload["host"]["cpu_count"] == 160
    assert isinstance(payload["host"]["cpu_count"], int)
    assert all(d["mount_point"] is None for d in payload["host"]["disks"])
    assert payload["node_conditions"]["ready"] is True


def test_process_node_with_gpu_metrics_ok(reporter_k8s, monkeypatch):
    _patch_host_metrics(reporter_k8s, monkeypatch)
    monkeypatch.setattr(reporter_k8s, "scrape_dcgm",
                        lambda pod_ip: DCGM_FIXTURE)
    payload = reporter_k8s.process_node(make_node("inf-4x8h100-1"),
                                        "192.168.3.81", {}, time.time())
    assert set(payload) == PAYLOAD_KEYS
    assert payload["reporter_status"] == "ok"
    assert payload["last_error"] is None
    assert len(payload["gpus"]) == 1
    assert payload["gpus"][0]["gpu_util"] == 55.0


def test_process_node_hostname_mismatch_is_degraded(reporter_k8s, monkeypatch):
    _patch_host_metrics(reporter_k8s, monkeypatch)
    monkeypatch.setattr(reporter_k8s, "scrape_dcgm",
                        lambda pod_ip: DCGM_FIXTURE)
    payload = reporter_k8s.process_node(make_node("inf-4x8h100-2"),
                                        "192.168.3.81", {}, time.time())
    assert payload["reporter_status"] == "degraded"
    assert "do not match node name" in payload["last_error"]


def test_main_reports_nodes_first_and_warns_on_skew(reporter_k8s, monkeypatch,
                                                    capsys, tmp_path):
    # kubectl get nodes is the source of truth: a node with no exporter pod
    # is reported degraded, and a pod on a non-GPU node is a loud error.
    nodes = [make_node("inf-4x8h100-1"), make_node("inf-4x8h100-2")]
    reported = {}

    def fake_kubectl(*args, timeout=10):
        return CADVISOR_FIXTURE

    monkeypatch.setattr(reporter_k8s, "REPORT_URL", "http://dummy")
    monkeypatch.setattr(reporter_k8s, "get_nodes", lambda: nodes)
    # inf-4x8h100-2 has no pod; stale-1 is not a GPU node
    monkeypatch.setattr(reporter_k8s, "get_pod_ips",
                        lambda: {"inf-4x8h100-1": "192.168.3.81",
                                 "stale-1": "192.168.99.99"})
    monkeypatch.setattr(reporter_k8s, "kubectl", fake_kubectl)
    monkeypatch.setattr(reporter_k8s, "fetch_stats_summary",
                        lambda name: STATS_SUMMARY_FIXTURE)
    monkeypatch.setattr(reporter_k8s, "scrape_dcgm",
                        lambda pod_ip: DCGM_FIXTURE)
    monkeypatch.setattr(reporter_k8s, "DISK_STATE_FILE",
                        str(tmp_path / "state.json"))
    monkeypatch.setattr(reporter_k8s, "report",
                        lambda payload: reported.setdefault(
                            payload["hostname"], payload))

    reporter_k8s.main()

    assert set(reported) == {"inf-4x8h100-1", "inf-4x8h100-2"}
    assert reported["inf-4x8h100-1"]["reporter_status"] == "ok"
    degraded = reported["inf-4x8h100-2"]
    assert degraded["reporter_status"] == "degraded"
    assert degraded["last_error"]
    err = capsys.readouterr().err
    assert "no DCGM exporter pod" in err
    assert "stale-1" in err  # exporter pod on a non-GPU node is loud


# --- driver signals (exec nvidia-smi + kernel journal) ----------------------

# The kernel journal of a real burst (2026-10-27, an H100 node, 18:48:32 UTC),
# as `journalctl _TRANSPORT=kernel -o json --output-fields=MESSAGE,
# __REALTIME_TIMESTAMP` prints it, trimmed to 15 of its 171 Xid lines and two
# NVSwitch SXid lines. The device-plugin feed this replaces lost every Xid 74
# and 154 of that burst.
JOURNAL_BURST = (Path(__file__).parent / "journal-xid-burst.jsonl").read_text()
BURST_CURSORS = [json.loads(line)["__CURSOR"]
                 for line in JOURNAL_BURST.splitlines()]
BURST_XIDS = [79] + [154] * 8 + [45] * 3 + [74] * 3

# nvidia-smi --query-gpu=SMI_FIELDS --format=csv,noheader. The shape and the
# [N/A] spelling follow nvidia-smi docs; row 1 is a MIG-style host where
# remapped rows are not readable.
SMI_FIXTURE = "\n".join([
    "GPU-aaaa, 00000000:1B:00.0, None, No, 0",
    "GPU-bbbb, 00000000:43:00.0, Node Reboot Required, Yes, 3",
    "GPU-cccc, 00000000:52:00.0, [N/A], [N/A], [N/A]",
    "garbage line",
])


def test_parse_smi_gpus(reporter_k8s):
    gpus = reporter_k8s.parse_smi_gpus(SMI_FIXTURE)
    assert sorted(gpus) == ["GPU-aaaa", "GPU-bbbb", "GPU-cccc"]
    assert gpus["GPU-aaaa"] == {
        "bus_id": "00000000:1B:00.0", "recovery_action": "None",
        "remapped_rows_failure": False, "ecc_uncorrected": 0,
    }
    assert gpus["GPU-bbbb"]["recovery_action"] == "Node Reboot Required"
    assert gpus["GPU-bbbb"]["remapped_rows_failure"] is True
    assert gpus["GPU-bbbb"]["ecc_uncorrected"] == 3
    # [N/A] is a missing reading, never a passing value.
    assert gpus["GPU-cccc"]["recovery_action"] is None
    assert gpus["GPU-cccc"]["remapped_rows_failure"] is None
    assert gpus["GPU-cccc"]["ecc_uncorrected"] is None


def test_parse_smi_accepts_numeric_failure_flag(reporter_k8s):
    gpus = reporter_k8s.parse_smi_gpus(
        "GPU-a, 00000000:1B:00.0, None, 1, 0\n"
        "GPU-b, 00000000:43:00.0, None, 0, 0")
    assert gpus["GPU-a"]["remapped_rows_failure"] is True
    assert gpus["GPU-b"]["remapped_rows_failure"] is False


def test_parse_journal_xids_keeps_every_xid_of_a_burst(reporter_k8s):
    xids, cursor = reporter_k8s.parse_journal_xids(JOURNAL_BURST)
    assert [x["xid"] for x in xids] == BURST_XIDS
    assert xids[0] == {
        "bus_id": "0000:f1:00", "xid": 79,
        "at": "2026-10-27T18:48:32.441307+00:00",
        "message": "GPU has fallen off the bus.",
    }
    assert xids[-1]["bus_id"] == "0000:f5:00"
    assert xids[-1]["message"].startswith("pid=")
    # The cursor moves past every entry read, the SXid lines included.
    assert cursor == BURST_CURSORS[-1]


def test_journal_xid_messages_are_capped_or_empty(reporter_k8s):
    def entry(message):
        return json.dumps({"__CURSOR": "s=1", "__REALTIME_TIMESTAMP": "0",
                           "MESSAGE": message})
    long_line = entry("NVRM: Xid (PCI:0000:f5:00): 74, " + "x" * 600)
    bare_line = entry("NVRM: Xid (PCI:0000:f5:00): 79")
    xids, _ = reporter_k8s.parse_journal_xids(long_line + "\n" + bare_line)
    assert xids[0]["message"] == "x" * 512
    assert xids[1]["message"] == ""


def test_parse_journal_xids_without_entries(reporter_k8s):
    assert reporter_k8s.parse_journal_xids("") == ([], None)
    assert reporter_k8s.parse_journal_xids("not json\n") == ([], None)


def test_capped_journal_read_stops_at_the_last_sent_xid(reporter_k8s,
                                                        monkeypatch):
    monkeypatch.setattr(reporter_k8s, "MAX_XIDS_PER_REPORT", 2)
    xids, cursor = reporter_k8s.parse_journal_xids(JOURNAL_BURST)
    assert [x["xid"] for x in xids] == [79, 154]
    # The next read starts after the second Xid, so the rest go out then.
    assert cursor == BURST_CURSORS[1]


def test_read_journal_runs_the_host_journalctl(reporter_k8s, monkeypatch):
    calls = []

    def fake_kubectl(*args, timeout=10):
        calls.append((args, timeout))
        return ""

    monkeypatch.setattr(reporter_k8s, "kubectl", fake_kubectl)
    reporter_k8s.read_journal("pod-1", None)
    reporter_k8s.read_journal("pod-1", "s=abc")
    base = ("exec", "-n", "gpu-operator", "pod-1", "-c",
            "nvidia-device-plugin", "--", "chroot", "/host", "journalctl",
            "_TRANSPORT=kernel", "--no-pager", "-o", "json",
            "--output-fields=MESSAGE,__REALTIME_TIMESTAMP")
    # First run: only where the kernel journal ends, never its history.
    assert calls[0] == (base + ("-n", "1"), reporter_k8s.DRIVER_READ_TIMEOUT)
    assert calls[1] == (base + ("--after-cursor=s=abc", "-n", "+10000"),
                        reporter_k8s.DRIVER_READ_TIMEOUT)


def test_driver_fields_from_node_status(reporter_k8s):
    node = make_node("gpu-node-1")
    node["status"]["capacity"]["nvidia.com/gpu"] = "8"
    node["status"]["allocatable"] = {"nvidia.com/gpu": "5"}
    fields = reporter_k8s.driver_fields(node)
    assert fields == {
        "xids": None, "allocatable_gpus": 5, "capacity_gpus": 8,
        "mig_slices": None, "root_owned_slots": None,
        "gpu_query_hung": None, "gpu_query_error": None,
        "network_probes": None, "fabric_ok": None, "fabric_error": None,
    }
    # No allocatable entry is a missing reading, not 0.
    assert reporter_k8s.driver_fields(
        make_node("n"))["allocatable_gpus"] is None


# gpu 1 carries smi's first uuid, so a join by index would mix them up.
DCGM_TWO_GPU = (DCGM_FIXTURE.replace("GPU-aaaa", "GPU-bbbb")
                + DCGM_FIXTURE.replace('gpu="0"', 'gpu="1"'))


# FABRIC_SCRIPT output captured from device-plugin pods. A row given as
# state, status, summary gets the health detail a healthy node reports
# (bandwidth, route recovery, route unhealthy, access timeout).
def fabric_output(now_s, rows, journal=None, nvlinks=None, fm_ok=None,
                  tz_offset="+0000", tz_name=None):
    rows = [row if row.count(",") == 6 else row + ", N/A, N/A, N/A, False"
            for row in rows]
    host_time = f"host_time {now_s} {tz_offset}" + (f" {tz_name}" if tz_name else "")
    lines = [host_time]
    if journal:
        lines.append(journal)
    lines.append("__fabric_journal_ok__")
    if fm_ok:
        lines.append(f"fm_ok {fm_ok}")
    lines.extend(["nvlink ok", *(nvlinks or nvlink_status(len(rows))),
                  *(f"{i}, {row}" for i, row in enumerate(rows))])
    return "\n".join(lines)


# `nvidia-smi nvlink -s` as a B200 prints it: 18 links per GPU, and an
# inactive link shows <inactive> in place of its speed.
def nvlink_status(gpus, inactive=()):
    lines = []
    for gpu in range(gpus):
        lines.append(f"GPU {gpu}: NVIDIA B200 (UUID: GPU-{gpu:08x})")
        for link in range(18):
            speed = "<inactive>" if (gpu, link) in inactive else "50 GB/s"
            lines.append(f"\t Link {link}: {speed}")
    return lines


FABRIC_HEALTHY = fabric_output(1796944500, ["Completed, Success, Healthy"] * 8)
FABRIC_NO_HEALTH_SUMMARY = fabric_output(1796944500, ["Completed, Success, N/A"] * 8)
# A node six minutes after its reboot, Fabric Manager not done yet.
FABRIC_REGISTERING = fabric_output(1796944500, ["In Progress, N/A, N/A"] * 8)
# Kernel line format from `journalctl -k -o short-unix`, while every GPU
# still reported a healthy fabric.
FM_NOT_PRESENT = (
    "1794577692.875088 gpu-node-1 kernel: NVRM: nvCheckOkFailedNoLog: Check "
    "failed: Fabric Manager is not loaded [NV_ERR_FABRIC_MANAGER_NOT_PRESENT] "
    "(0x0000007A) returned from status @ mem_multicast_fabric.c:3039")


# PROBE_SCRIPT output captured from a device-plugin pod (2026-11-18).
PROBE_OUTPUT = "\n".join([
    "registry 0 100 HTTP/1.1 401 Unauthorized",
    "pypi 0 100 HTTP/1.1 200 OK",
    "github 0 410 HTTP/1.1 200 OK",
])


def _patch_driver_reads(reporter_k8s, monkeypatch, smi=SMI_FIXTURE,
                        journal=JOURNAL_BURST, probes=PROBE_OUTPUT,
                        fabric=FABRIC_REGISTERING):
    def fake_kubectl(*args, timeout=10):
        if args[0] == "exec" and "journalctl" in args:
            if journal is None:
                raise RuntimeError("kubectl exec failed: Forbidden")
            return journal
        if args[0] == "exec" and "fabric" in args[-1]:
            if fabric is None:
                raise RuntimeError("kubectl exec failed: Forbidden")
            return fabric
        if args[0] == "exec" and "sh" in args:
            if probes is None:
                raise RuntimeError("kubectl exec failed: Forbidden")
            return probes
        if args[0] == "exec":
            if isinstance(smi, Exception):
                raise smi
            if smi is None:
                raise RuntimeError("kubectl exec failed: Forbidden")
            return smi
        return CADVISOR_FIXTURE

    monkeypatch.setattr(reporter_k8s, "kubectl", fake_kubectl)
    monkeypatch.setattr(reporter_k8s, "fetch_stats_summary",
                        lambda name: STATS_SUMMARY_FIXTURE)
    monkeypatch.setattr(reporter_k8s, "scrape_dcgm",
                        lambda pod_ip: DCGM_TWO_GPU)


def test_process_node_merges_driver_readings(reporter_k8s, monkeypatch):
    _patch_driver_reads(reporter_k8s, monkeypatch)
    state = {reporter_k8s.XID_STATE_KEY: {"inf-4x8h100-1": "s=old"}}
    payload = reporter_k8s.process_node(
        make_node("inf-4x8h100-1"), "192.168.3.81", state, time.time(),
        "plugin-pod")
    assert payload["reporter_status"] == "ok"
    g0, g1 = payload["gpus"]
    assert "uuid" not in g0  # join key only, not a reported field
    assert g0["recovery_action"] == "Node Reboot Required"
    assert g0["remapped_rows_failure"] is True
    assert g1["recovery_action"] == "None"
    assert g1["remapped_rows_failure"] is False
    assert g1["ecc_uncorrected"] == 0
    assert [x["xid"] for x in payload["xids"]] == BURST_XIDS
    assert payload["gpu_query_hung"] is False
    assert payload["gpu_query_error"] is None
    assert [p["ok"] for p in payload["network_probes"]] == [True] * 3
    assert payload["fabric_ok"] is False
    assert payload["fabric_error"] == "GPU 0-7 fabric state In Progress"
    assert state[reporter_k8s.XID_STATE_KEY]["inf-4x8h100-1"] == \
        BURST_CURSORS[-1]


def test_process_node_first_run_starts_the_cursor_at_the_journal_end(
        reporter_k8s, monkeypatch):
    # The first read is `-n 1`: its one entry only places the cursor.
    last = JOURNAL_BURST.splitlines()[-1]
    _patch_driver_reads(reporter_k8s, monkeypatch, journal=last)
    state = {}
    payload = reporter_k8s.process_node(
        make_node("inf-4x8h100-1"), "192.168.3.81", state, time.time(),
        "plugin-pod")
    assert payload["xids"] == []
    assert state[reporter_k8s.XID_STATE_KEY]["inf-4x8h100-1"] == \
        BURST_CURSORS[-1]


def test_a_quiet_journal_keeps_the_cursor(reporter_k8s, monkeypatch):
    _patch_driver_reads(reporter_k8s, monkeypatch, journal="")
    state = {reporter_k8s.XID_STATE_KEY: {"inf-4x8h100-1": "s=old"}}
    payload = reporter_k8s.process_node(
        make_node("inf-4x8h100-1"), "192.168.3.81", state, time.time(),
        "plugin-pod")
    assert payload["xids"] == []
    assert state[reporter_k8s.XID_STATE_KEY]["inf-4x8h100-1"] == "s=old"


def test_process_node_failed_reads_are_null_not_degraded(reporter_k8s,
                                                         monkeypatch, capsys):
    _patch_driver_reads(reporter_k8s, monkeypatch, smi=None, journal=None,
                        probes=None, fabric=None)
    state = {reporter_k8s.XID_STATE_KEY: {"inf-4x8h100-1": "s=old"}}
    payload = reporter_k8s.process_node(
        make_node("inf-4x8h100-1"), "192.168.3.81", state, time.time(),
        "plugin-pod")
    assert payload["reporter_status"] == "ok"
    assert payload["xids"] is None
    # An exec kubectl refused is no reading, not a hang or a dead network.
    assert payload["gpu_query_hung"] is None
    assert payload["network_probes"] is None
    assert payload["fabric_ok"] is None
    assert payload["fabric_error"] is None
    err = capsys.readouterr().err
    assert ("  WARNING: fabric exec on inf-4x8h100-1 failed: kubectl exec "
            "failed: Forbidden\n") in err
    assert ("  WARNING: kernel journal read on inf-4x8h100-1 failed: kubectl "
            "exec failed: Forbidden\n") in err
    for g in payload["gpus"]:
        assert g["recovery_action"] is None
        assert g["remapped_rows_failure"] is None
        assert g["ecc_uncorrected"] is None
    # A failed journal read leaves the cursor so the next run covers the gap.
    assert state[reporter_k8s.XID_STATE_KEY]["inf-4x8h100-1"] == "s=old"


def test_process_node_without_plugin_pod_reports_null(reporter_k8s,
                                                      monkeypatch):
    _patch_driver_reads(reporter_k8s, monkeypatch)
    payload = reporter_k8s.process_node(
        make_node("inf-4x8h100-1"), "192.168.3.81", {}, time.time())
    assert payload["xids"] is None
    assert all(g["recovery_action"] is None for g in payload["gpus"])


def test_main_keeps_log_cursor_when_post_fails(reporter_k8s, monkeypatch,
                                               tmp_path):
    _patch_driver_reads(reporter_k8s, monkeypatch)
    state_file = tmp_path / "state.json"
    since = "s=old"
    state_file.write_text(json.dumps(
        {reporter_k8s.XID_STATE_KEY: {"inf-4x8h100-1": since}}))
    monkeypatch.setattr(reporter_k8s, "REPORT_URL", "http://dummy")
    monkeypatch.setattr(reporter_k8s, "DISK_STATE_FILE", str(state_file))
    monkeypatch.setattr(reporter_k8s, "get_nodes",
                        lambda: [make_node("inf-4x8h100-1")])
    monkeypatch.setattr(reporter_k8s, "get_pod_ips",
                        lambda: {"inf-4x8h100-1": "192.168.3.81"})
    monkeypatch.setattr(reporter_k8s, "get_plugin_pods",
                        lambda: {"inf-4x8h100-1": "plugin-pod"})

    def failing_report(payload):
        raise OSError("down")

    monkeypatch.setattr(reporter_k8s, "report", failing_report)
    try:
        reporter_k8s.main()
    except SystemExit:
        pass
    saved = reporter_k8s.load_disk_state(str(state_file))
    assert saved[reporter_k8s.XID_STATE_KEY]["inf-4x8h100-1"] == since


# --- GPU hang and network probes ----------------------------------------------
def test_nvidia_smi_error_inside_the_pod_is_a_hang(reporter_k8s, monkeypatch):
    _patch_driver_reads(reporter_k8s, monkeypatch, smi=RuntimeError(
        "kubectl exec -n failed: command terminated with exit code 15"))
    payload = reporter_k8s.process_node(
        make_node("inf-4x8h100-1"), "192.168.3.81", {}, time.time(),
        "plugin-pod")
    assert payload["gpu_query_hung"] is True
    assert "exit code 15" in payload["gpu_query_error"]
    assert all(g["recovery_action"] is None for g in payload["gpus"])


def test_nvidia_smi_exec_past_the_hang_timeout_is_a_hang(reporter_k8s,
                                                         monkeypatch):
    import subprocess

    def hung(cmd, **kwargs):
        assert kwargs["timeout"] == reporter_k8s.GPU_HANG_TIMEOUT
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(reporter_k8s.subprocess, "run", hung)
    assert reporter_k8s.read_smi("plugin-pod") == (
        {}, True, "nvidia-smi exec did not return in 30 s")


def test_parse_probe_output(reporter_k8s):
    assert reporter_k8s.parse_probe_output(PROBE_OUTPUT) == [
        {"target": "github", "ok": True, "error": None, "latency_ms": 410},
        {"target": "registry", "ok": True, "error": None, "latency_ms": 100},
        {"target": "pypi", "ok": True, "error": None, "latency_ms": 100},
    ]
    # Failure lines as the plugin image's openssl prints them.
    down = "\n".join([
        "github 1 100 40F701379E7C0000:error:10080002:BIO routines:"
        "BIO_lookup_ex:system lib:../crypto/bio/bio_addr.c:767:"
        "Name or service not known",
        "registry 143 11000 timed out",
        "pypi 1 100 40B7A7E8367B0000:error:8000006F:system library:"
        "BIO_connect:Connection refused:../crypto/bio/bio_sock2.c:183:"
        "calling connect()",
    ])
    assert [(p["target"], p["ok"], p["error"], p["latency_ms"])
            for p in reporter_k8s.parse_probe_output(down)] == [
        ("github", False, "dns", None),
        ("registry", False, "timeout", None),
        ("pypi", False, "connect", None),
    ]


def test_probe_error_kinds(reporter_k8s):
    kind = reporter_k8s.probe_error_kind
    assert kind(0, "HTTP/1.1 401 Unauthorized") is None
    assert kind(1, "405769E08D7C0000:error:0A00010B:SSL routines:"
                   "tls_validate_record_header:wrong version number") == "tls"
    # A DNS failure also says connect:errno; the lookup decides it.
    assert kind(1, "error:10080002:BIO routines:BIO_lookup_ex:system lib "
                   "connect:errno=2") == "dns"
    assert kind(1, "connect:errno=113") == "connect"
    assert kind(143, "") == "timeout"
    assert kind(1, "") == "other"
    # A page saying "not found" is still an answer; only 127 is no tool.
    assert kind(0, "HTTP/1.1 404 Not Found") is None


def test_probe_output_without_every_target_is_no_reading(reporter_k8s):
    import pytest

    with pytest.raises(RuntimeError, match="registry"):
        reporter_k8s.parse_probe_output("github 0 1 \npypi 0 1 ")
    # A line with no output field at all still parses.
    assert [p["ok"] for p in reporter_k8s.parse_probe_output(
        "github 0 1\nregistry 0 1\npypi 143 1")] == [True, True, False]
    # A plugin image without openssl can't say anything about the network.
    with pytest.raises(RuntimeError, match="^probe tool missing: sh: openssl"):
        reporter_k8s.parse_probe_output("\n".join(
            f"{t} 127 0 sh: openssl: not found" for t, _ in
            reporter_k8s.NETWORK_PROBES))
    # A line with no output field reports no made-up output.
    with pytest.raises(RuntimeError, match="^probe tool missing: $"):
        reporter_k8s.parse_probe_output("github 127 0")


def test_read_network_probes_gives_up_after_the_probe_timeout(
        reporter_k8s, monkeypatch):
    sent = {}

    def fake_kubectl(*args, timeout=10):
        sent["script"], sent["timeout"] = args[-1], timeout
        return PROBE_OUTPUT

    monkeypatch.setattr(reporter_k8s, "kubectl", fake_kubectl)
    assert len(reporter_k8s.read_network_probes("plugin-pod")) == 3
    # Gives up 11 s in (centiseconds), inside the 15 s exec timeout.
    assert "+ 1100 ))" in sent["script"]
    assert sent["timeout"] == 15


FAKE_OPENSSL = """#!/bin/sh
# Stands in for the plugin image's openssl: the host picks the behaviour.
for a in "$@"; do case $a in *:443) host=${a%:443} ;; esac; done
case $host in
  ok.test) cat > "$FAKE_LOG"; echo "Connecting to 1.2.3.4" >&2
           echo "HTTP/1.1 401 Unauthorized"; echo "Date: today" ;;
  bad.test) echo "Connecting to 1.2.3.4" >&2
            echo "x:error:0A00010B:SSL routines:wrong version number" >&2
            exit 1 ;;
  hang.test) exec sleep 30 ;;
esac
"""


@pytest.mark.skipif(not Path("/proc/uptime").exists(),
                    reason="the probe clock is Linux /proc/uptime")
def test_probe_script_end_to_end(reporter_k8s, tmp_path):
    """The script's own logic, run by sh against a fake openssl.

    Leaving no orphans can only be checked in the real image; this pins the
    output format, the request it sends and the kill on timeout.
    """
    import os
    import subprocess

    fake = tmp_path / "openssl"
    fake.write_text(FAKE_OPENSSL)
    fake.chmod(0o755)
    # 10x slower than asked, as on a loaded node: the deadline is wall
    # time, so the 0.5 s limit must still hold.
    usleep = tmp_path / "usleep"
    usleep.write_text("#!/bin/sh\nsleep 0.1\n")
    usleep.chmod(0o755)
    targets = "ok=https://ok.test/v2/ bad=https://bad.test hang=https://hang.test"
    script = reporter_k8s.PROBE_SCRIPT % (50, targets)
    started = time.monotonic()
    out = subprocess.run(
        ["sh", "-c", script], capture_output=True, text=True, timeout=20,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
             "FAKE_LOG": str(tmp_path / "request")},
    ).stdout
    elapsed = time.monotonic() - started
    lines = {line.split(" ")[0]: line for line in out.splitlines()}
    assert lines["ok"].split(" ", 3)[1] == "0"
    assert lines["ok"].endswith(" HTTP/1.1 401 Unauthorized")
    assert lines["bad"].split(" ", 3)[1] == "1"
    assert lines["bad"].endswith("SSL routines:wrong version number")
    assert lines["hang"].split(" ", 3)[1] == "143"
    assert lines["hang"].endswith(" timed out")
    assert elapsed < 2  # 50 slow ticks would be 5 s
    assert (tmp_path / "request").read_bytes() == (
        b"HEAD /v2/ HTTP/1.0\r\nHost: ok.test\r\n\r\n")
    assert [p["error"] for p in reporter_k8s.parse_probe_output(
        out.replace("ok ", "github ").replace("bad ", "registry ")
        .replace("hang ", "pypi "))] == [None, "tls", "timeout"]


def test_parse_fabric_output(reporter_k8s):
    parse = reporter_k8s.parse_fabric_output
    assert parse(FABRIC_HEALTHY) == (True, None)
    # Some GPUs report no health summary; N/A is not a fault.
    assert parse(FABRIC_NO_HEALTH_SUMMARY) == (True, None)
    ok, error = parse(FABRIC_REGISTERING)
    assert ok is False
    assert error == "GPU 0-7 fabric state In Progress"
    # A healthy-looking fabric with the driver refusing multicast is a fault
    # only when refusals recur at least 60 s apart within the 1-hour window
    # (filtering out a one-second blip while still catching a real FM outage
    # where refusals keep arriving up to 54 min apart).
    healthy = ["Completed, Success, Healthy"] * 8
    def fm_line(ts):
        return FM_NOT_PRESENT.replace("1794577692.875088", f"{ts:.6f}")

    # One-second burst (2 lines at one timestamp) and 59 s span stay healthy.
    blip = "\n".join([fm_line(1794577692.0), fm_line(1794577692.0)])
    assert parse(fabric_output(1794577692 + 300, healthy, blip)) == (True, None)
    short_span = "\n".join([fm_line(1794577692.0), fm_line(1794577751.0)])
    assert parse(fabric_output(1794577751 + 300, healthy, short_span)) == (
        True, None)

    # 60 s span trips for the full 60 min after the latest refusal, then clears.
    sustained = "\n".join([fm_line(1794577692.0), fm_line(1794577752.0)])
    ok, error = parse(fabric_output(1794577752 + 3600, healthy, sustained))
    assert ok is False
    assert error == ("the driver logged NV_ERR_FABRIC_MANAGER_NOT_PRESENT "
                     "60 min ago")
    assert parse(fabric_output(1794577752 + 3601, healthy, sustained)) == (
        True, None)

    # Gap boundary between refusals: 3600 s apart trips; 3601 s apart does not.
    at_window = "\n".join([fm_line(1794577692.0), fm_line(1794577692.0 + 3600)])
    ok, error = parse(fabric_output(1794577692 + 3600 + 60, healthy, at_window))
    assert ok is False
    assert error == ("the driver logged NV_ERR_FABRIC_MANAGER_NOT_PRESENT "
                     "1 min ago")
    past_window = "\n".join([fm_line(1794577692.0), fm_line(1794577692.0 + 3601)])
    assert parse(fabric_output(1794577692 + 3601 + 60, healthy, past_window)) == (
        True, None)

    # A new refusal arriving <60 s after a confirmed pair must not clear the
    # fault early; the confirmed pair holds for a full hour, and a later
    # refusal >=60 s after it extends the hold.
    three_events = "\n".join([fm_line(1000.0), fm_line(4600.0), fm_line(4630.0)])
    assert parse(fabric_output(4630, healthy, three_events))[0] is False
    assert parse(fabric_output(4930, healthy, three_events))[0] is False
    assert parse(fabric_output(4600 + 3600, healthy, three_events))[0] is False
    assert parse(fabric_output(4600 + 3601, healthy, three_events)) == (
        True, None)
    four_events = "\n".join([
        fm_line(1000.0), fm_line(4600.0), fm_line(4630.0), fm_line(4660.0),
    ])
    assert parse(fabric_output(4660 + 3600, healthy, four_events))[0] is False
    assert parse(fabric_output(4660 + 3601, healthy, four_events)) == (
        True, None)

    # Slight clock skew (confirmed_at slightly ahead of now_s) clamps to 0 min.
    ok, error = parse(fabric_output(4659, healthy, four_events))
    assert ok is False
    assert error == ("the driver logged NV_ERR_FABRIC_MANAGER_NOT_PRESENT "
                     "0 min ago")

    # Large flood (10,000 lines) must parse in linear time, not O(N^2).
    flood = "\n".join(fm_line(1000.0 + i * 0.01) for i in range(10000))
    started = time.monotonic()
    assert parse(fabric_output(1200, healthy, flood))[0] is False
    assert time.monotonic() - started < 0.5

    # FABRIC_SCRIPT must keep every NV_ERR_FABRIC_MANAGER_NOT_PRESENT line
    # (never pipe the kernel refusal grep through tail -n 1).
    for script_line in reporter_k8s.FABRIC_SCRIPT.splitlines():
        if "NV_ERR_FABRIC_MANAGER_NOT_PRESENT" in script_line:
            assert "tail -n 1" not in script_line


def test_parse_fabric_output_corroborates_with_fm_allocations(reporter_k8s):
    parse = reporter_k8s.parse_fabric_output
    healthy = ["Completed, Success, Healthy"] * 8

    def fm_line(ts):
        return FM_NOT_PRESENT.replace("1794577692.875088", f"{ts:.6f}")

    # Transient in-band NACKs 263 s apart while FM keeps allocating MLIDs
    # (host in PST -0800):
    #   refusal 1: 2026-12-10 22:12:55.672 UTC (14:12:55 PST) = 1796940775.672
    #   FM ok:     2026-12-10 22:17:13 UTC     (14:17:13 PST) = 1796941033
    #   refusal 2: 2026-12-10 22:17:18.190 UTC (14:17:18 PST) = 1796941038.190
    #   FM ok 2:   2026-12-10 22:17:22 UTC     (14:17:22 PST) = 1796941042
    two_blips = "\n".join([
        fm_line(1796940775.672054),
        fm_line(1796940775.672170),
        fm_line(1796941038.190216),
        fm_line(1796941038.190279),
    ])
    fm_ok_between = (
        "[Dec 10 2026 14:17:13] [INFO] [tid 10553] reduction manager "
        "allocated MLID 0xc003 for multicast team with multicast Id 1016 "
        "in partition 57082 successfully."
    )
    fm_ok_after = (
        "[Dec 10 2026 14:17:22] [INFO] [tid 10553] reduction manager "
        "allocated MLID 0xc004 for multicast team with multicast Id 1017 "
        "in partition 57082 successfully."
    )
    # Even before FM allocates after refusal 2, refusal 1 was cleared by
    # fm_ok_between, leaving only refusal 2 (0 s span < 60 s).
    assert parse(fabric_output(
        1796941040, healthy, two_blips, fm_ok=fm_ok_between,
        tz_offset="-0800", tz_name="America/Los_Angeles",
    )) == (True, None)
    # Once FM allocates after refusal 2, all refusals are cleared.
    assert parse(fabric_output(
        1796941200, healthy, two_blips, fm_ok=fm_ok_after,
        tz_offset="-0800", tz_name="America/Los_Angeles",
    )) == (True, None)

    # Real FM outage: FM stopped allocating at 13:48:10 UTC (05:48:10 PST),
    # then refusals kept arriving for >60 s.
    fm_ok_before_outage = (
        "[Nov 13 2026 05:48:10] [INFO] [tid 10553] reduction manager "
        "allocated MLID 0xc001 for multicast team with multicast Id 10 "
        "in partition 57082 successfully."
    )
    outage = "\n".join([
        fm_line(1794577692.875088),  # 13:48:12 UTC
        fm_line(1794577706.682091),  # 13:48:26 UTC
        fm_line(1794577752.811072),  # 13:49:12 UTC (+59.94 s)
        fm_line(1794577804.429104),  # 13:50:04 UTC (+111.55 s)
    ])
    ok, error = parse(fabric_output(
        1794577864, healthy, outage, fm_ok=fm_ok_before_outage,
        tz_offset="-0800", tz_name="America/Los_Angeles",
    ))
    assert ok is False
    assert error == "the driver logged NV_ERR_FABRIC_MANAGER_NOT_PRESENT 1 min ago"

    # Same-second boundary: FM allocation at second S (22:12:55) has 1-second
    # resolution, so refusals at S.999 and S+60.999 stay active (do not hide an
    # outage that began later in second S). Refusals strictly before S clear.
    fm_ok_utc = (
        "[Dec 10 2026 22:12:55] [INFO] [tid 5260] successfully setup "
        "multicast team for request id 1796940775000000."
    )
    same_sec_outage = "\n".join([fm_line(1796940775.999), fm_line(1796940835.999)])
    assert parse(fabric_output(
        1796940900, healthy, same_sec_outage, fm_ok=fm_ok_utc, tz_offset="+0000",
    ))[0] is False
    before_sec_cleared = "\n".join([fm_line(1796940774.999), fm_line(1796940834.999)])
    assert parse(fabric_output(
        1796940900, healthy, before_sec_cleared, fm_ok=fm_ok_utc, tz_offset="+0000",
    )) == (True, None)

    # DST fall-back (2026-11-01 America/Los_Angeles):
    # - 01:10 local is ambiguous (08:10 UTC PDT vs 09:10 UTC PST). Read at
    #   01:20 PST (1793524800), it must NOT be interpreted as 09:10 UTC to hide
    #   refusals at 09:02 (1793523720) and 09:04 (1793523840) UTC.
    # - 00:50 local is unambiguously 07:50 UTC (PDT -0700), even when read at
    #   01:20 PST (-0800), so refusals at 08:30 and 08:32 UTC (inside the 1-hour
    #   window, before 08:50 UTC) still fail.
    dst_refusals = "\n".join([fm_line(1793523720.0), fm_line(1793523840.0)])
    ambiguous_fm_ok = (
        "[Nov 01 2026 01:10:00] [INFO] [tid 1] allocated MLID 0xc001 successfully."
    )
    assert parse(fabric_output(
        1793524800, healthy, dst_refusals, fm_ok=ambiguous_fm_ok,
        tz_offset="-0800", tz_name="America/Los_Angeles",
    ))[0] is False
    pre_dst_fm_ok = (
        "[Nov 01 2026 00:50:00] [INFO] [tid 1] allocated MLID 0xc001 successfully."
    )
    pre_dst_refusals = "\n".join([fm_line(1793521800.0), fm_line(1793521920.0)])
    assert parse(fabric_output(
        1793524800, healthy, pre_dst_refusals, fm_ok=pre_dst_fm_ok,
        tz_offset="-0800", tz_name="America/Los_Angeles",
    ))[0] is False

    # Future-clock guard: a parsed fm_ok > 5 s ahead of host_time is ignored;
    # within 5 s slack it is accepted (and clears refusals strictly before it).
    future_fm_ok = (
        "[Dec 10 2026 22:14:06] [INFO] [tid 5260] multicast group 7 is allocated."
    )
    assert parse(fabric_output(
        1796940840, healthy, same_sec_outage, fm_ok=future_fm_ok, tz_offset="+0000",
    ))[0] is False
    within_slack = (
        "[Dec 10 2026 22:14:05] [INFO] [tid 5260] multicast group 7 is allocated."
    )
    assert parse(fabric_output(
        1796940840, healthy, same_sec_outage, fm_ok=within_slack, tz_offset="+0000",
    )) == (True, None)

    # Unparseable fm_ok timestamp, missing tz_name for non-UTC offset, spring-forward
    # gap, or unknown IANA tz_name all fail safe (do not clear refusals).
    assert parse(fabric_output(
        1796940900, healthy, same_sec_outage, fm_ok="garbage line", tz_offset="+0000",
    ))[0] is False
    assert parse(fabric_output(
        1796940900, healthy, same_sec_outage, fm_ok=fm_ok_after, tz_offset="-0800",
    ))[0] is False
    assert reporter_k8s._parse_fm_log_time(
        "[Mar 08 2026 02:30:00] [INFO] ok", "-0700", tz_name="America/Los_Angeles",
    ) is None
    assert reporter_k8s._parse_fm_log_time(
        "[Dec 10 2026 10:00:00] [INFO] ok", "+0000", tz_name="Mars/Olympus",
    ) is None

    # Positive IANA timezone (+0530 Asia/Kolkata), minute/second precision, and all 12 months.
    assert reporter_k8s._parse_fm_log_time(
        "[Dec 10 2026 03:42:55] [INFO] ok", "+0530", tz_name="Asia/Kolkata",
    ) == 1796854375  # 2026-12-09 22:12:55 UTC
    assert reporter_k8s._parse_fm_log_time(
        "[Dec 10 2026 14:17:18] [INFO] ok", "-0800", tz_name="America/Los_Angeles",
    ) == 1796941038
    expected_months = [
        ("Jan", 1767225600), ("Feb", 1769904000), ("Mar", 1772323200),
        ("Apr", 1775001600), ("May", 1777593600), ("Jun", 1780272000),
        ("Jul", 1782864000), ("Aug", 1785542400), ("Sep", 1788220800),
        ("Oct", 1790812800), ("Nov", 1793491200), ("Dec", 1796083200),
    ]
    for abbr, expected_ts in expected_months:
        assert reporter_k8s._parse_fm_log_time(
            f"[{abbr} 01 2026 00:00:00] [INFO] ok", "+0000",
        ) == expected_ts

    # Multiple stale refusals before the active 1-hour window advance lo past index 1.
    stale_then_short = "\n".join([
        fm_line(1796935000.0), fm_line(1796936000.0),
        fm_line(1796940990.0), fm_line(1796941000.0),
    ])
    assert parse(fabric_output(1796941000, healthy, stale_then_short)) == (True, None)


def test_fabric_script_executes_and_fails_closed_on_journal_error(
    reporter_k8s, tmp_path,
):
    """Run FABRIC_SCRIPT verbatim with fake chroot/nvidia-smi binaries."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fm_log = tmp_path / "fabricmanager.log"
    fm_log.write_text(
        "[Dec 10 2026 14:17:20] [INFO] [tid 10553] reduction manager "
        "allocated MLID 0xc004 for multicast team with multicast Id 1017 "
        "in partition 57082 successfully.\n"
        "[Dec 10 2026 14:17:22] [INFO] [tid 10553] multicast group 12 is allocated.\n"
        "[Dec 10 2026 14:17:25] [INFO] [tid 10553] freed MLID for multicast "
        "team with multicast Id 1017 in partition 57082 successfully.\n"
        "[Dec 10 2026 14:17:26] [ERROR] [tid 10553] failed to get MLID for "
        "multicast team\n"
    )
    chroot = bin_dir / "chroot"
    chroot.write_text(
        "#!/bin/sh\n"
        "shift\n"
        "case \"$1\" in\n"
        "  readlink) echo \"/usr/share/zoneinfo/America/Los_Angeles\" ;;\n"
        "  date) echo \"1796941200 -0800\" ;;\n"
        "  journalctl)\n"
        "    if [ \"$FAKE_JOURNAL_FAIL\" = \"1\" ]; then exit 1; fi\n"
        "    printf '%s\\n' "
        "\"1796940775.672054 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\" "
        "\"1796941038.190216 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\"\n"
        "    ;;\n"
        "esac\n"
    )
    chroot.chmod(0o755)
    smi = bin_dir / "nvidia-smi"
    smi.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"nvlink\" ]; then\n"
        "  echo \"GPU 0: NVIDIA B200 (UUID: GPU-0)\"\n"
        "  echo \"\t Link 0: 50 GB/s\"\n"
        "else\n"
        "  echo \"0, Completed, Success, Healthy, Full, N/A, N/A, False\"\n"
        "fi\n"
    )
    smi.chmod(0o755)
    script = reporter_k8s.FABRIC_SCRIPT.replace(
        "/host/var/log/fabricmanager.log", str(fm_log),
    )
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}

    # Happy path: fm_ok matches the newest allocation line (ignoring freed/ERROR lines)
    # and clears both earlier transient refusals.
    out = subprocess.run(
        ["sh", "-c", script], capture_output=True, text=True, env=env,
        stdin=subprocess.DEVNULL, timeout=10, check=False,
    ).stdout
    assert "multicast group 12 is allocated" in out
    assert "freed MLID" not in out
    assert "failed to get MLID" not in out
    assert reporter_k8s.parse_fabric_output(out) == (True, None)

    # Failure path (L2): if journalctl fails, __fabric_journal_ok__ is absent
    # and parse_fabric_output raises RuntimeError instead of reporting healthy.
    fail_out = subprocess.run(
        ["sh", "-c", script], capture_output=True, text=True,
        env={**env, "FAKE_JOURNAL_FAIL": "1"},
        stdin=subprocess.DEVNULL, timeout=10, check=False,
    ).stdout
    assert "__fabric_journal_ok__" not in fail_out
    with pytest.raises(RuntimeError, match="^no fabric reading$"):
        reporter_k8s.parse_fabric_output(fail_out)


def test_parse_fabric_output_names_each_bad_gpu(reporter_k8s):
    rows = ["Completed, Success, Healthy", "Completed, Failure, Healthy",
            "Completed, Success, Unhealthy", "Completed, Failure, Healthy"]
    ok, error = reporter_k8s.parse_fabric_output(fabric_output(10, rows))
    assert ok is False
    assert error == ("GPU 1,3 fabric status Failure; GPU 2 fabric health "
                     "Unhealthy")


def test_fabric_health_detail_fails_the_gpu(reporter_k8s):
    # NVIDIA's health validation treats each of these as critical.
    rows = ["Completed, Success, Healthy, Full, N/A, N/A, False",
            "Completed, Success, Healthy, Degraded, N/A, N/A, False",
            "Completed, Success, Healthy, N/A, True, N/A, False",
            "Completed, Success, Healthy, N/A, N/A, True, False",
            "Completed, Success, Healthy, N/A, N/A, N/A, True"]
    ok, error = reporter_k8s.parse_fabric_output(fabric_output(10, rows))
    assert ok is False
    assert error == ("GPU 1 fabric bandwidth Degraded; GPU 2 fabric route "
                     "recovery in progress; GPU 3 fabric route unhealthy; "
                     "GPU 4 fabric access timeout recovery")


def test_an_inactive_nvlink_fails_the_gpu(reporter_k8s):
    # NVIDIA's health validation allows 0 inactive NVLinks by default; one
    # dead link breaks NCCL while single-GPU jobs pass.
    healthy = ["Completed, Success, Healthy"] * 3
    links = nvlink_status(3, inactive={(1, 4), (1, 9), (2, 0)})
    ok, error = reporter_k8s.parse_fabric_output(
        fabric_output(10, healthy, nvlinks=links))
    assert ok is False
    assert error == "GPU 1 2 of 18 NVLinks inactive; GPU 2 1 of 18 NVLinks inactive"


def test_a_sleeping_nvlink_is_not_a_fault(reporter_k8s):
    # nvidia-smi docs: an inactive link shows as Inactive; a link the NVLink
    # width control put to sleep shows as Sleep, which is intended.
    links = nvlink_status(1)
    links[1] = "\t Link 0: Sleep"
    links[2] = "\t Link 1: Inactive"
    ok, error = reporter_k8s.parse_fabric_output(fabric_output(
        10, ["Completed, Success, Healthy"], nvlinks=links))
    assert (ok, error) == (False, "GPU 0 1 of 18 NVLinks inactive")


def test_a_completed_fabric_with_no_status_is_not_a_fault(reporter_k8s):
    assert reporter_k8s.parse_fabric_output(fabric_output(
        10, ["Completed, N/A, Healthy"])) == (True, None)


def test_a_link_line_before_any_gpu_is_ignored(reporter_k8s):
    links = ["\t Link 0: <inactive>", *nvlink_status(1)]
    assert reporter_k8s.parse_fabric_output(fabric_output(
        10, ["Completed, Success, Healthy"], nvlinks=links)) == (True, None)


def test_fabric_output_without_the_nvlink_read_is_no_reading(reporter_k8s):
    text = fabric_output(10, ["Completed, Success, Healthy"]).replace(
        "nvlink ok\n", "")
    with pytest.raises(RuntimeError, match="^no fabric reading$"):
        reporter_k8s.parse_fabric_output(text)


def test_fabric_output_without_gpu_rows_is_no_reading(reporter_k8s):
    with pytest.raises(RuntimeError, match="^no fabric reading$"):
        reporter_k8s.parse_fabric_output("host_time 1796944500 +0000\n")
    with pytest.raises(RuntimeError, match="^no fabric reading$"):
        reporter_k8s.parse_fabric_output(
            "__fabric_journal_ok__\nnvlink ok\n0, Completed, Success, Healthy, N/A, N/A, N/A, False")
    # journalctl failed: the kernel check this detector depends on didn't run,
    # so healthy GPU rows are no reading.
    with pytest.raises(RuntimeError, match="^no fabric reading$"):
        reporter_k8s.parse_fabric_output(
            "host_time 1796944500 +0000\nnvlink ok\n0, Completed, Success, Healthy, N/A, N/A, N/A, False")


def test_parse_fabric_output_skips_other_lines(reporter_k8s):
    text = "\n".join([
        "host_time 1796944500 +0000",
        "__fabric_journal_ok__",
        "nvlink ok",
        "index, fabric.state, fabric.status, fabric.health.summary, "
        "fabric.health.bandwidth, fabric.health.route_recovery_in_progress, "
        "fabric.health.route_unhealthy, fabric.health.access_timeout_recovery",
        "0, Completed",
        "0, Completed, Success, Healthy, N/A, N/A, N/A, False",
        # A GPU outside any NVSwitch fabric.
        "1, N/A, N/A, N/A, N/A, N/A, N/A, N/A",
    ])
    assert reporter_k8s.parse_fabric_output(text) == (True, None)


def test_fabric_refusal_counts_for_exactly_an_hour(reporter_k8s):
    msg = FM_NOT_PRESENT.split("NVRM: ", 1)[1]
    lines = (
        f"940.000000 gpu-node-1 kernel: NVRM: {msg}\n"
        f"1000.000000 gpu-node-1 kernel: NVRM: {msg}"
    )
    healthy = ["Completed, Success, Healthy"]
    assert reporter_k8s.parse_fabric_output(
        fabric_output(4600, healthy, lines))[0] is False
    assert reporter_k8s.parse_fabric_output(
        fabric_output(4601, healthy, lines)) == (True, None)


def test_fabric_error_names_gpu_runs_of_three_or_more(reporter_k8s):
    bad, good = "In Progress, N/A, N/A", "Completed, Success, Healthy"
    assert reporter_k8s.parse_fabric_output(
        fabric_output(10, [good, bad, bad, good]))[1] == (
        "GPU 1,2 fabric state In Progress")
    assert reporter_k8s.parse_fabric_output(
        fabric_output(10, [bad, bad, bad, good]))[1] == (
        "GPU 0-2 fabric state In Progress")


def test_read_fabric_runs_the_script_in_the_plugin_container(reporter_k8s,
                                                              monkeypatch):
    calls = []

    def fake_kubectl(*args, timeout=10):
        calls.append(args)
        return FABRIC_HEALTHY

    monkeypatch.setattr(reporter_k8s, "kubectl", fake_kubectl)
    assert reporter_k8s.read_fabric("pod-1") == (True, None)
    assert calls == [("exec", "-n", "gpu-operator", "pod-1", "-c",
                      "nvidia-device-plugin", "--", "sh", "-c",
                      reporter_k8s.FABRIC_SCRIPT)]


def test_main_starts_every_nodes_execs_before_the_node_loop(
        reporter_k8s, monkeypatch, tmp_path):
    started = []
    monkeypatch.setattr(reporter_k8s, "start_pod_reads",
                        lambda pod, since=None: started.append(pod) or {})
    seen = {}

    def fake_process_node(node, pod_ip, state, now, plugin_pod=None,
                          reads=None):
        seen[node["metadata"]["name"]] = list(started)
        return {"hostname": node["metadata"]["name"],
                "reporter_status": "ok"}

    monkeypatch.setattr(reporter_k8s, "REPORT_URL", "http://dummy")
    monkeypatch.setattr(reporter_k8s, "DISK_STATE_FILE",
                        str(tmp_path / "state.json"))
    monkeypatch.setattr(reporter_k8s, "get_nodes", lambda: [
        make_node("inf-4x8h100-1"), make_node("inf-4x8h100-2")])
    monkeypatch.setattr(reporter_k8s, "get_pod_ips", lambda: {})
    monkeypatch.setattr(reporter_k8s, "get_plugin_pods", lambda: {
        "inf-4x8h100-1": "pod-1", "inf-4x8h100-2": "pod-2"})
    monkeypatch.setattr(reporter_k8s, "list_running_pods", lambda: (_ for _ in ()).throw(RuntimeError("skip")))
    monkeypatch.setattr(reporter_k8s, "process_node", fake_process_node)
    monkeypatch.setattr(reporter_k8s, "report", lambda payload: None)
    reporter_k8s.main()
    assert seen["inf-4x8h100-1"] == ["pod-1", "pod-2"]


def test_journal_read_starts_with_the_other_pod_reads(reporter_k8s,
                                                      monkeypatch):
    calls = []

    def fake_kubectl(*args, timeout=10):
        calls.append(args)
        return ""

    monkeypatch.setattr(reporter_k8s, "kubectl", fake_kubectl)
    # Also on the first run: that read places the cursor.
    for cursor in (None, "s=abc"):
        calls.clear()
        reads = reporter_k8s.start_pod_reads("pod-1", cursor)
        assert set(reads) == {"smi", "network", "fabric", "journal"}
        for future in reads.values():
            try:
                future.result()
            except Exception:
                pass
        assert any("journalctl" in args for args in calls)


def test_parse_dcgm_metrics_missing_utilization_is_null(reporter_k8s):
    # DCGM emits no GPU_UTIL series for MIG GPUs; 0 would read as idle.
    no_util = "".join(line + "\n" for line in DCGM_FIXTURE.splitlines()
                      if not line.startswith("DCGM_FI_DEV_GPU_UTIL"))
    gpu = reporter_k8s.parse_metrics(no_util)["inf-4x8h100-1"][0]
    assert gpu["gpu_util"] is None


def _pods_by_label(listing):
    """fake kubectl for `get pods -l <label>`: listing maps label -> output."""
    def fake_kubectl(*args, timeout=10):
        label = args[args.index("-l") + 1]
        # The node mapping must come from the pod names.
        assert "{.metadata.name} {.spec.nodeName}" in args[-1]
        result = listing[label]
        if isinstance(result, Exception):
            raise result
        return result
    return fake_kubectl


def test_plugin_pods_fall_back_to_the_driver_reader(reporter_k8s, monkeypatch):
    # A HAMi node has no operator device-plugin pod; the operator's pod wins
    # wherever both exist.
    monkeypatch.setattr(reporter_k8s, "kubectl", _pods_by_label({
        reporter_k8s.PLUGIN_LABEL: "plugin-a node-a\n",
        reporter_k8s.READER_LABEL: "reader-b node-b\nreader-a node-a\n",
    }))
    assert reporter_k8s.get_plugin_pods() == {
        "node-a": "plugin-a", "node-b": "reader-b"}


def test_driver_reader_listing_failure_keeps_plugin_pods(reporter_k8s,
                                                          monkeypatch, capsys):
    monkeypatch.setattr(reporter_k8s, "kubectl", _pods_by_label({
        reporter_k8s.PLUGIN_LABEL: "plugin-a node-a\n",
        reporter_k8s.READER_LABEL: RuntimeError("forbidden"),
    }))
    assert reporter_k8s.get_plugin_pods() == {"node-a": "plugin-a"}
    assert (capsys.readouterr().err
            == "ERROR: failed to list driver-reader pods: forbidden\n")


def test_driver_reader_label_comes_from_the_environment(monkeypatch):
    from conftest import load_module

    monkeypatch.setenv("DRIVER_READER_LABEL", "app=my-reader")
    module = load_module("gpu_reporter_k8s_env", "gpu-reporter-k8s.py")
    assert module.READER_LABEL == "app=my-reader"


def test_driver_reader_daemonset_matches_what_the_reporter_execs(reporter_k8s):
    # The reporter finds the pod by READER_LABEL in DCGM_NS and execs into
    # PLUGIN_CONTAINER, so the manifest must use the same three values.
    text = (Path(reporter_k8s.__file__).parent
            / "gpu-driver-reader-daemonset.yaml").read_text()
    key, value = reporter_k8s.READER_LABEL.split("=")
    assert f"{key}: {value}" in text
    assert f"namespace: {reporter_k8s.DCGM_NS}" in text
    assert f"name: {reporter_k8s.PLUGIN_CONTAINER}" in text
    # Only where the operator's plugin is off, and through our quarantine.
    assert 'nvidia.com/gpu.deploy.device-plugin: "false"' in text
    assert "key: vllm.ci/quarantine" in text
    assert "mountPath: /host" in text


def test_parse_hami_allocated_devices_parses_multi_gpu_and_multi_container(reporter_k8s):
    # Two containers separated by ';', second container has two GPUs separated by ':'
    anno = (
        "GPU-aaa,NVIDIA,40000,0:;"
        "GPU-bbb,NVIDIA,90000,50:GPU-ccc,NVIDIA,0,100:;"
        "malformed-entry:;GPU-ddd,NVIDIA,-5,0:;"
    )
    assert reporter_k8s.parse_hami_allocated_devices(anno) == [
        {"uuid": "GPU-aaa", "mem_mb": 40000, "cores": 0},
        {"uuid": "GPU-bbb", "mem_mb": 90000, "cores": 50},
        {"uuid": "GPU-ccc", "mem_mb": 0, "cores": 100},
    ]
    assert reporter_k8s.parse_hami_allocated_devices(None) == []
    assert reporter_k8s.parse_hami_allocated_devices("") == []


def test_parse_hami_vgpu_memory_prefers_modern_over_legacy_and_sums_containers(reporter_k8s):
    metrics = "\n".join([
        # Modern metric with two containers in the same pod on GPU-aaa
        'hami_vgpu_memory_used_bytes{namespace="buildkite-b200-jobs",pod="bk-1",container="c0",vdevice_index="0",device_uuid="GPU-aaa"} 104857600',
        'hami_vgpu_memory_used_bytes{namespace="buildkite-b200-jobs",pod="bk-1",container="c1",vdevice_index="0",device_uuid="GPU-aaa"} 52428800',
        # Legacy alias for the same pod+GPU must NOT double-count
        'vGPU_device_memory_usage_in_bytes{podnamespace="buildkite-b200-jobs",podname="bk-1",ctrname="c0",vdeviceid="0",deviceuuid="GPU-aaa"} 104857600',
        # Legacy-only metric for another pod still works
        'vGPU_device_memory_usage_in_bytes{podnamespace="buildkite-b200-jobs",podname="bk-2",ctrname="c0",vdeviceid="0",deviceuuid="GPU-bbb"} 209715200',
    ])
    parsed = reporter_k8s.parse_hami_vgpu_memory(metrics)
    assert parsed == {
        ("buildkite-b200-jobs", "bk-1", "GPU-aaa"): 150.0,
        ("buildkite-b200-jobs", "bk-2", "GPU-bbb"): 200.0,
    }


def test_parse_dcgm_pod_memory_extracts_labeled_rows_only(reporter_k8s):
    dcgm = "\n".join([
        'DCGM_FI_DEV_FB_USED{gpu="0",UUID="GPU-aaa",Hostname="node-1",namespace="buildkite-h100-jobs",pod="bk-pod-0"} 3406',
        'DCGM_FI_DEV_FB_USED{gpu="1",UUID="GPU-bbb",Hostname="node-1",namespace="",pod=""} 0',
        'DCGM_FI_DEV_GPU_UTIL{gpu="0",UUID="GPU-aaa",Hostname="node-1",namespace="buildkite-h100-jobs",pod="bk-pod-0"} 80',
    ])
    assert reporter_k8s.parse_dcgm_pod_memory(dcgm) == {
        ("node-1", 0): ("buildkite-h100-jobs", "bk-pod-0", 3406.0),
    }


def test_classify_pod_identity_allowlists_public_and_anonymizes_others(reporter_k8s):
    public_pod = {
        "metadata": {
            "name": "buildkite-01a2-abc",
            "namespace": "buildkite-b200-jobs",
            "labels": {
                "buildkite.com/job-uuid": "01a2-uuid",
                "tag.buildkite.com/queue": "b200-k8s-hami",
            },
            "annotations": {
                "buildkite.com/pipeline-slug": "vllm-omni",
                "buildkite.com/build-url": "https://buildkite.com/vllm/vllm-omni/builds/22271",
                "buildkite.com/job-url": "https://buildkite.com/vllm/vllm-omni/builds/22271#01a2-uuid",
            },
        }
    }
    assert reporter_k8s.classify_pod_identity(public_pod) == {
        "allocation_key": "01a2-uuid",
        "kind": "public",
        "pod_name": "buildkite-01a2-abc",
        "pipeline": "vllm-omni",
        "build_number": 22271,
        "job_uuid": "01a2-uuid",
        "job_url": "https://buildkite.com/vllm/vllm-omni/builds/22271#01a2-uuid",
        "queue": "b200-k8s-hami",
    }

    # Non-allowlisted pipeline or mismatched URL must anonymize
    private_pod = {
        "metadata": {
            "name": "buildkite-priv-xyz",
            "namespace": "buildkite-jobs",
            "labels": {"buildkite.com/job-uuid": "priv-uuid"},
            "annotations": {
                "buildkite.com/pipeline-slug": "private-pipeline",
                "buildkite.com/job-url": "https://buildkite.com/vllm/private-pipeline/builds/88#priv-uuid",
            },
        }
    }
    anon = reporter_k8s.classify_pod_identity(private_pod)
    assert anon["kind"] == "other"
    assert anon["allocation_key"].startswith("other:")
    assert anon["pod_name"] is None
    assert anon["pipeline"] is None
    assert anon["job_url"] is None


def test_build_gpu_allocations_combines_hami_and_unshared_dcgm_pods(reporter_k8s):
    gpus = [
        {"index": 0, "uuid": "GPU-aaa", "mem_total_mb": 184320.0},
        {"index": 1, "uuid": "GPU-bbb", "mem_total_mb": 184320.0},
        {"index": 2, "uuid": "GPU-ccc", "mem_total_mb": 184320.0},
    ]
    pods = [
        # HAMi 2-GPU public job (40000 MiB/GPU) on GPU 0 and GPU 1
        {
            "metadata": {
                "name": "buildkite-job1-x",
                "namespace": "buildkite-b200-jobs",
                "labels": {
                    "buildkite.com/job-uuid": "job-1",
                    "tag.buildkite.com/queue": "b200-k8s-hami",
                },
                "annotations": {
                    "buildkite.com/pipeline-slug": "ci",
                    "buildkite.com/job-url": "https://buildkite.com/vllm/ci/builds/109990#job-1",
                    "hami.io/vgpu-devices-allocated": "GPU-aaa,NVIDIA,40000,0:GPU-bbb,NVIDIA,40000,0:;",
                },
            }
        },
        # HAMi whole-GPU quarantine check (cores=100, non-Buildkite) on GPU 1
        {
            "metadata": {
                "name": "quarantine-check-1",
                "namespace": "vllm-quarantine-verify",
                "annotations": {
                    "hami.io/vgpu-devices-allocated": "GPU-bbb,NVIDIA,0,100:;",
                },
            }
        },
        # Ordinary K8s public job on GPU 2 (no HAMi annotation, mapped via DCGM)
        {
            "metadata": {
                "name": "buildkite-job2-y",
                "namespace": "buildkite-b200-jobs",
                "labels": {
                    "buildkite.com/job-uuid": "job-2",
                    "tag.buildkite.com/queue": "b200-k8s",
                },
                "annotations": {
                    "buildkite.com/pipeline-slug": "ci",
                    "buildkite.com/job-url": "https://buildkite.com/vllm/ci/builds/109991#job-2",
                },
            }
        },
    ]
    dcgm_pod_mem = {("node-1", 2): ("buildkite-b200-jobs", "buildkite-job2-y", 51200.0)}
    hami_pod_mem = {("buildkite-b200-jobs", "buildkite-job1-x", "GPU-aaa"): 12345.0}

    allocs = reporter_k8s.build_gpu_allocations(
        "node-1", gpus, pods, dcgm_pod_mem, hami_pod_mem
    )
    assert len(allocs[0]) == 1
    assert allocs[0][0]["allocation_key"] == "job-1"
    assert allocs[0][0]["mem_quota_mb"] == 40000.0
    assert allocs[0][0]["mem_used_mb"] == 12345.0

    # GPU 1 has whole-GPU quarantine pod (184320) + job-1 (40000, 0.0 live because monitor succeeded)
    assert [a["kind"] for a in allocs[1]] == ["other", "public"]
    assert allocs[1][0]["mem_quota_mb"] == 184320.0
    assert allocs[1][1]["mem_used_mb"] == 0.0

    # GPU 2 mapped via DCGM
    assert len(allocs[2]) == 1
    assert allocs[2][0]["allocation_key"] == "job-2"
    assert allocs[2][0]["mem_quota_mb"] == 184320.0
    assert allocs[2][0]["mem_used_mb"] == 51200.0

    # When HAMi monitor scrape failed (None), HAMi live memory stays None
    allocs_no_mon = reporter_k8s.build_gpu_allocations(
        "node-1", gpus, pods, dcgm_pod_mem, hami_pod_mem=None
    )
    assert allocs_no_mon[0][0]["mem_used_mb"] is None

    # Positive HAMi memory quota must be preserved even when cores == 100
    limited_mem_full_core_pod = [
        {
            "metadata": {
                "name": "buildkite-job3-z",
                "namespace": "buildkite-jobs",
                "labels": {"buildkite.com/job-uuid": "job-3"},
                "annotations": {
                    "hami.io/vgpu-devices-allocated": "GPU-aaa,NVIDIA,10000,100:;",
                    "buildkite.com/pipeline-slug": "ci",
                    "buildkite.com/job-url": "https://buildkite.com/vllm/ci/builds/109992#job-3",
                },
            }
        }
    ]
    allocs_mem_cap = reporter_k8s.build_gpu_allocations(
        "node-1",
        gpus,
        limited_mem_full_core_pod,
        dcgm_pod_mem={},
        hami_pod_mem={("buildkite-jobs", "buildkite-job3-z", "GPU-aaa"): 9500.0},
    )
    assert allocs_mem_cap[0][0]["mem_quota_mb"] == 10000.0
    assert allocs_mem_cap[0][0]["mem_used_mb"] == 9500.0


def test_scrape_hami_monitor_returns_none_on_network_error(reporter_k8s, monkeypatch):
    def boom(*_args, **_kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(reporter_k8s.urllib.request, "urlopen", boom)
    assert reporter_k8s.scrape_hami_monitor("10.0.0.5") is None


def test_rbac_grants_cluster_pod_list_without_cluster_exec(reporter_k8s):
    text = (Path(reporter_k8s.__file__).parent
            / "gpu-reporter-k8s-rbac.yaml").read_text()
    cluster_role = text.split("kind: ClusterRole", 1)[1].split("---", 1)[0]
    assert '"nodes", "pods"' in cluster_role
    assert "pods/exec" not in cluster_role
