"""Tests for the bare-metal reporter (gpu-reporter.py).

Covers the pure /proc parsers, the mount role map, the NFS-hang timeout
path, and the ingestion-contract payload shape on the nvidia-smi failure
path.
"""

import shutil
import subprocess
import time

import pytest

HOST_KEYS = {
    "cpu_util", "cpu_count", "ram_used_bytes",
    "ram_total_bytes", "ram_available_bytes", "disks",
}
DISK_KEYS = {
    "mount_point", "device", "fstype", "role",
    "used_bytes", "total_bytes", "error",
}

PROC_MOUNTS_FIXTURE = "\n".join([
    "proc /proc proc rw,nosuid,nodev,noexec,relatime 0 0",
    "sysfs /sys sysfs rw,nosuid,nodev,noexec,relatime 0 0",
    "cgroup2 /sys/fs/cgroup cgroup2 rw,nosuid,nodev,noexec,relatime 0 0",
    "devpts /dev/pts devpts rw,nosuid,noexec,relatime 0 0",
    "/dev/md0 / ext4 rw,relatime 0 0",
    "tmpfs /run tmpfs rw,nosuid,nodev 0 0",
    "tmpfs /run/lock tmpfs rw,nosuid,nodev,noexec 0 0",
    "tmpfs /dev/shm tmpfs rw,nosuid,nodev 0 0",
    "/dev/sda1 /raid0 xfs rw,relatime 0 0",
    "overlay /var/lib/docker/overlay2/abc overlay rw 0 0",
    "192.168.1.10:/export /mnt/vllm-ci nfs4 rw,relatime 0 0",
    "efivarfs /sys/firmware/efi/efivars efivarfs rw 0 0",
    "securityfs /sys/kernel/security securityfs rw 0 0",
    "tracefs /sys/kernel/tracing tracefs rw 0 0",
    "/dev/sdb15 /boot/efi vfat rw,relatime 0 0",
])


def test_parse_cpu_stat_aggregate_line(reporter):
    # user=1000 nice=0 system=500 idle=8000 iowait=1000 -> idle_all=9000
    text = "cpu  1000 0 500 8000 1000 0 0 0 0 0\ncpu0 500 0 250 4000 500 0 0 0 0 0\n"
    assert reporter.parse_cpu_stat(text) == (9000, 10500)


def test_cpu_util_delta_math(reporter):
    # delta: idle 1200 of total 1500 -> 20% busy
    idle1, total1 = reporter.parse_cpu_stat("cpu  1000 0 500 8000 1000 0 0 0\n")
    idle2, total2 = reporter.parse_cpu_stat("cpu  1200 0 600 9000 1200 0 0 0\n")
    util = round(100.0 * (1 - (idle2 - idle1) / (total2 - total1)), 2)
    assert util == 20.0


def test_parse_cpu_stat_missing_line(reporter):
    import pytest

    with pytest.raises(ValueError):
        reporter.parse_cpu_stat("cpu0 1 2 3 4 5 0 0 0\n")


def test_parse_meminfo(reporter):
    mem = reporter.parse_meminfo(
        "MemTotal:       16384 kB\nMemFree: 100 kB\nMemAvailable:    4096 kB\n"
    )
    assert mem == {"total": 16384 * 1024, "available": 4096 * 1024}


def test_parse_meminfo_missing_fields(reporter):
    import pytest

    with pytest.raises(ValueError):
        reporter.parse_meminfo("MemTotal: 16384 kB\n")


def test_parse_proc_mounts_filters_kernel_filesystems(reporter):
    parsed = reporter.parse_proc_mounts(PROC_MOUNTS_FIXTURE)
    kept = {m["mount"]: m for m in parsed}
    # kernel API filesystems, overlays and scratch tmpfs are skipped;
    # job-data tmpfs (/dev/shm) is kept
    assert set(kept) == {"/", "/dev/shm", "/raid0", "/mnt/vllm-ci", "/boot/efi"}
    assert kept["/"] == {"device": "/dev/md0", "mount": "/", "fstype": "ext4"}
    assert kept["/mnt/vllm-ci"]["fstype"] == "nfs4"


def test_rpc_pipefs_and_zero_capacity_mounts_are_skipped(reporter, monkeypatch):
    # Live failure: h200-ci-1's /run/rpc_pipefs stats to total_bytes 0, and
    # the ingestion contract requires total >= 1 — the whole report was
    # rejected (HTTP 400) until these mounts are dropped.
    mounts = "sunrpc /run/rpc_pipefs rpc_pipefs rw,relatime 0 0\n" \
             "/dev/md0 / ext4 rw,relatime 0 0\n"
    assert [m["mount"] for m in reporter.parse_proc_mounts(mounts)] == ["/"]

    # Defense in depth: even a mount that slips the fstype filter is dropped
    # when its capacity stats to zero.
    monkeypatch.setattr(reporter, "PROC_MOUNTS", "/dev/null")
    monkeypatch.setattr(reporter, "PROC_MEMINFO", "/dev/null")
    monkeypatch.setattr(reporter, "parse_meminfo",
                        lambda text: {"total": 16, "available": 8})
    monkeypatch.setattr(reporter, "cpu_util_percent", lambda: 1.0)
    monkeypatch.setattr(reporter, "parse_proc_mounts",
                        lambda text: [{"device": "x", "mount": "/zero",
                                       "fstype": "ext4"},
                                      {"device": "y", "mount": "/real",
                                       "fstype": "ext4"}])
    def fake_stat(mount, timeout=5):
        if mount == "/zero":
            return {"used_bytes": 0, "total_bytes": 0, "error": None}
        return {"used_bytes": 1, "total_bytes": 10, "error": None}
    monkeypatch.setattr(reporter, "stat_mount", fake_stat)
    host = reporter.collect_host_metrics()
    assert [d["mount_point"] for d in host["disks"]] == ["/real"]


def test_h200_mount_role_map(reporter):
    assert reporter.classify_mount("/") == "system"
    assert reporter.classify_mount("/dev/shm") == "workspace"
    assert reporter.classify_mount("/mnt/local") == "workspace"
    assert reporter.classify_mount("/raid0") == "images"
    assert reporter.classify_mount("/mnt/vllm-ci") == "data"
    assert reporter.classify_mount("/boot/efi") == "other"
    assert reporter.classify_mount("/anything-else") == "other"


def test_stat_mount_success_shape(reporter):
    entry = {"mount_point": "/", "device": "/dev/md0", "fstype": "ext4",
             "role": reporter.classify_mount("/"),
             **reporter.stat_mount("/", timeout=5)}
    assert set(entry) == DISK_KEYS
    assert entry["error"] is None
    assert entry["total_bytes"] > 0
    assert entry["used_bytes"] >= 0


def test_stat_mount_nfs_hang_times_out(reporter, monkeypatch):
    # A hung NFS stat must degrade to an error entry, not block the report.
    def hang(path):
        time.sleep(30)

    monkeypatch.setattr(shutil, "disk_usage", hang)
    start = time.time()
    result = reporter.stat_mount("/mnt/vllm-ci", timeout=0.5)
    elapsed = time.time() - start
    assert elapsed < 5
    assert result["used_bytes"] is None
    assert result["total_bytes"] is None
    assert "timed out" in result["error"]


def test_stat_mount_oserror(reporter):
    result = reporter.stat_mount("/nonexistent-path-xyz", timeout=5)
    assert result["used_bytes"] is None
    assert result["total_bytes"] is None
    assert result["error"]


def test_nvidia_smi_failure_posts_degraded_payload(reporter, monkeypatch):
    # The contract: on nvidia-smi failure the reporter still POSTs, with
    # gpus=[], reporter_status="degraded" and a non-null last_error.
    calls = {}

    def fake_report(gpus, host, status, last_error, faults=None):
        calls.update(gpus=gpus, host=host, status=status, last_error=last_error,
                     faults=faults)

    def boom():
        raise RuntimeError("nvidia-smi failed: not found")

    monkeypatch.setattr(reporter, "REPORT_URL", "http://dummy")
    monkeypatch.setattr(reporter, "report", fake_report)
    monkeypatch.setattr(reporter, "query_gpus", boom)
    monkeypatch.setattr(reporter, "query_xids", lambda path: ([], None))
    monkeypatch.setattr(reporter, "find_root_owned_slots", lambda: [])
    monkeypatch.setattr(reporter, "check_docker",
                        lambda: (False, "the docker0 bridge is missing"))
    monkeypatch.setattr(reporter, "NETWORK_PROBES", ())
    monkeypatch.setattr(reporter, "collect_host_metrics", lambda: {
        "cpu_util": 1.0, "cpu_count": 8, "ram_used_bytes": 1,
        "ram_total_bytes": 2, "ram_available_bytes": 1, "disks": [],
    })

    reporter.main()

    assert calls["status"] == "degraded"
    assert calls["last_error"] == "nvidia-smi failed: not found"
    assert calls["gpus"] == []
    assert set(calls["host"]) == HOST_KEYS
    # DCGM (MIG utilization and the slice count) is skipped once nvidia-smi
    # has failed; Xids still flow.
    # The failed query is a hang, sent as an explicit failing value.
    assert calls["faults"] == {
        "xids": [], "mig_slices": None, "root_owned_slots": [],
        "gpu_query_hung": True, "gpu_query_error": "nvidia-smi failed: not found",
        "docker_ok": False, "docker_error": "the docker0 bridge is missing",
        "fabric_ok": None, "fabric_error": None,
        "network_probes": [],
    }


def test_report_payload_top_level_keys(reporter, monkeypatch):
    # Bare metal omits node_conditions; exactly these five keys.
    sent = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"gpus": 0}'

    def fake_urlopen(req, timeout):
        import json

        sent.update(json.loads(req.data))
        return FakeResponse()

    monkeypatch.setattr(reporter.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(reporter, "REPORT_URL", "http://dummy")
    reporter.report([], {"cpu_util": 0, "cpu_count": 1, "ram_used_bytes": 0,
                         "ram_total_bytes": 0, "ram_available_bytes": 0,
                         "disks": []}, "ok", None)
    assert set(sent) == {"hostname", "gpus", "host", "reporter_status",
                         "last_error"}
    assert sent["reporter_status"] == "ok"
    assert sent["last_error"] is None


# --- hardware-fault readings -------------------------------------------------

# Captured from a MIG-mode H200 host: remap is [N/A], ECC reads 0.
FAULT_QUERY_MIG = "\n".join(
    f"{i}, None, [N/A], 0" for i in range(8)
)
FAULT_QUERY_MIXED = "\n".join([
    "0, None, No, 0",
    "1, GPU Reset, Yes, 12",
    "2, [Not Supported], [Not Supported], [Not Supported]",
    "3, Node Reboot, 1, [N/A]",
])

def journal_line(message, usec, cursor):
    import json

    return json.dumps({
        "MESSAGE": message,
        "__REALTIME_TIMESTAMP": str(usec),
        "__CURSOR": cursor,
    })


JOURNAL_FIXTURE = "\n".join([
    journal_line("usb 1-1: new high-speed USB device", 1_760_000_000_000_000, "c1"),
    journal_line("NVRM: Xid (PCI:0000:7f:00): 43, pid=3696418, name=VLLM::EngineCor, "
                 "channel 0x09000046", 1_760_000_001_500_000, "c2"),
    journal_line("NVRM: Xid (PCI:0003:00:01): 79, GPU has fallen off the bus.",
                 1_760_000_002_000_000, "c3"),
    journal_line("NVRM: Xid (PCI:0000:3b:00): 48", 1_760_000_003_000_000, "c4"),
    "not json at all",
    journal_line("eth0: link up", 1_760_000_004_000_000, "c5"),
])


def test_parse_fault_query_mig_remap_is_null_not_false(reporter):
    faults = reporter.parse_fault_query(FAULT_QUERY_MIG)
    assert sorted(faults) == list(range(8))
    assert faults[3] == {
        "recovery_action": "None",
        "remapped_rows_failure": None,
        "ecc_uncorrected": 0,
    }


def test_parse_fault_query_values_and_unreadable_cells(reporter):
    faults = reporter.parse_fault_query(FAULT_QUERY_MIXED)
    assert faults[0] == {"recovery_action": "None", "remapped_rows_failure": False,
                         "ecc_uncorrected": 0}
    assert faults[1] == {"recovery_action": "GPU Reset", "remapped_rows_failure": True,
                         "ecc_uncorrected": 12}
    assert faults[2] == {"recovery_action": None, "remapped_rows_failure": None,
                         "ecc_uncorrected": None}
    assert faults[3]["remapped_rows_failure"] is True
    assert faults[3]["ecc_uncorrected"] is None


def test_fault_query_keeps_the_short_timeout(reporter, monkeypatch):
    timeouts = []

    def fake_run(cmd, **kwargs):
        timeouts.append(kwargs["timeout"])
        return subprocess.CompletedProcess(cmd, 0, "0, None, no, 0\n", "")

    monkeypatch.setattr(reporter.subprocess, "run", fake_run)
    assert reporter.query_fault_fields() == {
        0: {"recovery_action": "None", "remapped_rows_failure": False,
            "ecc_uncorrected": 0}}
    assert timeouts == [5]


def test_parse_xid_events(reporter):
    xids, last_cursor = reporter.parse_xid_events(JOURNAL_FIXTURE)
    assert last_cursor == "c5"
    assert xids == [
        {"bus_id": "0000:7f:00", "xid": 43,
         "at": "2025-10-09T08:53:21.500000+00:00",
         "message": "pid=3696418, name=VLLM::EngineCor, channel 0x09000046"},
        {"bus_id": "0003:00:01", "xid": 79,
         "at": "2025-10-09T08:53:22.000000+00:00",
         "message": "GPU has fallen off the bus."},
        {"bus_id": "0000:3b:00", "xid": 48,
         "at": "2025-10-09T08:53:23.000000+00:00", "message": ""},
    ]


def test_parse_xid_events_caps_and_keeps_the_rest_for_next_read(reporter, monkeypatch):
    monkeypatch.setattr(reporter, "MAX_XIDS_PER_REPORT", 2)
    xids, last_cursor = reporter.parse_xid_events(JOURNAL_FIXTURE)
    assert [x["xid"] for x in xids] == [43, 79]
    # Cursor stops before the third Xid, so --after-cursor resumes at it.
    assert last_cursor == "c3"


def fake_journalctl(monkeypatch, reporter, stdout="", returncode=0):
    calls = []

    class Result:
        pass

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        result = Result()
        result.stdout, result.stderr, result.returncode = stdout, "boom", returncode
        return result

    monkeypatch.setattr(reporter.subprocess, "run", fake_run)
    return calls


def test_first_run_reads_only_from_now(reporter, monkeypatch, tmp_path):
    calls = fake_journalctl(monkeypatch, reporter, stdout=JOURNAL_FIXTURE)
    xids, cursor = reporter.query_xids(str(tmp_path / "journal.cursor"))
    assert xids == []  # history is never replayed
    assert cursor == "c5"
    assert calls[0][-2:] == ["-n", "1"]


def test_later_run_resumes_after_saved_cursor(reporter, monkeypatch, tmp_path):
    path = tmp_path / "state" / "journal.cursor"
    reporter.write_cursor("c1", str(path))
    assert reporter.read_cursor(str(path)) == "c1"
    calls = fake_journalctl(monkeypatch, reporter, stdout=JOURNAL_FIXTURE)
    xids, cursor = reporter.query_xids(str(path))
    assert calls[0][-3:] == ["--after-cursor=c1", "-n", "+10000"]
    assert len(xids) == 3
    assert cursor == "c5"


def test_no_new_log_lines_leaves_nothing_to_save(reporter, monkeypatch, tmp_path):
    path = tmp_path / "journal.cursor"
    reporter.write_cursor("c9", str(path))
    fake_journalctl(monkeypatch, reporter, stdout="")
    assert reporter.query_xids(str(path)) == ([], None)


def test_journalctl_failure_raises_and_leaves_cursor(reporter, monkeypatch, tmp_path):
    import pytest

    path = tmp_path / "journal.cursor"
    reporter.write_cursor("c1", str(path))
    fake_journalctl(monkeypatch, reporter, returncode=1)
    with pytest.raises(RuntimeError):
        reporter.query_xids(str(path))
    assert reporter.read_cursor(str(path)) == "c1"


def test_find_root_owned_slots(reporter, tmp_path):
    import os
    import pathlib

    builds = tmp_path / "builds"
    pattern = str(builds / "*" / "vllm" / "ci")

    def slot(name, *paths, mode=0o755):
        """A checkout with directories (each holding a file) at `paths`."""
        ci = builds / name / "vllm" / "ci"
        ci.mkdir(parents=True)
        for rel in paths:
            d = ci / rel
            d.mkdir(parents=True, exist_ok=True)
            (d / "f").write_text("x")
            # Every directory on the way down gets the mode.
            parts = pathlib.Path(rel).parts
            for i in range(len(parts)):
                os.chmod(ci.joinpath(*parts[: i + 1]), mode)
        return ci

    slot("clean")
    # The 2026-09-30 failure: a job left a root:root 0755 directory the
    # agent can't empty, so the next clone on that slot fails.
    stuck = slot("stuck", ".runtime-shard")
    # The recorders make theirs 0777 on purpose, all the way down, so the
    # agent deletes them fine (seen on every H200 slot, 2026-10-18).
    slot("recorders", ".kernrec", ".fnrec/run-1", mode=0o777)
    deep = slot("deep", ".fnrec", mode=0o777)
    (deep / ".fnrec" / "sub").mkdir()
    (deep / ".fnrec" / "sub" / "f").write_text("x")
    os.chmod(deep / ".fnrec" / "sub", 0o755)
    # An empty directory or a root-owned file goes with its parent.
    empty = builds / "empty" / "vllm" / "ci"
    (empty / ".cache").mkdir(parents=True)
    os.chmod(empty / ".cache", 0o755)
    (empty / "root-file").write_text("x")

    # A symlink is deleted on its own, whatever it points at.
    outside = tmp_path / "outside"
    (outside / "d").mkdir(parents=True)
    (outside / "d" / "f").write_text("x")
    os.chmod(outside / "d", 0o755)
    linked = builds / "linked" / "vllm" / "ci"
    linked.mkdir(parents=True)
    (linked / "link").symlink_to(outside / "d")

    # Writable but not searchable: the agent can't reach what's inside.
    no_search = slot("no-search", ".cache", mode=0o766)
    # Writable and searchable but not readable: rm -rf can't list it.
    no_read = slot("no-read", ".cache", mode=0o733)
    # Sticky: only an entry's owner may delete it, and root owns these.
    sticky = slot("sticky", ".tmp", mode=0o1777)

    # The test user stands in for root.
    assert reporter.find_root_owned_slots((pattern,), root_uid=os.getuid()) == [
        str(deep), str(no_read), str(no_search), str(sticky), str(stuck)]
    assert reporter.find_root_owned_slots((pattern,), root_uid=os.getuid() + 1) == []
    assert reporter.find_root_owned_slots((str(tmp_path / "nope" / "*"),)) == []


def test_root_owned_means_uid_0(reporter):
    import inspect

    # The default the production caller relies on: root is uid 0.
    assert inspect.signature(
        reporter.find_root_owned_slots).parameters["root_uid"].default == 0


@pytest.fixture(autouse=True)
def _isolated_unit_paths(reporter, monkeypatch, tmp_path):
    """Never read the real host's unit files: a test that does not install
    a fake unit must see no systemd override."""
    monkeypatch.setattr(reporter, "AGENT_UNIT_PATHS",
                        (str(tmp_path / "no-unit"),))
    monkeypatch.setattr(reporter, "AGENT_UNIT_DROPIN_DIRS",
                        (str(tmp_path / "no-dropins"),))


def test_the_configured_build_path_is_scanned(reporter, tmp_path, monkeypatch):
    """The build-path from the agent config is scanned, even when no
    fallback glob would match it."""
    import os

    # Pinned so discovery reads the real config in production.
    assert reporter.AGENT_CONFIG == "/etc/buildkite-agent/buildkite-agent.cfg"

    builds = tmp_path / "novel-root" / "buildkite-agent" / "builds"
    stuck = builds / "agent-1" / "vllm" / "ci"
    (stuck / ".runtime-shard").mkdir(parents=True)
    (stuck / ".runtime-shard" / "f").write_text("x")
    deletable = builds / "agent-2" / "vllm" / "ci"
    (deletable / ".fnrec").mkdir(parents=True)
    (deletable / ".fnrec" / "f").write_text("x")
    os.chmod(deletable / ".fnrec", 0o777)
    config = tmp_path / "buildkite-agent.cfg"
    # Other settings (the file also holds the agent token) are ignored.
    config.write_text('name="agent-1"\nbuild-path="%s"\n' % builds)
    monkeypatch.setattr(reporter, "AGENT_CONFIG", str(config))

    # The test user stands in for root: the stuck slot is flagged, the
    # agent-deletable one is not.
    assert reporter.find_root_owned_slots(root_uid=os.getuid()) == [str(stuck)]
    # Standing in for the agent, everything here is owned by someone else,
    # so nothing is flagged.
    assert reporter.find_root_owned_slots(root_uid=os.getuid() + 1) == []


def test_an_unquoted_build_path_with_trailing_whitespace_is_parsed(
        reporter, tmp_path, monkeypatch):
    import os

    builds = tmp_path / "novel-root" / "buildkite-agent" / "builds"
    stuck = builds / "agent-1" / "vllm" / "ci"
    (stuck / ".runtime-shard").mkdir(parents=True)
    (stuck / ".runtime-shard" / "f").write_text("x")
    config = tmp_path / "buildkite-agent.cfg"
    config.write_text("build-path=%s \n" % builds)
    monkeypatch.setattr(reporter, "AGENT_CONFIG", str(config))

    assert reporter.find_root_owned_slots(root_uid=os.getuid()) == [str(stuck)]


def test_an_unreadable_agent_config_falls_back_to_the_known_globs(
        reporter, tmp_path, monkeypatch):
    import os

    monkeypatch.setattr(reporter, "AGENT_CONFIG", str(tmp_path / "nope"))
    stuck = tmp_path / "builds" / "agent-1" / "vllm" / "ci"
    (stuck / ".runtime-shard").mkdir(parents=True)
    (stuck / ".runtime-shard" / "f").write_text("x")
    monkeypatch.setattr(reporter, "CHECKOUT_GLOBS",
                        (str(tmp_path / "builds" / "*" / "vllm" / "ci"),))

    assert reporter.find_root_owned_slots(root_uid=os.getuid()) == [str(stuck)]


def test_an_agent_config_without_a_build_path_falls_back(
        reporter, tmp_path, monkeypatch):
    import os

    config = tmp_path / "buildkite-agent.cfg"
    config.write_text('name="agent-1"\n')
    monkeypatch.setattr(reporter, "AGENT_CONFIG", str(config))
    stuck = tmp_path / "builds" / "agent-1" / "vllm" / "ci"
    (stuck / ".runtime-shard").mkdir(parents=True)
    (stuck / ".runtime-shard" / "f").write_text("x")
    monkeypatch.setattr(reporter, "CHECKOUT_GLOBS",
                        (str(tmp_path / "builds" / "*" / "vllm" / "ci"),))

    assert reporter.find_root_owned_slots(root_uid=os.getuid()) == [str(stuck)]


def _stuck_slot(builds, name="agent-1"):
    """A checkout with a directory the (test-user) agent can't empty."""
    ci = builds / name / "vllm" / "ci"
    (ci / ".runtime-shard").mkdir(parents=True)
    (ci / ".runtime-shard" / "f").write_text("x")
    return ci


def _fake_agent_files(reporter, monkeypatch, tmp_path, cfg_builds,
                      unit=None, dropins=None):
    """Point the reporter at a fake agent cfg plus systemd unit layout."""
    cfg = tmp_path / "buildkite-agent.cfg"
    cfg.write_text('name="agent-1"\nbuild-path="%s"\n' % cfg_builds)
    monkeypatch.setattr(reporter, "AGENT_CONFIG", str(cfg))
    unit_file = tmp_path / "buildkite-agent.service"
    if unit is not None:
        unit_file.write_text(unit)
    monkeypatch.setattr(reporter, "AGENT_UNIT_PATHS", (str(unit_file),))
    dropin_dir = tmp_path / "buildkite-agent.service.d"
    dropin_dir.mkdir()
    for name, text in (dropins or {}).items():
        (dropin_dir / name).write_text(text)
    monkeypatch.setattr(reporter, "AGENT_UNIT_DROPIN_DIRS", (str(dropin_dir),))


def test_the_systemd_build_path_override_wins_over_the_cfg(
        reporter, tmp_path, monkeypatch):
    """A BUILDKITE_BUILD_PATH drop-in overrides the cfg's build-path, like
    systemd's environment does for the agent."""
    import os

    cfg_builds = tmp_path / "cfg-root" / "buildkite-agent" / "builds"
    override_builds = tmp_path / "override-root" / "buildkite-agent" / "builds"
    _stuck_slot(cfg_builds)
    stuck = _stuck_slot(override_builds)
    _fake_agent_files(
        reporter, monkeypatch, tmp_path, cfg_builds,
        dropins={"10-build-path.conf": (
            "[Service]\n"
            "Environment=BUILDKITE_BUILD_PATH=%s\n" % override_builds)})

    # Only the effective root is scanned; the stale cfg root is not, so its
    # obsolete checkout does not raise a false alarm.
    assert reporter.find_root_owned_slots(root_uid=os.getuid()) == [str(stuck)]


def test_later_dropins_override_earlier_ones(reporter, tmp_path, monkeypatch):
    """systemd applies drop-ins in name order; the last assignment wins."""
    import os

    early_builds = tmp_path / "early" / "buildkite-agent" / "builds"
    late_builds = tmp_path / "late" / "buildkite-agent" / "builds"
    _stuck_slot(early_builds)
    stuck = _stuck_slot(late_builds)
    _fake_agent_files(
        reporter, monkeypatch, tmp_path, tmp_path / "unused" / "builds",
        dropins={
            "10-a.conf": "[Service]\nEnvironment=BUILDKITE_BUILD_PATH=%s\n"
                         % early_builds,
            "20-b.conf": "[Service]\nEnvironment=BUILDKITE_BUILD_PATH=%s\n"
                         % late_builds,
            # Not a drop-in: ignored.
            "old.conf.bak": "[Service]\nEnvironment=BUILDKITE_BUILD_PATH=%s\n"
                            % (tmp_path / "backup" / "builds"),
        })

    assert reporter.find_root_owned_slots(root_uid=os.getuid()) == [str(stuck)]


def test_a_build_path_set_in_the_main_unit_is_used(
        reporter, tmp_path, monkeypatch):
    import os

    unit_builds = tmp_path / "unit-root" / "buildkite-agent" / "builds"
    stuck = _stuck_slot(unit_builds)
    _fake_agent_files(
        reporter, monkeypatch, tmp_path, tmp_path / "unused" / "builds",
        unit='[Service]\nEnvironment="BUILDKITE_BUILD_PATH=%s"\n'
             % unit_builds)

    assert reporter.find_root_owned_slots(root_uid=os.getuid()) == [str(stuck)]


def test_a_later_bare_environment_line_resets_the_override(
        reporter, tmp_path, monkeypatch):
    """systemd: a bare Environment= clears earlier assignments, so the cfg
    value is effective again."""
    import os

    cfg_builds = tmp_path / "cfg-root" / "buildkite-agent" / "builds"
    stuck = _stuck_slot(cfg_builds)
    _stuck_slot(tmp_path / "unit-root" / "buildkite-agent" / "builds")
    _fake_agent_files(
        reporter, monkeypatch, tmp_path, cfg_builds,
        unit="[Service]\nEnvironment=BUILDKITE_BUILD_PATH=%s\n"
             % (tmp_path / "unit-root" / "buildkite-agent" / "builds"),
        dropins={"10-reset.conf": "[Service]\nEnvironment=\n"})

    assert reporter.find_root_owned_slots(root_uid=os.getuid()) == [str(stuck)]


def test_a_build_path_needing_expansion_is_not_trusted(
        reporter, tmp_path, monkeypatch):
    """A value with a specifier or variable reference is not a path the
    reporter can check; the cfg value applies instead."""
    import os

    cfg_builds = tmp_path / "cfg-root" / "buildkite-agent" / "builds"
    stuck = _stuck_slot(cfg_builds)
    _stuck_slot(tmp_path / "expanded" / "buildkite-agent" / "builds")
    _fake_agent_files(
        reporter, monkeypatch, tmp_path, cfg_builds,
        dropins={"10-build-path.conf": (
            "[Service]\n"
            f"Environment=BUILDKITE_BUILD_PATH={tmp_path}/expanded-%n"
            "/buildkite-agent/builds\n")})

    assert reporter.find_root_owned_slots(root_uid=os.getuid()) == [str(stuck)]


def test_a_missing_dropin_directory_does_not_stop_the_scan(
        reporter, tmp_path, monkeypatch):
    """Drop-in dirs that don't exist (the common case) are skipped, and
    later dirs still apply."""
    import os

    override_builds = tmp_path / "override-root" / "buildkite-agent" / "builds"
    stuck = _stuck_slot(override_builds)
    _fake_agent_files(
        reporter, monkeypatch, tmp_path, tmp_path / "unused" / "builds",
        dropins={"10-build-path.conf": (
            "[Service]\n"
            "Environment=BUILDKITE_BUILD_PATH=%s\n" % override_builds)})
    monkeypatch.setattr(reporter, "AGENT_UNIT_DROPIN_DIRS", (
        str(tmp_path / "nope.d"),
        str(tmp_path / "buildkite-agent.service.d"),
    ))

    assert reporter.find_root_owned_slots(root_uid=os.getuid()) == [str(stuck)]


def test_an_environment_line_outside_the_service_section_is_ignored(
        reporter, tmp_path, monkeypatch):
    import os

    cfg_builds = tmp_path / "cfg-root" / "buildkite-agent" / "builds"
    stuck = _stuck_slot(cfg_builds)
    _stuck_slot(tmp_path / "wrong-root" / "buildkite-agent" / "builds")
    _fake_agent_files(
        reporter, monkeypatch, tmp_path, cfg_builds,
        unit="Environment=BUILDKITE_BUILD_PATH=%s\n[Install]\n"
             % (tmp_path / "wrong-root" / "buildkite-agent" / "builds"))

    assert reporter.find_root_owned_slots(root_uid=os.getuid()) == [str(stuck)]


def test_a_quoted_build_path_with_a_space_is_one_value(
        reporter, tmp_path, monkeypatch):
    """systemd: double quotes keep a space inside the value."""
    import os

    unit_builds = tmp_path / "sp aced" / "buildkite-agent" / "builds"
    stuck = _stuck_slot(unit_builds)
    _fake_agent_files(
        reporter, monkeypatch, tmp_path, tmp_path / "unused" / "builds",
        unit='[Service]\nEnvironment="BUILDKITE_BUILD_PATH=%s"\n'
             % unit_builds)

    assert reporter.find_root_owned_slots(root_uid=os.getuid()) == [str(stuck)]


def test_an_environment_line_with_several_assignments_is_parsed(
        reporter, tmp_path, monkeypatch):
    """systemd allows several VAR=value assignments on one Environment=."""
    import os

    override_builds = tmp_path / "override-root" / "buildkite-agent" / "builds"
    stuck = _stuck_slot(override_builds)
    _fake_agent_files(
        reporter, monkeypatch, tmp_path, tmp_path / "unused" / "builds",
        dropins={"10-build-path.conf": (
            "[Service]\n"
            "Environment=BUILDKITE_BUILD_PATH=%s OTHER=1\n"
            % override_builds)})

    assert reporter.find_root_owned_slots(root_uid=os.getuid()) == [str(stuck)]


def test_other_service_lines_do_not_stop_the_parse(
        reporter, tmp_path, monkeypatch):
    """Real drop-ins mix Environment= with other settings (ExecStartPre)."""
    import os

    override_builds = tmp_path / "override-root" / "buildkite-agent" / "builds"
    stuck = _stuck_slot(override_builds)
    _fake_agent_files(
        reporter, monkeypatch, tmp_path, tmp_path / "unused" / "builds",
        dropins={"10-build-path.conf": (
            "[Service]\n"
            "ExecStartPre=/usr/bin/install -d /x\n"
            "Environment=BUILDKITE_BUILD_PATH=%s\n" % override_builds)})

    assert reporter.find_root_owned_slots(root_uid=os.getuid()) == [str(stuck)]


def test_a_reset_followed_by_a_new_assignment_uses_the_new_value(
        reporter, tmp_path, monkeypatch):
    """systemd: a bare Environment= clears, then a later line sets again."""
    import os

    override_builds = tmp_path / "override-root" / "buildkite-agent" / "builds"
    stuck = _stuck_slot(override_builds)
    _stuck_slot(tmp_path / "unit-root" / "buildkite-agent" / "builds")
    _fake_agent_files(
        reporter, monkeypatch, tmp_path, tmp_path / "unused" / "builds",
        dropins={"10-a.conf": (
            "[Service]\n"
            f"Environment=BUILDKITE_BUILD_PATH={tmp_path}/unit-root"
            "/buildkite-agent/builds\n"
            "Environment=\n"
            f"Environment=BUILDKITE_BUILD_PATH={override_builds}\n")})

    assert reporter.find_root_owned_slots(root_uid=os.getuid()) == [str(stuck)]


def test_a_custom_unit_file_masks_the_vendor_unit(
        reporter, tmp_path, monkeypatch):
    """systemd: a unit file in /etc fully replaces the vendor unit; the
    vendor unit's assignments must not leak through."""
    import os

    cfg_builds = tmp_path / "cfg-root" / "buildkite-agent" / "builds"
    stuck = _stuck_slot(cfg_builds)
    _stuck_slot(tmp_path / "vendor-root" / "buildkite-agent" / "builds")
    _fake_agent_files(reporter, monkeypatch, tmp_path, cfg_builds)
    etc_unit = tmp_path / "etc.service"
    etc_unit.write_text("[Service]\n")  # no Environment: nothing set
    vendor_unit = tmp_path / "vendor.service"
    vendor_unit.write_text(
        "[Service]\nEnvironment=BUILDKITE_BUILD_PATH=%s\n"
        % (tmp_path / "vendor-root" / "buildkite-agent" / "builds"))
    monkeypatch.setattr(reporter, "AGENT_UNIT_PATHS",
                        (str(etc_unit), str(vendor_unit)))

    assert reporter.find_root_owned_slots(root_uid=os.getuid()) == [str(stuck)]


def test_unit_search_paths_cover_the_real_unit_locations():
    from conftest import load_module

    # A fresh module: the autouse fixture points the fixture instance at
    # fake paths, but production must read the real locations, with /etc
    # last (highest precedence).
    reporter = load_module("gpu_reporter_pins", "gpu-reporter.py")
    assert reporter.AGENT_UNIT_PATHS == (
        "/etc/systemd/system/buildkite-agent.service",
        "/usr/lib/systemd/system/buildkite-agent.service",
        "/lib/systemd/system/buildkite-agent.service",
    )
    assert reporter.AGENT_UNIT_DROPIN_DIRS == (
        "/usr/lib/systemd/system/buildkite-agent.service.d",
        "/lib/systemd/system/buildkite-agent.service.d",
        "/run/systemd/system/buildkite-agent.service.d",
        "/etc/systemd/system/buildkite-agent.service.d",
    )


def test_a_relative_build_path_in_the_cfg_falls_back(
        reporter, tmp_path, monkeypatch):
    """A cfg value that is not a plain absolute path is unusable."""
    import os

    config = tmp_path / "buildkite-agent.cfg"
    config.write_text('build-path="relative/builds"\n')
    monkeypatch.setattr(reporter, "AGENT_CONFIG", str(config))
    stuck = _stuck_slot(tmp_path / "builds")
    monkeypatch.setattr(reporter, "CHECKOUT_GLOBS",
                        (str(tmp_path / "builds" / "*" / "vllm" / "ci"),))

    assert reporter.find_root_owned_slots(root_uid=os.getuid()) == [str(stuck)]


def test_checkout_globs_cover_the_var_lib_and_raid0_build_roots(
        reporter, tmp_path):
    """Hosts whose build-path is /var/lib or /raid0 must be scanned too."""
    import os

    for root in ("/var/lib", "/raid0"):
        # The production constant must hold the root's glob, and the run
        # below uses that glob, not a copy of it.
        [pattern] = [p for p in reporter.CHECKOUT_GLOBS
                     if p.startswith(root + "/")]

        # The detector runs against a mirror of the root under tmp_path.
        builds = tmp_path / root.lstrip("/") / "buildkite-agent" / "builds"
        stuck = builds / "agent-1" / "vllm" / "ci"
        (stuck / ".runtime-shard").mkdir(parents=True)
        (stuck / ".runtime-shard" / "f").write_text("x")
        deletable = builds / "agent-2" / "vllm" / "ci"
        (deletable / ".fnrec").mkdir(parents=True)
        (deletable / ".fnrec" / "f").write_text("x")
        os.chmod(deletable / ".fnrec", 0o777)

        local_pattern = str(tmp_path) + pattern
        # The test user stands in for root: the stuck slot is flagged, the
        # agent-deletable one is not.
        assert reporter.find_root_owned_slots(
            (local_pattern,), root_uid=os.getuid()) == [str(stuck)]
        # Standing in for the agent, everything here is owned by someone
        # else, so nothing is flagged.
        assert reporter.find_root_owned_slots(
            (local_pattern,), root_uid=os.getuid() + 1) == []


def test_a_root_owned_directory_that_cant_be_read_is_an_unknown_reading(
        reporter, tmp_path):
    import os

    import pytest

    ci = tmp_path / "builds" / "s1" / "vllm" / "ci"
    locked = ci / ".fnrec" / "locked"
    locked.mkdir(parents=True)
    os.chmod(ci / ".fnrec", 0o777)
    os.chmod(locked, 0o000)
    try:
        # The caller turns the error into a null reading, never a clean one.
        with pytest.raises(PermissionError):
            reporter.find_root_owned_slots(
                (str(tmp_path / "builds" / "*" / "vllm" / "ci"),),
                root_uid=os.getuid())
    finally:
        os.chmod(locked, 0o755)


def run_main(reporter, monkeypatch, tmp_path, post_ok=True, **queries):
    sent = {}

    def fake_report(gpus, host, status, last_error, faults=None):
        if not post_ok:
            raise OSError("down")
        sent.update(gpus=gpus, faults=faults)

    def boom(*args, **kwargs):
        raise RuntimeError("query failed")

    monkeypatch.setattr(reporter, "REPORT_URL", "http://dummy")
    monkeypatch.setattr(reporter, "JOURNAL_CURSOR_FILE", str(tmp_path / "journal.cursor"))
    monkeypatch.setattr(reporter, "report", fake_report)
    monkeypatch.setattr(reporter, "NETWORK_PROBES", ())
    monkeypatch.setattr(reporter, "collect_host_metrics", lambda: {})
    monkeypatch.setattr(reporter, "query_gpus", queries.get("gpus", lambda: [
        {"index": 0, "gpu_util": 10.0, "dead_proc_mem_mb": None, "recovery_action": None,
         "remapped_rows_failure": None, "ecc_uncorrected": None}]))
    monkeypatch.setattr(reporter, "query_dead_proc_memory", lambda: {0: 0.0})
    monkeypatch.setattr(reporter, "query_fault_fields", queries.get("fault", lambda: {
        0: {"recovery_action": "None", "remapped_rows_failure": False,
            "ecc_uncorrected": 0}}))
    monkeypatch.setattr(reporter, "query_xids", queries.get("xids", boom))
    monkeypatch.setattr(reporter, "query_mig_util", queries.get("dcgm", boom))
    monkeypatch.setattr(reporter, "find_root_owned_slots", queries.get("slots", boom))
    monkeypatch.setattr(reporter, "check_docker", queries.get("docker", boom))
    try:
        reporter.main()
    except SystemExit:
        pass
    return sent


def mig_host():
    """One GPU with MIG enabled: nvidia-smi cannot read its utilization."""
    return [{"index": 0, "gpu_util": None, "dead_proc_mem_mb": None,
             "recovery_action": None, "remapped_rows_failure": None,
             "ecc_uncorrected": None}]


def test_main_reports_the_dcgm_slice_count_on_a_mig_host(reporter, monkeypatch, tmp_path):
    sent = run_main(reporter, monkeypatch, tmp_path,
                    gpus=mig_host,
                    dcgm=lambda: ({0: 50.0}, 3),
                    xids=lambda path: ([], None), slots=lambda: [],
                    docker=lambda: (True, None))
    assert sent["gpus"][0]["gpu_util"] == 50.0
    assert sent["faults"]["mig_slices"] == 3


def test_main_reports_zero_slices_when_dcgm_is_never_queried(reporter, monkeypatch, tmp_path):
    # MIG mode is disabled, so DCGM is skipped and the count is a clean 0.
    sent = run_main(reporter, monkeypatch, tmp_path,
                    xids=lambda path: ([], None), slots=lambda: [],
                    docker=lambda: (True, None))
    assert sent["faults"]["mig_slices"] == 0


def test_main_reports_null_slices_when_dcgm_fails(reporter, monkeypatch, tmp_path):
    def boom():
        raise RuntimeError("dcgmi not found")

    sent = run_main(reporter, monkeypatch, tmp_path,
                    gpus=mig_host,
                    dcgm=boom,
                    xids=lambda path: ([], None), slots=lambda: ["/x"],
                    docker=lambda: (True, None))
    assert sent["faults"]["mig_slices"] is None
    assert sent["gpus"][0]["gpu_util"] is None
    # The failure does not hurt the other readings.
    assert sent["faults"]["xids"] == []
    assert sent["faults"]["root_owned_slots"] == ["/x"]
    assert sent["faults"]["docker_ok"] is True


def test_each_failed_query_reports_null_independently(reporter, monkeypatch, tmp_path):
    def boom():
        raise RuntimeError("query failed")

    sent = run_main(reporter, monkeypatch, tmp_path, fault=boom,
                    gpus=mig_host,
                    dcgm=lambda: ({0: 50.0}, 12))  # xids, slots and the Docker check fail
    assert sent["faults"] == {"xids": None, "mig_slices": 12, "root_owned_slots": None,
                              "gpu_query_hung": False, "gpu_query_error": None,
                              "docker_ok": None, "docker_error": None,
                              "fabric_ok": None, "fabric_error": None,
                              "network_probes": []}
    gpu = sent["gpus"][0]
    assert gpu["recovery_action"] is None
    assert gpu["remapped_rows_failure"] is None
    assert gpu["ecc_uncorrected"] is None


def test_successful_queries_fill_the_payload(reporter, monkeypatch, tmp_path):
    sent = run_main(reporter, monkeypatch, tmp_path,
                    xids=lambda path: ([{"bus_id": "0000:7f:00", "xid": 48,
                                    "at": "2026-10-11T00:00:00.000000+00:00",
                                    "message": ""}], "c7"),
                    slots=lambda: ["/mnt/x/vllm/ci"])
    assert sent["faults"]["xids"][0]["xid"] == 48
    assert sent["faults"]["mig_slices"] == 0
    assert sent["faults"]["root_owned_slots"] == ["/mnt/x/vllm/ci"]
    assert sent["gpus"][0]["recovery_action"] == "None"
    assert sent["gpus"][0]["remapped_rows_failure"] is False
    assert reporter.read_cursor(reporter.JOURNAL_CURSOR_FILE) == "c7"


def test_cursor_is_not_saved_when_the_post_fails(reporter, monkeypatch, tmp_path):
    run_main(reporter, monkeypatch, tmp_path, post_ok=False,
             xids=lambda path: ([], "c7"), slots=lambda: [])
    assert reporter.read_cursor(reporter.JOURNAL_CURSOR_FILE) is None


# --- GPU hang and network probes ---------------------------------------------

def test_gpu_query_past_the_hang_timeout_reports_hung(reporter, monkeypatch, tmp_path):
    import subprocess

    def hung(cmd, **kwargs):
        assert kwargs["timeout"] == reporter.GPU_HANG_TIMEOUT
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(reporter.subprocess, "run", hung)
    sent = {}
    monkeypatch.setattr(reporter, "REPORT_URL", "http://dummy")
    monkeypatch.setattr(reporter, "JOURNAL_CURSOR_FILE", str(tmp_path / "c"))
    monkeypatch.setattr(reporter, "NETWORK_PROBES", ())
    monkeypatch.setattr(reporter, "collect_host_metrics", lambda: {})
    monkeypatch.setattr(reporter, "query_xids", lambda path: ([], None))
    monkeypatch.setattr(reporter, "find_root_owned_slots", lambda: [])
    monkeypatch.setattr(reporter, "check_docker", lambda: (True, None))
    monkeypatch.setattr(reporter, "report",
                        lambda gpus, host, status, err, faults: sent.update(faults))
    reporter.main()
    assert sent["gpu_query_hung"] is True
    assert "timed out after 30 seconds" in sent["gpu_query_error"]


def test_probe_counts_any_http_answer_as_reached(reporter, monkeypatch):
    import urllib.error

    def unauthorized(req, timeout):
        assert req.get_method() == "HEAD"
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr(reporter.urllib.request, "urlopen", unauthorized)
    result = reporter.probe("https://public.ecr.aws/v2/")
    assert result["ok"] is True and result["error"] is None
    assert result["latency_ms"] >= 0


def test_probe_error_kinds(reporter):
    import socket
    import ssl
    import urllib.error

    kind = reporter.probe_error_kind
    assert kind(urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))) == "dns"
    assert kind(urllib.error.URLError(TimeoutError("timed out"))) == "timeout"
    assert kind(TimeoutError("read timed out")) == "timeout"
    assert kind(urllib.error.URLError(ssl.SSLError("bad cert"))) == "tls"
    assert kind(urllib.error.URLError(ConnectionRefusedError(111, "refused"))) == "connect"
    assert kind(ValueError("unknown url type")) == "other"


def test_network_probes_run_together_and_stuck_ones_time_out(reporter, monkeypatch):
    def fake_probe(url):
        if url == "stuck":
            time.sleep(5)
        return {"ok": url == "up", "error": None if url == "up" else "dns",
                "latency_ms": 1 if url == "up" else None}

    monkeypatch.setattr(reporter, "probe", fake_probe)
    monkeypatch.setattr(reporter, "NETWORK_PROBE_TIMEOUT", 0)
    start = time.monotonic()
    results = reporter.finish_network_probes(reporter.start_network_probes(
        (("a", "up"), ("b", "down"), ("c", "stuck"))))
    assert time.monotonic() - start < 2  # one shared deadline, not one each
    assert results == [
        {"target": "a", "ok": True, "error": None, "latency_ms": 1},
        {"target": "b", "ok": False, "error": "dns", "latency_ms": None},
        {"target": "c", "ok": False, "error": "timeout", "latency_ms": None},
    ]


def test_check_docker(reporter, monkeypatch, tmp_path):
    assert reporter.DOCKER_BRIDGE == "/sys/class/net/docker0"
    bridge = tmp_path / "docker0"
    monkeypatch.setattr(reporter, "DOCKER_BRIDGE", str(bridge))
    monkeypatch.setattr(reporter.shutil, "which",
                        lambda name: "/usr/bin/docker" if name != "docker" else None)
    # A host without Docker has nothing to report.
    assert reporter.check_docker() == (None, None)
    monkeypatch.setattr(reporter.shutil, "which", lambda name: "/usr/bin/docker")
    # h200-ci-1 on 2026-10-16: the daemon answered, the bridge was gone.
    assert reporter.check_docker() == (False, "the docker0 bridge is missing")
    bridge.mkdir()
    calls = []

    def run(answer):
        def fake_run(cmd, **kw):
            assert kw["capture_output"] is True and kw["text"] is True
            calls.append((cmd, kw["timeout"]))
            if answer == "hang":
                raise subprocess.TimeoutExpired(cmd, kw["timeout"])
            return subprocess.CompletedProcess(cmd, answer[0], "", answer[1])
        monkeypatch.setattr(reporter.subprocess, "run", fake_run)
        return reporter.check_docker()

    assert run((0, "")) == (True, None)
    assert calls[0] == (["docker", "info", "--format", "{{.ServerVersion}}"], 10)
    assert run("hang") == (False, "docker info did not answer in 10 s")
    assert run((1, "warn\nCannot connect to the Docker daemon\n")) == (
        False, "docker info failed: Cannot connect to the Docker daemon")
    assert run((1, "")) == (False, "docker info failed: no output")
    assert run((1, "x" * 400)) == (False, ("docker info failed: " + "x" * 400)[:300])


def test_query_gpus_mig_utilization_is_null_not_zero(reporter, monkeypatch):
    # MIG-enabled GPUs answer [N/A] for utilization; 0 would read as idle.
    out = ("0, NVIDIA H200, [N/A], 58, 143771, 30, 76.85, 700.00\n"
           "1, NVIDIA H200, 0, 58, 143771, 30, 76.85, 700.00\n")
    monkeypatch.setattr(reporter.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, out, ""))
    gpus = reporter.query_gpus()
    assert [g["gpu_util"] for g in gpus] == [None, 0.0]


DCGM_DISCOVERY_FIXTURE = """\
+-------------------+--------------------------------------------------------------------+
| Instance Hierarchy                                                                     |
+===================+====================================================================+
| GPU 0             | GPU GPU-5fb86225-82bd-0148-d092-f8c1dbec27bb (EntityID: 0)         |
| -> I 0/3          | GPU Instance (EntityID: 0)                                         |
|    -> CI 0/3/0    | Compute Instance (EntityID: 10)                                    |
| -> I 0/4          | GPU Instance (EntityID: 1)                                         |
|    -> CI 0/4/0    | Compute Instance (EntityID: 11)                                    |
+-------------------+--------------------------------------------------------------------+
| GPU 1             | GPU GPU-266fe323-3792-a07d-1d36-64de604676bd (EntityID: 1)         |
| -> I 1/3          | GPU Instance (EntityID: 21)                                        |
|    -> CI 1/3/0    | Compute Instance (EntityID: 31)                                    |
| -> I 1/4          | GPU Instance (EntityID: 22)                                        |
|    -> CI 1/4/0    | Compute Instance (EntityID: 32)                                    |
+-------------------+--------------------------------------------------------------------+
"""

DCGM_DMON_FIXTURE = """\
#Entity   GRACT        SMACT        SMOCC        TENSO        DRAMA
ID
GPU-CI 10  N/A          N/A          N/A          N/A          N/A
GPU-CI 11  N/A          N/A          N/A          N/A          N/A
GPU-CI 31  N/A          N/A          N/A          N/A          N/A
GPU-CI 32  N/A          N/A          N/A          N/A          N/A
GPU-CI 10  1.000        0.900        0.100        0.000        0.200
GPU-CI 11  0.000        0.000        0.000        0.000        0.000
GPU-CI 31  0.400        0.300        0.100        0.000        0.100
GPU-CI 32  N/A          N/A          N/A          N/A          N/A
GPU-CI 10  0.800        0.700        0.100        0.000        0.200
GPU-CI 11  0.200        0.100        0.000        0.000        0.000
GPU-CI 31  0.600        0.500        0.100        0.000        0.100
GPU-CI 32  N/A          N/A          N/A          N/A          N/A
"""


def test_parse_dcgm_discovery_maps_compute_instances_to_gpus(reporter):
    # Keyed by the compute-instance entity IDs, not the GPU-instance ones.
    assert reporter.parse_dcgm_discovery(DCGM_DISCOVERY_FIXTURE)[0] == {
        10: 0, 11: 0, 31: 1, 32: 1,
    }


def test_mig_util_averages_each_gpus_slices(reporter):
    instances = reporter.parse_dcgm_discovery(DCGM_DISCOVERY_FIXTURE)[0]
    # GPU 0: slices average 0.9 and 0.1 over the samples after warm-up, so
    # the GPU is 50% busy. GPU 1: slice 32 never warmed up and is left out.
    assert reporter.parse_mig_util(DCGM_DMON_FIXTURE, instances) == {
        0: 50.0, 1: 50.0,
    }


def test_mig_util_omits_gpus_with_no_readable_slice(reporter):
    instances = {0: 0, 21: 1}
    text = "GPU-CI 0   0.250  0 0 0 0\nGPU-CI 21  N/A  N/A N/A N/A N/A\n"
    assert reporter.parse_mig_util(text, instances) == {0: 25.0}


def test_main_fills_mig_utilization_from_dcgm(reporter, monkeypatch):
    gpus = [{"index": 0, "gpu_util": None}, {"index": 1, "gpu_util": 30.0},
            {"index": 2, "gpu_util": None}]
    monkeypatch.setattr(reporter, "query_mig_util", lambda: ({0: 12.5, 1: 99.0}, 2))
    assert reporter.query_mig(gpus) == 2
    # Only unreadable GPUs are filled; one DCGM has no reading for stays null.
    assert [g["gpu_util"] for g in gpus] == [12.5, 30.0, None]


def test_query_mig_reports_zero_without_dcgm_on_a_non_mig_host(reporter, monkeypatch):
    def boom():
        raise AssertionError("DCGM queried on a non-MIG host")
    monkeypatch.setattr(reporter, "query_mig_util", boom)
    # A complete utilization reading means no MIG and no DCGM call.
    assert reporter.query_mig([{"index": 0, "gpu_util": 5.0}]) == 0


def test_query_mig_leaves_null_when_dcgm_fails(reporter, monkeypatch):
    def fail():
        raise RuntimeError("dcgmi not found")
    monkeypatch.setattr(reporter, "query_mig_util", fail)
    gpus = [{"index": 0, "gpu_util": None}]
    assert reporter.query_mig(gpus) is None
    assert gpus[0]["gpu_util"] is None


def test_mig_util_skips_short_and_partial_rows(reporter):
    text = ("GPU-CI 0   0.12345 0 0 0 0\n"
            "GPU-CI 0   0.5\n"                    # truncated row still counts
            "GPU-CI 0\n"                          # no value: skipped
            "GPU-CI 0   N/A    0.900 0 0 0\n"     # GRACT unread: skipped
            "GPU 0     0.900  0 0 0 0\n")         # whole-GPU row: ignored
    assert reporter.parse_mig_util(text, {0: 0}) == {0: 31.17}


def test_query_mig_util_runs_discovery_then_dmon_on_the_slices(reporter, monkeypatch):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        assert kw["capture_output"] and kw["text"]
        assert 0 < kw["timeout"] <= reporter.DCGM_BUDGET
        out = DCGM_DISCOVERY_FIXTURE if cmd[1] == "discovery" else DCGM_DMON_FIXTURE
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(reporter.subprocess, "run", fake_run)
    assert reporter.query_mig_util() == ({0: 50.0, 1: 50.0}, 4)
    assert calls == [
        ["dcgmi", "discovery", "-c"],
        ["dcgmi", "dmon", "-e", "1001,1002,1003,1004,1005",
         "-c", "3", "-d", "1000", "-i", "c:10,c:11,c:31,c:32"],
    ]


def test_query_mig_util_raises_when_discovery_has_no_gpu_rows(reporter, monkeypatch):
    # An unrecognized discovery table is unknown, never a clean 0.
    import pytest

    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "unexpected DCGM output\n", "")

    monkeypatch.setattr(reporter.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError) as exc:
        reporter.query_mig_util()
    assert str(exc.value) == "DCGM discovery output has no GPU rows"
    assert len(calls) == 1  # dmon is never reached


def test_query_mig_util_returns_zero_when_discovery_has_no_slices(reporter, monkeypatch):
    # Valid GPU rows with no GPU instances mean the slices are gone.
    discovery = "| GPU 0             | GPU GPU-x (EntityID: 0)         |\n"
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, discovery, "")

    monkeypatch.setattr(reporter.subprocess, "run", fake_run)
    assert reporter.query_mig_util() == ({}, 0)
    assert calls == [["dcgmi", "discovery", "-c"]]


def test_query_mig_util_returns_zero_without_compute_instances(reporter, monkeypatch):
    # A GPU instance with no compute instances yet is valid during reconfiguration.
    discovery = ("| GPU 0             | GPU GPU-x (EntityID: 0)         |\n"
                 "| -> I 0/3          | GPU Instance (EntityID: 0)         |\n")
    monkeypatch.setattr(reporter.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, discovery, ""))
    assert reporter.query_mig_util() == ({}, 0)


def test_query_mig_util_keeps_the_count_without_entity_ids(reporter, monkeypatch):
    # The CI count is still known when the rows carry no entity IDs to query.
    discovery = ("| GPU 0             | GPU GPU-x (EntityID: 0)         |\n"
                 "|    -> CI 0/3/0    | Compute Instance                    |\n")
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, discovery, "")

    monkeypatch.setattr(reporter.subprocess, "run", fake_run)
    assert reporter.query_mig_util() == ({}, 1)
    assert calls == [["dcgmi", "discovery", "-c"]]


def test_parse_dcgm_discovery_ignores_text_outside_table_rows(reporter):
    text = "description mentioning -> CI 0/3/0\n|    -> CI 0/3/0    | Compute Instance |\n"
    assert reporter.parse_dcgm_discovery(text)[1] == 1


def test_query_mig_util_counts_compute_instances_not_gpu_instances(reporter, monkeypatch):
    # One GPU instance holding two compute instances: the slice count follows
    # the CI entries (what the old query counted) and both are sampled.
    discovery = (
        "| GPU 0             | GPU GPU-x (EntityID: 0)         |\n"
        "| -> I 0/3          | GPU Instance (EntityID: 0)         |\n"
        "|    -> CI 0/3/0    | Compute Instance (EntityID: 10)     |\n"
        "|    -> CI 0/3/1    | Compute Instance (EntityID: 11)     |\n"
    )
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        out = discovery if cmd[1] == "discovery" else DCGM_DMON_FIXTURE
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(reporter.subprocess, "run", fake_run)
    assert reporter.query_mig_util() == ({0: 50.0}, 2)
    assert calls[1][-1] == "c:10,c:11"


def test_mig_util_ignores_gpu_instance_rows(reporter):
    # DCGM 4.7 started on driver 595 reads every GPU-instance field as N/A,
    # so only compute-instance rows are queried and parsed.
    text = "GPU-I 0   0.900  0 0 0 0\nGPU-CI 0   0.100  0 0 0 0\n"
    assert reporter.parse_mig_util(text, {0: 0}) == {0: 10.0}


def test_query_mig_util_dmon_failure_keeps_the_discovery_count(reporter, monkeypatch, capsys):
    # Discovery succeeded, so the slice count is known even though the
    # utilization sampling failed.
    def fake_run(cmd, **kw):
        if cmd[1] == "discovery":
            return subprocess.CompletedProcess(cmd, 0, DCGM_DISCOVERY_FIXTURE, "")
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr(reporter.subprocess, "run", fake_run)
    assert reporter.query_mig_util() == ({}, 4)
    assert capsys.readouterr().err.startswith("DCGM MIG utilization query failed: ")


def test_query_mig_util_bad_dmon_output_keeps_the_discovery_count(reporter, monkeypatch):
    def fake_run(cmd, **kw):
        out = DCGM_DISCOVERY_FIXTURE if cmd[1] == "discovery" else "GPU-CI nope 0.5\n"
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(reporter.subprocess, "run", fake_run)
    assert reporter.query_mig_util() == ({}, 4)


def test_main_keeps_the_slice_count_when_only_dmon_fails(reporter, monkeypatch, tmp_path):
    sent = run_main(reporter, monkeypatch, tmp_path,
                    gpus=mig_host,
                    dcgm=lambda: ({}, 3),  # what query_mig_util returns then
                    xids=lambda path: ([], None), slots=lambda: ["/x"],
                    docker=lambda: (True, None))
    assert sent["faults"]["mig_slices"] == 3
    # Utilization stays unknown, and the rest of the report is unhurt.
    assert sent["gpus"][0]["gpu_util"] is None
    assert sent["faults"]["xids"] == []
    assert sent["faults"]["root_owned_slots"] == ["/x"]
    assert sent["faults"]["docker_ok"] is True


def test_query_mig_util_raises_when_dcgmi_fails(reporter, monkeypatch):
    monkeypatch.setattr(reporter.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "host engine down"))
    try:
        reporter.query_mig_util()
    except RuntimeError as e:
        assert "dcgmi discovery failed: host engine down" in str(e)
    else:
        raise AssertionError("expected RuntimeError")


def test_query_mig_fills_a_host_where_every_gpu_is_mig(reporter, monkeypatch, capsys):
    monkeypatch.setattr(reporter, "query_mig_util", lambda: ({0: 40.0, 1: 0.0}, 2))
    gpus = [{"index": 0, "gpu_util": None}, {"index": 1, "gpu_util": None}]
    assert reporter.query_mig(gpus) == 2
    assert [g["gpu_util"] for g in gpus] == [40.0, 0.0]


def test_query_mig_logs_dcgm_failures(reporter, monkeypatch, capsys):
    def fail():
        raise RuntimeError("dcgmi not found")
    monkeypatch.setattr(reporter, "query_mig_util", fail)
    reporter.query_mig([{"index": 0, "gpu_util": None}])
    assert capsys.readouterr().err == "DCGM MIG query failed: dcgmi not found\n"


def test_query_mig_util_shares_one_deadline_across_dcgmi_calls(reporter, monkeypatch):
    # Discovery uses 15 s of the shared budget, so dmon gets the remaining 10 s.
    clock = iter([100.0, 100.0, 115.0])
    monkeypatch.setattr(reporter.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(reporter, "RUN_START", 100.0)
    timeouts = []

    def fake_run(cmd, **kw):
        timeouts.append(kw["timeout"])
        out = DCGM_DISCOVERY_FIXTURE if cmd[1] == "discovery" else DCGM_DMON_FIXTURE
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(reporter.subprocess, "run", fake_run)
    reporter.query_mig_util()
    assert timeouts == [reporter.DCGM_BUDGET, reporter.DCGM_BUDGET - 15]


def test_query_mig_util_stops_at_the_run_deadline(reporter, monkeypatch):
    # 40 s into the run, only 10 s remain before DCGM must be done.
    monkeypatch.setattr(reporter, "RUN_START", 0.0)
    monkeypatch.setattr(reporter.time, "monotonic", lambda: 40.0)
    timeouts = []

    def fake_run(cmd, **kw):
        timeouts.append(kw["timeout"])
        out = DCGM_DISCOVERY_FIXTURE if cmd[1] == "discovery" else DCGM_DMON_FIXTURE
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(reporter.subprocess, "run", fake_run)
    reporter.query_mig_util()
    assert timeouts == [reporter.DCGM_RUN_DEADLINE - 40.0] * 2


def test_query_mig_util_skips_dcgm_late_in_the_run(reporter, monkeypatch):
    monkeypatch.setattr(reporter, "RUN_START", 0.0)
    monkeypatch.setattr(reporter.time, "monotonic",
                        lambda: reporter.DCGM_RUN_DEADLINE - reporter.DCGM_MIN_TIME + 0.1)
    monkeypatch.setattr(reporter.subprocess, "run", lambda *a, **k: 1 / 0)
    try:
        reporter.query_mig_util()
    except RuntimeError as e:
        assert str(e) == "no time left in this run for DCGM"
    else:
        raise AssertionError("expected RuntimeError")


def _fake_compute_apps(monkeypatch, reporter, rows, live_pids):
    """nvidia-smi lists `rows` (uuid, pid, MiB) on GPU-a (index 0) and GPU-b (1)."""
    apps = "\n".join(f"{uuid}, {pid}, {mib}" for uuid, pid, mib in rows)

    def fake_run(cmd, **kw):
        if cmd[1].startswith("--query-gpu="):
            return subprocess.CompletedProcess(cmd, 0, "0, GPU-a\n1, GPU-b\n", "")
        return subprocess.CompletedProcess(cmd, 0, apps, "")

    monkeypatch.setattr(reporter.subprocess, "run", fake_run)
    monkeypatch.setattr(reporter, "_pid_alive", lambda pid: pid in live_pids)


def test_dead_memory_counts_a_pid_only_when_dead_on_three_reports(reporter, monkeypatch, tmp_path):
    # Exiting processes were seen dead for one or two reports, never three.
    state = str(tmp_path / "dead-pids")
    _fake_compute_apps(monkeypatch, reporter, [("GPU-a", "7", "15250")], live_pids=set())
    assert reporter.query_dead_proc_memory(state) == {0: 0.0, 1: 0.0}
    assert reporter.query_dead_proc_memory(state) == {0: 0.0, 1: 0.0}
    assert reporter.query_dead_proc_memory(state) == {0: 15250.0, 1: 0.0}
    assert reporter.query_dead_proc_memory(state) == {0: 15250.0, 1: 0.0}


def test_dead_memory_restarts_the_count_when_a_pid_leaves_the_listing(reporter, monkeypatch, tmp_path):
    state = str(tmp_path / "dead-pids")
    _fake_compute_apps(monkeypatch, reporter, [("GPU-a", "7", "15250")], live_pids=set())
    reporter.query_dead_proc_memory(state)
    reporter.query_dead_proc_memory(state)
    _fake_compute_apps(monkeypatch, reporter, [], live_pids=set())
    reporter.query_dead_proc_memory(state)
    _fake_compute_apps(monkeypatch, reporter, [("GPU-a", "7", "15250")], live_pids=set())
    reporter.query_dead_proc_memory(state)
    assert reporter.query_dead_proc_memory(state) == {0: 0.0, 1: 0.0}


def test_dead_memory_keys_by_gpu_and_ignores_live_pids(reporter, monkeypatch, tmp_path):
    # PID 7 dead on GPU-a before does not vouch for PID 7 on GPU-b now.
    state = str(tmp_path / "dead-pids")
    _fake_compute_apps(monkeypatch, reporter,
                       [("GPU-a", "7", "100"), ("GPU-a", "9", "40"), ("GPU-b", "8", "50")],
                       live_pids={"8"})
    reporter.query_dead_proc_memory(state)
    reporter.query_dead_proc_memory(state)
    _fake_compute_apps(monkeypatch, reporter,
                       [("GPU-b", "8", "50"), ("GPU-b", "7", "300"),
                        ("GPU-a", "7", "100"), ("GPU-a", "9", "40")],
                       live_pids={"8"})
    assert reporter.query_dead_proc_memory(state) == {0: 140.0, 1: 0.0}


def test_dead_memory_keeps_its_state_in_the_state_dir(monkeypatch, tmp_path):
    from conftest import load_module

    monkeypatch.setenv("GPU_REPORT_STATE_DIR", str(tmp_path))
    reporter = load_module("gpu_reporter_state_dir", "gpu-reporter.py")
    _fake_compute_apps(monkeypatch, reporter, [("GPU-a", "7", "15250")], live_pids=set())
    reporter.query_dead_proc_memory()
    reporter.query_dead_proc_memory()
    assert reporter.query_dead_proc_memory() == {0: 15250.0, 1: 0.0}
    assert (tmp_path / "dead-pids").read_text() == "GPU-a 7 3"



def test_dead_memory_starts_over_from_a_damaged_state_file(reporter, monkeypatch, tmp_path):
    state = tmp_path / "dead-pids"
    state.write_text("GPU-a 7 x\ngarbage\n\nGPU-a 9 2")
    _fake_compute_apps(monkeypatch, reporter, [("GPU-a", "7", "100"), ("GPU-a", "9", "40")],
                       live_pids=set())
    assert reporter.query_dead_proc_memory(str(state)) == {0: 40.0, 1: 0.0}
    assert state.read_text() == "GPU-a 7 1\nGPU-a 9 3"


def test_parse_fabric_output_accepts_driver_570_prefixed_fields_and_mig(reporter):
    smi_570 = "\n".join(
        f"{i}, state  Completed, status Success" for i in range(8)
    )
    assert reporter.parse_fabric_output(10000, "", "", smi_570) == (True, None)


def test_parse_fabric_output_accepts_driver_595_mig_output(reporter):
    smi_595 = "\n".join(
        f"{i}, Completed, Success, N/A, N/A, N/A, N/A, N/A" for i in range(8)
    )
    nvlink_mig = "\n".join(
        f"GPU {i}: NVIDIA H200 (UUID: GPU-{i})\n"
        "Nvlink queries are not supported for Devices in MIG mode"
        for i in range(8)
    )
    assert reporter.parse_fabric_output(10000, "", nvlink_mig, smi_595) == (True, None)


def test_parse_fabric_output_flags_bad_state_inactive_nvlink_and_recurring_fm_refusals(reporter):
    smi = "0, state  In Progress, status N/A\n1, state  Completed, status Success\n"
    nvlink = (
        "GPU 0: NVIDIA H200 (UUID: GPU-0)\n"
        "         Link 0: 50 GB/s\n"
        "         Link 1: <inactive>\n"
        "         Link 2: Sleep\n"
    )
    # Two refusals 120s apart inside the 1h window confirm a real FM loss.
    journal = (
        "1796940500.000000 gpu-node-1 kernel: NVRM: Fabric Manager is not loaded [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
        "1796940620.000000 gpu-node-1 kernel: NVRM: Fabric Manager is not loaded [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
    )
    ok, err = reporter.parse_fabric_output(1796941000, journal, nvlink, smi)
    assert ok is False
    assert "NV_ERR_FABRIC_MANAGER_NOT_PRESENT 6 min ago" in err
    assert "GPU 0 1 of 3 NVLinks inactive" in err
    assert "GPU 0 fabric state In Progress" in err


def test_parse_fabric_output_ignores_single_fm_refusal_blip(reporter):
    smi = "0, Completed, Success, Healthy, Full, False, False, False\n"
    # Two lines 10s apart (< 60s span) do not trip the rule.
    journal = (
        "1796940900.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
        "1796940910.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
    )
    assert reporter.parse_fabric_output(1796941000, journal, "", smi) == (True, None)


def test_parse_fabric_output_clears_refusals_followed_by_fm_allocation(reporter):
    smi = "0, Completed, Success, Healthy, Full, False, False, False\n"
    journal = (
        "1796940775.672054 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
        "1796941038.190216 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
    )
    fm_ok = (
        "[Dec 10 2026 22:17:13] [INFO] [tid 5260] successfully setup multicast "
        "team for request id 1796941033000000."
    )
    # Refusal 1 cleared by fm_ok (default tz_offset="+0000"); refusal 2 alone has 0 s span -> healthy.
    assert reporter.parse_fabric_output(
        1796941040, journal, "", smi, fm_ok_line=fm_ok,
    ) == (True, None)
    # FM allocation before both refusals does NOT clear a real outage.
    fm_before = (
        "[Dec 10 2026 22:12:50] [INFO] [tid 5260] successfully setup multicast "
        "team for request id 1796940770000000."
    )
    ok, err = reporter.parse_fabric_output(
        1796941100, journal, "", smi, fm_ok_line=fm_before, tz_offset="+0000",
    )
    assert ok is False
    assert err == "the driver logged NV_ERR_FABRIC_MANAGER_NOT_PRESENT 1 min ago"

    # Same-second boundary: FM allocation at second S (22:12:55) has 1-second
    # resolution, so refusals at S.999 and S+60.999 stay active; refusals
    # strictly before S clear.
    fm_at_s = "[Dec 10 2026 22:12:55] [INFO] [tid 5260] multicast group 7 is allocated."
    same_sec = (
        "1796940775.999000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
        "1796940835.999000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
    )
    assert reporter.parse_fabric_output(
        1796940900, same_sec, "", smi, fm_ok_line=fm_at_s, tz_offset="+0000",
    )[0] is False
    before_sec = (
        "1796940774.999000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
        "1796940834.999000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
    )
    assert reporter.parse_fabric_output(
        1796940900, before_sec, "", smi, fm_ok_line=fm_at_s, tz_offset="+0000",
    ) == (True, None)

    # DST fall-back (2026-11-01 America/Los_Angeles): ambiguous 01:10 local must
    # not discard refusals at 09:02/09:04 UTC when read at 01:20 PST (-0800),
    # and 00:50 local uses its historical PDT (-0700) offset.
    dst_refusals = (
        "1793523720.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
        "1793523840.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
    )
    assert reporter.parse_fabric_output(
        1793524800, dst_refusals, "", smi,
        fm_ok_line="[Nov 01 2026 01:10:00] [INFO] [tid 1] allocated MLID 0xc001 successfully.",
        tz_offset="-0800", tz_name="America/Los_Angeles",
    )[0] is False
    pre_dst_refusals = (
        "1793521800.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
        "1793521920.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
    )
    assert reporter.parse_fabric_output(
        1793524800, pre_dst_refusals, "", smi,
        fm_ok_line="[Nov 01 2026 00:50:00] [INFO] [tid 1] allocated MLID 0xc001 successfully.",
        tz_offset="-0800", tz_name="America/Los_Angeles",
    )[0] is False

    next_sec = (
        "1796940776.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
        "1796940836.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
    )
    # Exact 60 s span at exact 3600 s window edge confirms; 3601 s past clears.
    assert reporter.parse_fabric_output(1796944436, next_sec, "", smi)[0] is False
    assert reporter.parse_fabric_output(1796944437, next_sec, "", smi) == (True, None)
    # Exact 0 min and 50 min formatting (3000 / 60 == 50, vs 3000 / 61 == 49).
    assert reporter.parse_fabric_output(1796940836, next_sec, "", smi) == (
        False, "the driver logged NV_ERR_FABRIC_MANAGER_NOT_PRESENT 0 min ago",
    )
    assert reporter.parse_fabric_output(1796943836, next_sec, "", smi) == (
        False, "the driver logged NV_ERR_FABRIC_MANAGER_NOT_PRESENT 50 min ago",
    )
    # Future slack: +5 s accepted, +6 s ignored (fails safe).
    fm_plus_5 = "[Dec 10 2026 22:14:05] [INFO] [tid 5260] multicast group 7 is allocated."
    fm_plus_6 = "[Dec 10 2026 22:14:06] [INFO] [tid 5260] multicast group 7 is allocated."
    assert reporter.parse_fabric_output(
        1796940840, next_sec, "", smi, fm_ok_line=fm_plus_5, tz_offset="+0000",
    ) == (True, None)
    assert reporter.parse_fabric_output(
        1796940840, next_sec, "", smi, fm_ok_line=fm_plus_6, tz_offset="+0000",
    )[0] is False

    # Window boundary and lo-advancement in _confirmed_refusal_time.
    exact_hour_pair = (
        "1796937236.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
        "1796940836.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
    )
    assert reporter.parse_fabric_output(1796940900, exact_hour_pair, "", smi)[0] is False
    one_stale_then_pair = (
        "1796935000.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
        "1796940900.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
        "1796940990.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
        "1796941000.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
    )
    assert reporter.parse_fabric_output(1796941000, one_stale_then_pair, "", smi)[0] is False
    two_stale_then_short = (
        "1796935000.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
        "1796936000.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
        "1796940990.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
        "1796941000.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
    )
    assert reporter.parse_fabric_output(1796941000, two_stale_then_short, "", smi) == (True, None)

    # IANA timezones, DST spring-forward gap, missing/unknown tz_name, and all 12 months.
    assert reporter._parse_fm_log_time(
        "[Dec 10 2026 03:42:55] [INFO] ok", "+0530", tz_name="Asia/Kolkata",
    ) == 1796854375
    assert reporter._parse_fm_log_time(
        "[Dec 10 2026 14:17:18] [INFO] ok", "-0800", tz_name="America/Los_Angeles",
    ) == 1796941038
    assert reporter._parse_fm_log_time(
        "[Mar 08 2026 02:30:00] [INFO] ok", "-0700", tz_name="America/Los_Angeles",
    ) is None
    assert reporter._parse_fm_log_time("[Dec 10 2026 10:00:00] [INFO] ok", "-0800") is None
    assert reporter._parse_fm_log_time(
        "[Dec 10 2026 10:00:00] [INFO] ok", "+0000", tz_name="Mars/Olympus",
    ) is None
    expected_months = [
        ("Jan", 1767225600), ("Feb", 1769904000), ("Mar", 1772323200),
        ("Apr", 1775001600), ("May", 1777593600), ("Jun", 1780272000),
        ("Jul", 1782864000), ("Aug", 1785542400), ("Sep", 1788220800),
        ("Oct", 1790812800), ("Nov", 1793491200), ("Dec", 1796083200),
    ]
    for abbr, expected_ts in expected_months:
        assert reporter._parse_fm_log_time(
            f"[{abbr} 01 2026 00:00:00] [INFO] ok", "+0000",
        ) == expected_ts


def test_fabric_read_fm_last_ok_line_reads_newest_allocation_and_handles_missing(
    reporter, monkeypatch, tmp_path,
):
    assert reporter.FM_LOG_PATH == "/var/log/fabricmanager.log"
    assert reporter._read_fm_last_ok_line(str(tmp_path / "missing.log")) is None
    tz_file = tmp_path / "timezone"
    tz_file.write_text("America/Los_Angeles\n")
    assert reporter._read_host_tz_name(
        localtime_path=str(tmp_path / "plain-localtime"), timezone_path=str(tz_file),
    ) == "America/Los_Angeles"
    assert reporter._read_host_tz_name(
        localtime_path=str(tmp_path / "plain-localtime"),
        timezone_path=str(tmp_path / "missing-timezone"),
    ) is None
    fm_log = tmp_path / "fabricmanager.log"
    # Byte 0 starts with "[" (catches seek(max(1, ...))) and includes invalid UTF-8 bytes.
    first_line = "[Dec 10 2026 19:30:00] [INFO] [tid 4443] reduction manager allocated MLID 0xc001 successfully.\n"
    fm_log.write_bytes(first_line.encode() + b"\xffnoise\n")
    assert reporter._read_fm_last_ok_line(str(fm_log)) == first_line.strip()

    # File larger than FM_LOG_TAIL_BYTES: match starts at exact size - tail_bytes.
    target = "[Dec 10 2026 19:32:11] [INFO] [tid 4443] successfully setup multicast team for request id 1.\n"
    fm_log.write_text(
        "[Dec 10 2026 19:30:00] [INFO] [tid 4443] multicast group 4 is allocated.\n"
        + target
        + "[Dec 10 2026 19:35:46] [INFO] [tid 4443] multicast group 4 is freed.\n"
        + "[Dec 10 2026 19:36:00] [ERROR] [tid 4443] failed to get MLID for multicast team\n"
    )
    tail_len = len(target) + len(
        "[Dec 10 2026 19:35:46] [INFO] [tid 4443] multicast group 4 is freed.\n"
        "[Dec 10 2026 19:36:00] [ERROR] [tid 4443] failed to get MLID for multicast team\n"
    )
    monkeypatch.setattr(reporter, "FM_LOG_TAIL_BYTES", tail_len)
    line = reporter._read_fm_last_ok_line(str(fm_log))
    assert line == target.strip()


def test_query_fabric_falls_back_to_basic_fields_on_570_driver(reporter, monkeypatch, tmp_path):
    fm_log = tmp_path / "fabricmanager.log"
    now = reporter.datetime.datetime.now().astimezone()
    now_s = int(now.timestamp())
    # Two transient refusals 120 s apart, cleared by an FM allocation 5 s ago in local time.
    fm_ts = (now - reporter.datetime.timedelta(seconds=5)).strftime("%b %d %Y %H:%M:%S")
    fm_log.write_text(f"[{fm_ts}] [INFO] [tid 1] multicast group 3 is allocated.\n")
    monkeypatch.setattr(reporter, "FM_LOG_PATH", str(fm_log))
    journal_out = (
        f"{now_s - 200}.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
        f"{now_s - 80}.000000 gpu-node-1 kernel: NVRM: [NV_ERR_FABRIC_MANAGER_NOT_PRESENT]\n"
    )
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if cmd[0] == "journalctl":
            assert cmd == [
                "journalctl", "-k", "-b", "0", "--since", "2 hours ago",
                "-o", "short-unix", "--no-pager",
            ]
            assert kwargs.get("capture_output") is True
            assert kwargs.get("text") is True
            return subprocess.CompletedProcess(cmd, 0, journal_out, "")
        if cmd[:2] == ["nvidia-smi", "nvlink"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if "fabric.health.summary" in cmd[1]:
            return subprocess.CompletedProcess(
                cmd, 2, 'Field "fabric.health.summary" is not a valid field to query.\n', ""
            )
        return subprocess.CompletedProcess(
            cmd, 0, "0, state  Completed, status Success\n", ""
        )

    monkeypatch.setattr(reporter.subprocess, "run", fake_run)
    assert reporter.query_fabric() == (True, None)
    assert len(calls) == 4
    assert calls[0][0][0] == "journalctl"


def test_query_fabric_raises_when_journalctl_fails(reporter, monkeypatch, tmp_path):
    monkeypatch.setattr(reporter, "FM_LOG_PATH", str(tmp_path / "missing.log"))

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 2, "", "Operation not permitted\n")

    monkeypatch.setattr(reporter.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="^journalctl failed: Operation not permitted$"):
        reporter.query_fabric()
