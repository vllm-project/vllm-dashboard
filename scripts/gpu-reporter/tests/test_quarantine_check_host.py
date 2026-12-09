"""Tests for the H200 host return check (quarantine-check-host.py).

The dashboard and the host's commands are faked. FakeHost answers the
nvidia-smi and docker calls the check makes and keeps each GPU's MIG layout,
so a test can see the layout taken down for the diag and put back after.
"""

import json
import os
import time
import urllib.error

import pytest

from conftest import load_module

HOST = "mithril-h200-1"
IMAGE = "nvcr.io/nvidia/cloud-native/dcgm:4.4.2-1-ubuntu22.04"
DIAG_PASS = "| Diagnostic | Result |\n| memory | Pass |\n"
DIAG_FAIL = "| Diagnostic | Result |\n| memory | Fail - GPU 0 |\n"


class FakeHost:
    def __init__(self, gpus=2, mig=True, slices=("1g.35gb",) * 4):
        self.mig = mig
        # GPU index -> list of MIG profile names; empty when MIG is off.
        self.layout = {i: list(slices) if mig else [] for i in range(gpus)}
        self.apps = ""
        self.health = {i: ("None", "No") for i in range(gpus)}
        self.diag = {}  # GPU index (or "all") -> diag output
        self.restore_fails = False
        self.restore_wrong = False
        self.fail_cmd = None  # a command prefix that exits 1 with no output
        self.calls = []
        self.timeouts = []
        self.slow = 0
        self.agent_state = "active"  # systemctl is-active output
        self.agent_cgroup = "/system.slice/buildkite-agent.service"
        self.stop_rc = 0
        self.start_rc = 0

    def __call__(self, cmd, timeout):
        self.calls.append(cmd)
        self.timeouts.append(timeout)
        if self.fail_cmd and cmd[:len(self.fail_cmd)] == self.fail_cmd:
            return 1, ""
        if self.slow:
            time.sleep(self.slow)
        if cmd[:2] == ["nvidia-smi", "--query-compute-apps=pid,process_name"]:
            return 0, self.apps
        if cmd[:2] == ["nvidia-smi",
                       "--query-gpu=index,gpu_recovery_action,remapped_rows.failure"]:
            return 0, "".join(f"{i}, {r}, {f}\n"
                              for i, (r, f) in self.health.items())
        if cmd[:2] == ["nvidia-smi", "--query-gpu=index,uuid,mig.mode.current"]:
            mode = "Enabled" if self.mig else "Disabled"
            return 0, "".join(f"{i}, GPU-{i}, {mode}\n" for i in self.layout)
        if cmd == ["nvidia-smi", "-L"]:
            out = ""
            for i, profiles in self.layout.items():
                out += f"GPU {i}: NVIDIA H200 (UUID: GPU-{i})\n"
                out += "".join(f"  MIG {p}     Device  {d}: (UUID: MIG-{i}-{d})\n"
                               for d, p in enumerate(profiles))
            return 0, out
        if cmd[:2] == ["nvidia-smi", "mig"]:
            gpu = int(cmd[cmd.index("-i") + 1])
            if cmd[2] in ("-dci", "-dgi"):
                if cmd[2] == "-dgi":
                    self.layout[gpu] = []
                return 0, ""
            if cmd[2] == "-cgi":
                wanted = cmd[3].split(",")
                if self.restore_fails and wanted != ["0"]:
                    return 1, "Insufficient resources"
                if self.restore_wrong and wanted != ["0"]:
                    wanted = wanted[:-1]
                self.layout[gpu] = ["7g.141gb" if p == "0" else p for p in wanted]
                return 0, ""
        if cmd[:3] == ["docker", "rm", "-f"]:
            return 0, ""
        if cmd[:2] == ["systemctl", "is-active"]:
            if self.agent_state == "active":
                return 0, "active\n"
            if self.agent_state in ("inactive", "failed", "deactivating"):
                return 3, f"{self.agent_state}\n"
            if self.agent_state == "activating":
                return 0, "activating\n"
            return 1, f"{self.agent_state}\n"
        if cmd[:4] == ["systemctl", "show", "-p", "ControlGroup"]:
            return 0, f"{self.agent_cgroup}\n"
        if cmd[:2] == ["systemctl", "stop"]:
            if self.stop_rc == 0:
                self.agent_state = "inactive"
            return self.stop_rc, "" if self.stop_rc == 0 else "stop failed\n"
        if cmd[:2] == ["systemctl", "start"]:
            if self.start_rc == 0:
                self.agent_state = "active"
            return self.start_rc, "" if self.start_rc == 0 else "start failed\n"
        if cmd[:2] == ["docker", "run"]:
            script = cmd[-1]
            key = int(script.rsplit(" -i ", 1)[1]) if " -i " in script else "all"
            out = self.diag.get(key, DIAG_PASS)
            if isinstance(out, tuple):
                return out
            return (1 if "Fail" in out else 0), out
        raise AssertionError(f"unexpected command: {cmd}")


class FakeDashboard:
    def __init__(self, desired):
        self.desired, self.posts = desired, []

    def __call__(self, method, path, body=None):
        if method == "GET":
            assert path == "/api/alerts/quarantine/desired?cluster=h200"
            return {"nodes": self.desired}
        assert method == "POST"
        assert path == f"/api/alerts/quarantine/{HOST}/applied"
        self.posts.append(body)
        return {}


def want(stage="resolving", actuator_state="drained", host=HOST,
         alert_id=7, host_locked=False, resolved_while_held=False,
         had_operator_pause=False):
    return {"host": host, "alertId": alert_id, "stage": stage,
            "reason": "Xid 79", "actuatorState": actuator_state,
            "hostLocked": host_locked, "resolvedWhileHeld": resolved_while_held,
            "hadOperatorPause": had_operator_pause}


@pytest.fixture()
def run(monkeypatch, tmp_path):
    mod = load_module("quarantine_check_host", "quarantine-check-host.py")
    monkeypatch.setattr(mod, "REPORT_URL", "https://dash.example/api/gpu/report")
    monkeypatch.setattr(mod, "HOST", HOST)
    monkeypatch.setattr(mod, "STATE_PATH", str(tmp_path / "check.json"))
    monkeypatch.setattr(mod, "MARKER_PATH", str(tmp_path / "quarantined.json"))
    monkeypatch.setattr(mod, "has_running_bootstrap", lambda: False)
    monkeypatch.setattr(mod.shutil, "which",
                        lambda name: "/usr/bin/docker" if name == "docker" else None)

    def go(host, dash, *argv):
        monkeypatch.setattr(mod, "run_cmd", host)
        monkeypatch.setattr(mod, "http_json", dash)
        return mod.main(list(argv))
    go.mod = mod
    go.tmp_path = tmp_path
    return go


def states(dash):
    return [p["state"] for p in dash.posts]


@pytest.mark.parametrize("desired", [
    [],
    [want(host="h200-ci-2")],
    [want(stage="would")],
    [want(stage="held")],
    [want(actuator_state="out")],
    [want(actuator_state="verified")],
    [want(resolved_while_held=True)],
])
def test_it_checks_only_its_own_drained_resolve(run, desired):
    host, dash = FakeHost(), FakeDashboard(desired)
    assert run(host, dash) == 0
    assert not any(c[0] in ("nvidia-smi", "docker") for c in host.calls)
    assert dash.posts == []


def test_a_host_without_mig_runs_one_diag_on_all_gpus(run):
    host, dash = FakeHost(mig=False), FakeDashboard([want()])
    assert run(host, dash) == 0
    assert states(dash) == ["verifying", "verified"]
    docker = [c for c in host.calls if c[0] == "docker"]
    # The image's entrypoint is nv-hostengine, so bash is set explicitly.
    assert docker == [
        ["docker", "rm", "-f", "vllm-quarantine-check"],
        ["docker", "run", "--rm", "--name", "vllm-quarantine-check",
         "--network", "none", "--gpus", "all", "--cap-add", "SYS_ADMIN",
         "--entrypoint", "bash", IMAGE, "-c",
         "nv-hostengine && sleep 3 && dcgmi diag -r 2"],
        ["docker", "rm", "-f", "vllm-quarantine-check"],
    ]
    assert not any(c[:2] == ["nvidia-smi", "mig"] for c in host.calls)


def test_a_mig_host_gets_every_gpu_whole_then_its_slices_back(run):
    # DCGM needs a privileged container with MIG on, which sees every GPU,
    # and refuses to run while any visible GPU is still sliced.
    host, dash = FakeHost(gpus=2), FakeDashboard([want()])
    assert run(host, dash) == 0
    assert states(dash) == ["verifying", "verified"]
    steps = [c[2:] if c[0] == "nvidia-smi" else ["diag", c[-1]]
             for c in host.calls
             if c[:2] in (["nvidia-smi", "mig"], ["docker", "run"])]
    slices = "1g.35gb,1g.35gb,1g.35gb,1g.35gb"
    assert steps == [
        ["-dci", "-i", "0"], ["-dgi", "-i", "0"], ["-cgi", "0", "-C", "-i", "0"],
        ["-dci", "-i", "1"], ["-dgi", "-i", "1"], ["-cgi", "0", "-C", "-i", "1"],
        ["diag", "nv-hostengine && sleep 3 && dcgmi diag -r 2 -i 0"],
        ["diag", "nv-hostengine && sleep 3 && dcgmi diag -r 2 -i 1"],
        ["-dci", "-i", "0"], ["-dgi", "-i", "0"], ["-cgi", slices, "-C", "-i", "0"],
        ["-dci", "-i", "1"], ["-dgi", "-i", "1"], ["-cgi", slices, "-C", "-i", "1"],
    ]
    [run_cmd] = [c for c in host.calls if c[:2] == ["docker", "run"]][:1]
    assert "--privileged" in run_cmd and "--cap-add" not in run_cmd
    assert host.layout == {0: ["1g.35gb"] * 4, 1: ["1g.35gb"] * 4}


def test_a_failed_diag_still_puts_the_slices_back(run):
    host, dash = FakeHost(gpus=2), FakeDashboard([want()])
    host.diag[1] = DIAG_FAIL
    assert run(host, dash) == 0
    assert states(dash) == ["verifying", "verify_failed"]
    assert dash.posts[-1]["observed"]["note"].startswith("GPU 1: ")
    assert "Fail - GPU 0" in dash.posts[-1]["observed"]["note"]
    assert host.layout == {0: ["1g.35gb"] * 4, 1: ["1g.35gb"] * 4}


def test_slices_that_dont_come_back_fail_the_check(run):
    host, dash = FakeHost(gpus=1), FakeDashboard([want()])
    host.restore_fails = True
    assert run(host, dash) == 0
    assert states(dash) == ["verifying", "verify_failed"]
    note = dash.posts[-1]["observed"]["note"]
    assert note.startswith("MIG layout not restored on GPU 0")


def test_a_gpu_needing_recovery_fails_before_any_diag(run):
    host, dash = FakeHost(), FakeDashboard([want()])
    host.health[1] = ("Reset", "No")
    assert run(host, dash) == 0
    assert dash.posts[-1] == {"alertId": 7, "state": "verify_failed", "observed": {
        "note": "a GPU needs recovery or is out of spare memory rows: 1, Reset, No"}}
    assert not any(c[0] == "docker" for c in host.calls)


def test_unsupported_health_fields_are_not_faults(run):
    host, dash = FakeHost(mig=False), FakeDashboard([want()])
    host.health = {0: ("[N/A]", "[N/A]"), 1: ("None", "No")}
    assert run(host, dash) == 0
    assert states(dash)[-1] == "verified"


def test_a_gpu_still_in_use_fails_the_check(run):
    host, dash = FakeHost(), FakeDashboard([want()])
    host.apps = "4242, python3\n"
    assert run(host, dash) == 0
    assert dash.posts[-1]["observed"]["note"] == "a GPU is still in use: 4242, python3"


def test_mixed_mig_modes_fail_the_check(run, monkeypatch):
    host, dash = FakeHost(), FakeDashboard([want()])
    real = host.__call__

    def mixed(cmd, timeout):
        if cmd[:2] == ["nvidia-smi", "--query-gpu=index,uuid,mig.mode.current"]:
            return 0, "0, GPU-0, Enabled\n1, GPU-1, Disabled\n"
        return real(cmd, timeout)
    assert run(mixed, dash) == 0
    assert dash.posts[-1]["observed"]["note"] == (
        "some GPUs have MIG on and some off; fix the layout by hand")


def test_a_command_that_times_out_fails_the_check(run, monkeypatch):
    host, dash = FakeHost(gpus=1), FakeDashboard([want()])
    real = host.__call__

    def hangs(cmd, timeout):
        if cmd[0] == "docker":
            raise TimeoutError(f"{cmd[0]} timed out after {timeout}s")
        return real(cmd, timeout)
    assert run(hangs, dash) == 0
    assert dash.posts[-1]["observed"]["note"] == "GPU 0: docker timed out after 1800s"
    assert host.layout == {0: ["1g.35gb"] * 4}


def test_the_check_keeps_reporting_while_it_runs(run, monkeypatch):
    monkeypatch.setattr(run.mod, "HEARTBEAT_SECONDS", 0.01)
    host, dash = FakeHost(gpus=1), FakeDashboard([want()])
    host.slow = 0.005
    assert run(host, dash) == 0
    assert states(dash)[-1] == "verified"
    assert states(dash).count("verifying") >= 3


def test_level_0_returns_without_a_check(run, monkeypatch):
    monkeypatch.setattr(run.mod, "VERIFY_LEVEL", "0")
    host, dash = FakeHost(), FakeDashboard([want()])
    assert run(host, dash) == 0
    assert not any(c[0] in ("nvidia-smi", "docker") for c in host.calls)
    assert host.agent_state == "inactive"
    assert dash.posts == [{"alertId": 7, "state": "verified",
                           "observed": {"note": "QUARANTINE_VERIFY_LEVEL=0"}}]


def test_dry_run_changes_nothing(run, capsys):
    host, dash = FakeHost(), FakeDashboard([want()])
    assert run(host, dash, "--dry-run") == 0
    assert host.calls == [] and dash.posts == []
    assert f"DRY RUN: would run the return check on {HOST}" in capsys.readouterr().out


def test_a_dashboard_outage_runs_nothing(run):
    host = FakeHost()

    def down(method, path, body=None):
        raise urllib.error.URLError("connection refused")
    assert run(host, down) == 1
    assert host.calls == []


def test_a_host_without_mig_runs_exactly_these_commands(run):
    host, dash = FakeHost(mig=False), FakeDashboard([want()])
    assert run(host, dash) == 0
    non_sys = [(c, t) for c, t in zip(host.calls, host.timeouts) if c[0] != "systemctl"]
    assert [c for c, _ in non_sys[:3]] == [
        ["nvidia-smi", "--query-compute-apps=pid,process_name", "--format=csv,noheader"],
        ["nvidia-smi", "--query-gpu=index,gpu_recovery_action,remapped_rows.failure",
         "--format=csv,noheader"],
        ["nvidia-smi", "--query-gpu=index,uuid,mig.mode.current",
         "--format=csv,noheader"],
    ]
    assert [t for _, t in non_sys] == [120, 120, 120, 120, 1800, 120]
    assert dash.posts[0] == {"alertId": 7, "state": "verifying",
                             "observed": {"phase": "Started"}}


def test_slices_are_recreated_as_compute_instances_too(run):
    host, dash = FakeHost(gpus=1), FakeDashboard([want()])
    assert run(host, dash) == 0
    assert host.calls[-2] == ["nvidia-smi", "mig", "-cgi",
                              "1g.35gb,1g.35gb,1g.35gb,1g.35gb", "-C", "-i", "0"]


def test_a_failed_mig_command_names_itself(run):
    host, dash = FakeHost(gpus=1), FakeDashboard([want()])
    host.fail_cmd = ["nvidia-smi", "mig", "-dci"]
    assert run(host, dash) == 0
    assert dash.posts[-1]["observed"]["note"] == (
        "MIG layout not restored on GPU 0: nvidia-smi mig -dci failed: no output")


def test_a_diag_that_exits_0_but_reports_a_fail_fails(run):
    host, dash = FakeHost(mig=False), FakeDashboard([want()])
    host.diag["all"] = (0, "a\nb\n| pcie | Fail |\nd\n")
    assert run(host, dash) == 0
    assert dash.posts[-1]["observed"]["note"] == "b / | pcie | Fail | / d"


def test_a_diag_with_no_output_says_so(run):
    host, dash = FakeHost(mig=False), FakeDashboard([want()])
    host.diag["all"] = (1, "")
    assert run(host, dash) == 0
    assert dash.posts[-1]["observed"]["note"] == "no output"


def test_out_of_spare_rows_fails_and_every_bad_gpu_is_named(run):
    host, dash = FakeHost(), FakeDashboard([want()])
    host.health = {0: ("None", "Yes"), 1: ("Reset", "No")}
    assert run(host, dash) == 0
    assert dash.posts[-1]["observed"]["note"] == (
        "a GPU needs recovery or is out of spare memory rows: "
        "0, None, Yes / 1, Reset, No")


def test_every_gpu_whose_slices_dont_come_back_is_named(run):
    host, dash = FakeHost(gpus=2), FakeDashboard([want()])
    host.restore_fails = True
    assert run(host, dash) == 0
    assert dash.posts[-1]["observed"]["note"] == (
        "MIG layout not restored on GPU 0: nvidia-smi mig -cgi failed: "
        "Insufficient resources / GPU 1: nvidia-smi mig -cgi failed: "
        "Insufficient resources")


def test_a_failure_making_whole_gpus_still_restores_every_gpu(run):
    host, dash = FakeHost(gpus=2), FakeDashboard([want()])
    real = host.__call__

    def second_fails(cmd, timeout):
        if cmd[:4] == ["nvidia-smi", "mig", "-cgi", "0"] and cmd[-1] == "1":
            return 1, "In use by another client"
        return real(cmd, timeout)
    assert run(second_fails, dash) == 0
    assert dash.posts[-1]["observed"]["note"] == (
        "nvidia-smi mig -cgi failed: In use by another client")
    assert not any(c[:2] == ["docker", "run"] for c in host.calls)
    assert host.layout == {0: ["1g.35gb"] * 4, 1: ["1g.35gb"] * 4}


def test_a_layout_that_comes_back_different_fails(run):
    host, dash = FakeHost(gpus=2), FakeDashboard([want()])
    host.restore_wrong = True
    assert run(host, dash) == 0
    assert dash.posts[-1]["observed"]["note"] == "MIG layout not restored on GPU 0, 1"


def test_every_failed_gpu_is_named(run):
    host, dash = FakeHost(gpus=2), FakeDashboard([want()])
    host.diag[0] = (1, "bad 0")
    host.diag[1] = (1, "bad 1")
    assert run(host, dash) == 0
    assert dash.posts[-1]["observed"]["note"] == "GPU 0: bad 0 / GPU 1: bad 1"


def test_a_long_note_is_cut_to_300_characters(run):
    host, dash = FakeHost(mig=False), FakeDashboard([want()])
    host.diag["all"] = (1, "x" * 400)
    assert run(host, dash) == 0
    assert dash.posts[-1]["observed"]["note"] == "x" * 300


def test_a_crash_inside_the_check_fails_it(run):
    host, dash = FakeHost(), FakeDashboard([want()])
    host.apps = None  # .strip() on None raises AttributeError
    assert run(host, dash) == 0
    assert dash.posts[-1]["state"] == "verify_failed"
    assert dash.posts[-1]["observed"]["note"].startswith("check crashed: ")


def test_heartbeats_say_the_check_is_running(run, monkeypatch):
    monkeypatch.setattr(run.mod, "HEARTBEAT_SECONDS", 0.01)
    host, dash = FakeHost(gpus=1), FakeDashboard([want()])
    host.slow = 0.005
    assert run(host, dash) == 0
    assert dash.posts[1] == {"alertId": 7, "state": "verifying",
                             "observed": {"phase": "Running"}}


@pytest.mark.parametrize("level", ["2", "0"])
def test_a_lost_post_fails_the_run(run, monkeypatch, level):
    monkeypatch.setattr(run.mod, "VERIFY_LEVEL", level)
    host = FakeHost(mig=False)
    real = FakeDashboard([want()])

    def posts_fail(method, path, body=None):
        if method == "POST":
            raise urllib.error.URLError("connection refused")
        return real(method, path, body)
    assert run(host, posts_fail) == 1


def test_a_missing_url_fails_without_calling_anything(run, monkeypatch):
    monkeypatch.setattr(run.mod, "REPORT_URL", "")
    host, dash = FakeHost(), FakeDashboard([want()])
    assert run(host, dash) == 1
    assert host.calls == [] and dash.posts == []


def test_run_cmd_returns_output_and_times_out(run):
    assert run.mod.run_cmd(["sh", "-c", "echo out; echo err >&2; exit 3"], 5) == (
        3, "out\nerr\n")
    with pytest.raises(TimeoutError, match="^sleep timed out after 0.2s$"):
        run.mod.run_cmd(["sleep", "5"], 0.2)


def test_settings_come_from_the_environment(monkeypatch):
    for name in ("GPU_REPORT_URL", "GPU_REPORT_SECRET", "QUARANTINE_CLUSTER",
                 "QUARANTINE_HOST", "QUARANTINE_VERIFY_LEVEL",
                 "QUARANTINE_VERIFY_IMAGE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("socket.gethostname", lambda: "Mithril-H200-1.ib.example")
    mod = load_module("check_defaults", "quarantine-check-host.py")
    assert (mod.REPORT_URL, mod.REPORT_SECRET, mod.CLUSTER, mod.HOST,
            mod.VERIFY_LEVEL, mod.VERIFY_IMAGE) == (
        "", "", "h200", "mithril-h200-1", "2", IMAGE)
    env = {"GPU_REPORT_URL": "u", "GPU_REPORT_SECRET": "s",
           "QUARANTINE_CLUSTER": "c", "QUARANTINE_HOST": "h",
           "QUARANTINE_VERIFY_LEVEL": "3", "QUARANTINE_VERIFY_IMAGE": "i"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    mod = load_module("check_env", "quarantine-check-host.py")
    assert (mod.REPORT_URL, mod.REPORT_SECRET, mod.CLUSTER, mod.HOST,
            mod.VERIFY_LEVEL, mod.VERIFY_IMAGE) == ("u", "s", "c", "h", "3", "i")


class FakeResponse:
    def __init__(self, raw):
        self.raw = raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.raw


def test_requests_carry_the_reporter_secret(run, monkeypatch):
    monkeypatch.setattr(run.mod, "REPORT_SECRET", "dash-secret")
    sent = []

    def urlopen(req, timeout):
        sent.append((req, timeout))
        return FakeResponse(b"" if req.get_method() == "POST" else b'{"a": 1}')
    monkeypatch.setattr(run.mod.urllib.request, "urlopen", urlopen)
    assert run.mod.http_json("GET", "/api/x") == {"a": 1}
    assert run.mod.http_json("POST", "/api/y", {"b": 2}) == {}
    (get, timeout), (post, _) = sent
    assert (get.full_url, get.data, timeout) == ("https://dash.example/api/x", None, 15)
    assert get.headers == {"Content-type": "application/json",
                           "Authorization": "Bearer dash-secret"}
    assert post.data == b'{"b": 2}'


def test_heartbeats_come_well_inside_the_workers_10_minute_stuck_timer():
    mod = load_module("check_beat", "quarantine-check-host.py")
    assert 0 < mod.HEARTBEAT_SECONDS <= 120


def test_a_long_crash_note_is_cut_to_300_characters(run):
    dash = FakeDashboard([want()])

    def crashes(cmd, timeout):
        if cmd[:2] == ["systemctl", "is-active"]:
            return 3, "inactive\n"
        raise ValueError("x" * 400)
    assert run(crashes, dash) == 0
    assert dash.posts[-1]["observed"]["note"] == ("check crashed: " + "x" * 400)[:300]


def test_a_lost_result_is_sent_again_on_the_next_run(run):
    host = FakeHost(gpus=1)
    real = FakeDashboard([want()])
    lost = []

    def last_post_fails(method, path, body=None):
        if method == "POST" and body["state"] != "verifying":
            lost.append(body)
            raise urllib.error.URLError("connection refused")
        return real(method, path, body)
    assert run(host, last_post_fails) == 1
    calls = len(host.calls)
    # The dashboard still says verifying; the next run sends the result
    # without checking again.
    dash = FakeDashboard([want(actuator_state="verifying")])
    assert run(host, dash) == 0
    assert dash.posts == lost == [{"alertId": 7, "state": "verified", "observed": {}}]
    assert len(host.calls) == calls


def test_a_check_cut_off_midway_fails_so_the_host_isnt_stuck(run):
    host = FakeHost(gpus=1)
    real = FakeDashboard([want()])

    def dies(cmd, timeout):
        if cmd[0] == "docker":
            raise KeyboardInterrupt  # the host rebooting mid-check
        return host(cmd, timeout)
    with pytest.raises(KeyboardInterrupt):
        run(dies, real)
    dash = FakeDashboard([want(actuator_state="verifying")])
    assert run(host, dash) == 0
    assert dash.posts == [{"alertId": 7, "state": "verify_failed", "observed": {
        "note": "the check was cut off before it finished (host restart?); "
                "check the MIG layout with nvidia-smi -L before resolving again"}}]


@pytest.mark.parametrize("saved", [None, "{not json", '{"alertId": 8, "result": null}'])
def test_verifying_without_this_episodes_state_is_a_cut_off_check(run, saved):
    # Only this host's check moves its episode to verifying, so missing,
    # unreadable or another episode's state means the check was cut off.
    if saved is not None:
        with open(run.mod.STATE_PATH, "w") as f:
            f.write(saved)
    host, dash = FakeHost(), FakeDashboard([want(actuator_state="verifying")])
    assert run(host, dash) == 0
    assert host.calls == []
    assert dash.posts == [{"alertId": 7, "state": "verify_failed",
                           "observed": {"note": run.mod.INTERRUPTED}}]


def test_no_gpu_is_touched_until_the_dashboard_has_verifying(run):
    host = FakeHost(gpus=1)

    def posts_fail(method, path, body=None):
        if method == "POST":
            raise urllib.error.URLError("connection refused")
        return {"nodes": [want()]}
    assert run(host, posts_fail) == 1
    assert not any(c[0] in ("nvidia-smi", "docker") for c in host.calls)


def test_a_timed_out_diag_has_its_container_removed_before_slices_return(run):
    host, dash = FakeHost(gpus=1), FakeDashboard([want()])
    real = host.__call__

    def hangs(cmd, timeout):
        if cmd[:2] == ["docker", "run"]:
            host.calls.append(cmd)
            raise TimeoutError("docker timed out after 1800s")
        return real(cmd, timeout)
    assert run(hangs, dash) == 0
    after_run = host.calls[host.calls.index(next(
        c for c in host.calls if c[:2] == ["docker", "run"])) + 1:]
    assert after_run[0] == ["docker", "rm", "-f", "vllm-quarantine-check"]
    assert host.layout == {0: ["1g.35gb"] * 4}


def test_a_failed_container_removal_doesnt_stop_the_restore(run):
    host, dash = FakeHost(gpus=1), FakeDashboard([want()])
    real = host.__call__

    def rm_hangs(cmd, timeout):
        if cmd[:2] == ["docker", "rm"]:
            raise TimeoutError("docker timed out after 120s")
        return real(cmd, timeout)
    assert run(rm_hangs, dash) == 0
    assert dash.posts[-1]["state"] == "verified"
    assert host.layout == {0: ["1g.35gb"] * 4}


def test_state_is_replaced_whole_never_written_in_place(run, monkeypatch):
    replaced = []
    real_replace = run.mod.os.replace
    monkeypatch.setattr(run.mod.os, "replace",
                        lambda a, b: (replaced.append(b), real_replace(a, b)))
    run.mod.save_state(7, ["verified", {}])
    assert replaced == [run.mod.STATE_PATH]
    assert run.mod.load_state() == {"alertId": 7, "result": ["verified", {}]}


def test_a_new_resolve_of_the_same_episode_checks_again(run):
    host = FakeHost(mig=False)
    host.diag["all"] = (1, "Fail")
    assert run(host, FakeDashboard([want()])) == 0
    host.diag["all"] = DIAG_PASS
    dash = FakeDashboard([want()])
    assert run(host, dash) == 0
    assert [p["state"] for p in dash.posts] == ["verifying", "verified"]


def test_any_error_during_a_gpus_diag_still_puts_its_slices_back(run):
    host, dash = FakeHost(gpus=1), FakeDashboard([want()])
    real = host.__call__

    def exec_fails(cmd, timeout):
        if cmd[0] == "docker":
            raise OSError("exec format error")
        return real(cmd, timeout)
    assert run(exec_fails, dash) == 0
    assert dash.posts[-1]["observed"]["note"] == "GPU 0: exec format error"
    assert host.layout == {0: ["1g.35gb"] * 4}


def test_no_docker_fails_before_any_slice_is_touched(run, monkeypatch):
    monkeypatch.setattr(run.mod.shutil, "which", lambda name: None)
    host, dash = FakeHost(gpus=1), FakeDashboard([want()])
    assert run(host, dash) == 0
    assert dash.posts[-1]["observed"]["note"] == "docker is not installed"
    assert not any(c[:2] == ["nvidia-smi", "mig"] for c in host.calls)


def test_its_state_lives_in_the_units_state_directory():
    mod = load_module("check_paths", "quarantine-check-host.py")
    assert mod.STATE_PATH == "/var/lib/gpu-reporter/quarantine-check.json"
    unit = (load_module.__globals__["SCRIPTS_DIR"]
            / "quarantine-check-host.service").read_text()
    assert "StateDirectory=gpu-reporter" in unit


def test_a_result_that_still_cant_be_sent_fails_the_run(run):
    host = FakeHost(gpus=1)
    assert run(host, FakeDashboard([want()])) == 0

    def posts_fail(method, path, body=None):
        if method == "POST":
            raise urllib.error.URLError("connection refused")
        return {"nodes": [want(actuator_state="verifying")]}
    assert run(host, posts_fail) == 1


def test_clear_mig_tolerates_already_empty_gpu_during_restore(run):
    host, dash = FakeHost(gpus=1), FakeDashboard([want()])
    real = host.__call__
    dci_calls = 0

    def empty_on_restore(cmd, timeout):
        nonlocal dci_calls
        if cmd[:3] == ["nvidia-smi", "mig", "-dci"]:
            dci_calls += 1
            if dci_calls == 2:
                return 1, "No compute instances found."
        return real(cmd, timeout)

    assert run(empty_on_restore, dash) == 0
    assert states(dash) == ["verifying", "verified"]
    assert host.layout == {0: ["1g.35gb"] * 4}


def test_transient_heartbeat_error_does_not_fail_successful_final_post(monkeypatch):
    mod = load_module("check_hb_ok", "quarantine-check-host.py")
    calls = []

    def fake_http(method, path, body=None):
        calls.append(body["state"])
        if len(calls) == 1:
            raise urllib.error.URLError("transient 502")
        return {"ok": True}

    monkeypatch.setattr(mod, "http_json", fake_http)
    rep = mod.Reporter(7)
    assert rep.post("verifying", {"phase": "Running"}) is False
    assert rep.ok is False
    assert rep.post("verified", {}) is True
    assert rep.ok is True


# ---------- Persistent on-host quarantine marker ----------

def read_marker(run):
    with open(run.mod.MARKER_PATH) as f:
        return json.load(f)


def test_marker_full_lifecycle_lock_stop_verify_and_release(run, monkeypatch):
    host = FakeHost(mig=False)
    marker_path = run.mod.MARKER_PATH
    bootstraps = {"running": True}
    monkeypatch.setattr(run.mod, "has_running_bootstrap", lambda: bootstraps["running"])

    # 1. quarantining + out: writes marker atomically and posts locked; does not stop running jobs.
    replaced = []
    real_replace = run.mod.os.replace
    monkeypatch.setattr(run.mod.os, "replace",
                        lambda a, b: (replaced.append(b), real_replace(a, b)))
    dash = FakeDashboard([want(stage="quarantining", actuator_state="out", host_locked=False)])
    assert run(host, dash) == 0
    assert replaced == [marker_path]
    m = read_marker(run)
    assert m["alertId"] == 7
    assert m["host"] == HOST
    assert m["reason"] == "Xid 79"
    assert m["restartOnRelease"] is True
    assert (os.stat(marker_path).st_mode & 0o777) == 0o644
    assert host.agent_state == "active"

    # Even with no local bootstrap running, actuator_state="out" must NOT stop buildkite-agent.
    bootstraps["running"] = False
    dash_out_idle = FakeDashboard([want(stage="quarantining", actuator_state="out", host_locked=True)])
    assert run(host, dash_out_idle) == 0
    assert host.agent_state == "active"
    assert dash_out_idle.posts == []
    bootstraps["running"] = True
    assert dash.posts == [{
        "alertId": 7,
        "state": "locked",
        "observed": {
            "markerPath": marker_path,
            "agentActive": True,
            "restartOnRelease": True,
        },
    }]

    # 2. drained in Buildkite while a local bootstrap still runs: waits without stopping or re-posting locked.
    dash2 = FakeDashboard([want(stage="quarantining", actuator_state="drained", host_locked=True)])
    assert run(host, dash2) == 0
    assert host.agent_state == "active"
    assert dash2.posts == []

    # 3. local bootstrap finished: restartOnRelease=True is already persisted BEFORE stopping buildkite-agent.
    stop_seen_marker = {}
    real_host = host.__call__

    def capture_stop(cmd, timeout):
        if cmd[:2] == ["systemctl", "stop"]:
            stop_seen_marker.update(read_marker(run))
        return real_host(cmd, timeout)

    bootstraps["running"] = False
    dash3 = FakeDashboard([want(stage="quarantining", actuator_state="drained", host_locked=True)])
    assert run(capture_stop, dash3) == 0
    assert stop_seen_marker["restartOnRelease"] is True
    assert host.agent_state == "inactive"
    assert dash3.posts == []

    # 4. quarantined + drained + inactive: idempotent no-op.
    calls_before = len(host.calls)
    dash4 = FakeDashboard([want(stage="quarantined", actuator_state="drained", host_locked=True)])
    assert run(host, dash4) == 0
    assert not any(c[:2] == ["systemctl", "stop"] for c in host.calls[calls_before:])
    assert dash4.posts == []

    # 5. resolving + drained: runs diag; failed check keeps marker on disk.
    host.diag["all"] = DIAG_FAIL
    dash5 = FakeDashboard([want(stage="resolving", actuator_state="drained", host_locked=True)])
    assert run(host, dash5) == 0
    assert states(dash5) == ["verifying", "verify_failed"]
    assert os.path.exists(marker_path)
    assert host.agent_state == "inactive"

    # 6. resolving + drained passes: posts verified, still keeps marker until returned.
    host.diag["all"] = DIAG_PASS
    dash6 = FakeDashboard([want(stage="resolving", actuator_state="drained", host_locked=True)])
    assert run(host, dash6) == 0
    assert states(dash6) == ["verifying", "verified"]
    assert os.path.exists(marker_path)
    assert host.agent_state == "inactive"

    # 7. resolving + returned: deletes marker and starts buildkite-agent.
    dash7 = FakeDashboard([want(stage="resolving", actuator_state="returned", host_locked=True)])
    assert run(host, dash7) == 0
    assert not os.path.exists(marker_path)
    assert host.agent_state == "active"
    assert dash7.posts == []

    # 8. Next idle tick with no marker: does not call systemctl start again.
    calls_after = len(host.calls)
    assert run(host, FakeDashboard([])) == 0
    assert host.calls[calls_after:] == []


def test_pre_stopped_agent_is_not_started_on_release(run):
    host = FakeHost(mig=False)
    host.agent_state = "inactive"
    dash = FakeDashboard([want(stage="quarantining", actuator_state="drained", host_locked=False)])
    assert run(host, dash) == 0
    assert read_marker(run)["restartOnRelease"] is False
    assert not any(c[:2] == ["systemctl", "stop"] for c in host.calls)
    assert dash.posts[0]["observed"]["agentActive"] is False

    # Episode closes (absent from desired): removes marker but leaves agent stopped.
    assert run(host, FakeDashboard([])) == 0
    assert not os.path.exists(run.mod.MARKER_PATH)
    assert not os.path.exists(run.mod.release_pending_path())
    assert host.agent_state == "inactive"
    assert not any(c[:2] == ["systemctl", "start"] for c in host.calls)


def test_re_quarantine_before_release_preserves_restart_on_release(run):
    host = FakeHost(mig=False)
    assert run(host, FakeDashboard([
        want(stage="quarantining", actuator_state="drained", alert_id=7, host_locked=False)
    ])) == 0
    assert read_marker(run)["restartOnRelease"] is True
    assert host.agent_state == "inactive"

    # Episode 8 arrives before episode 7's marker was cleared.
    dash8 = FakeDashboard([
        want(stage="quarantining", actuator_state="drained", alert_id=8, host_locked=False)
    ])
    assert run(host, dash8) == 0
    m = read_marker(run)
    assert m["alertId"] == 8
    assert m["restartOnRelease"] is True
    assert dash8.posts[0]["alertId"] == 8
    assert dash8.posts[0]["state"] == "locked"


def test_reboot_during_drain_still_restarts_agent_on_release(run):
    host = FakeHost(mig=False)
    # 1. Agent was active during initial quarantining + out; marker records restartOnRelease=True.
    dash1 = FakeDashboard([want(stage="quarantining", actuator_state="out", host_locked=False)])
    assert run(host, dash1) == 0
    assert read_marker(run)["restartOnRelease"] is True
    assert host.agent_state == "active"

    # 2. Host reboots before explicit stop; systemd ConditionPathExists keeps agent inactive.
    host.agent_state = "inactive"
    dash2 = FakeDashboard([want(stage="quarantining", actuator_state="drained", host_locked=True)])
    assert run(host, dash2) == 0
    assert read_marker(run)["restartOnRelease"] is True
    assert not any(c[:2] == ["systemctl", "stop"] for c in host.calls)

    # 3. Release removes marker and starts the agent because quarantine owned keeping it down.
    assert run(host, FakeDashboard([])) == 0
    assert not os.path.exists(run.mod.MARKER_PATH)
    assert host.agent_state == "active"


def test_resolving_while_draining_still_enforces_marker_and_stops_before_diag(run, monkeypatch):
    host = FakeHost(mig=False)
    bootstraps = {"running": True}
    monkeypatch.setattr(run.mod, "has_running_bootstrap", lambda: bootstraps["running"])

    # Operator resolves while Buildkite is still draining: marker is written, no diag or lock POST.
    dash_out = FakeDashboard([want(stage="resolving", actuator_state="out", host_locked=False)])
    assert run(host, dash_out) == 0
    assert os.path.exists(run.mod.MARKER_PATH)
    assert read_marker(run)["restartOnRelease"] is True
    assert host.agent_state == "active"
    assert dash_out.posts == []
    assert not any(c[0] in ("nvidia-smi", "docker") for c in host.calls)

    # Buildkite reports drained while a local bootstrap still runs: wait, do not stop or run diag.
    dash_busy = FakeDashboard([want(stage="resolving", actuator_state="drained", host_locked=False)])
    assert run(host, dash_busy) == 0
    assert host.agent_state == "active"
    assert dash_busy.posts == []
    assert not any(c[0] in ("nvidia-smi", "docker") for c in host.calls)

    # Once local bootstrap exits: stop agent BEFORE running diag, and keep marker until returned.
    bootstraps["running"] = False
    dash_ready = FakeDashboard([want(stage="resolving", actuator_state="drained", host_locked=False)])
    assert run(host, dash_ready) == 0
    assert host.agent_state == "inactive"
    assert os.path.exists(run.mod.MARKER_PATH)
    assert states(dash_ready) == ["verifying", "verified"]
    stop_idx = next(i for i, c in enumerate(host.calls) if c[:2] == ["systemctl", "stop"])
    gpu_idx = next(i for i, c in enumerate(host.calls) if c[0] in ("nvidia-smi", "docker"))
    assert stop_idx < gpu_idx


def test_resolved_while_held_never_locks_or_stops_agent(run):
    host = FakeHost(mig=False)
    dash = FakeDashboard([
        want(stage="resolving", actuator_state="drained", resolved_while_held=True)
    ])
    assert run(host, dash) == 0
    assert not os.path.exists(run.mod.MARKER_PATH)
    assert host.agent_state == "active"
    assert host.calls == []
    assert dash.posts == []


def test_failed_start_on_release_recovers_on_next_tick_and_across_re_quarantine(run):
    host = FakeHost(mig=False)
    host.agent_state = "inactive"
    run.mod.write_marker({"alertId": 7, "restartOnRelease": True})
    pending = run.mod.release_pending_path()

    # Tick 1: marker is removed, systemctl start fails -> exits 1, release-pending stays on disk.
    host.start_rc = 1
    assert run(host, FakeDashboard([])) == 1
    assert not os.path.exists(run.mod.MARKER_PATH)
    assert os.path.exists(pending)
    assert host.agent_state == "inactive"

    # Tick 2: transient failure clears -> retries systemctl start, removes release-pending, exits 0.
    host.start_rc = 0
    assert run(host, FakeDashboard([])) == 0
    assert not os.path.exists(pending)
    assert host.agent_state == "active"

    # Tick 3: steady state no-op.
    calls_before = len(host.calls)
    assert run(host, FakeDashboard([])) == 0
    assert host.calls[calls_before:] == []

    # Re-quarantine arriving while release-pending exists preserves restartOnRelease=True.
    host.agent_state = "inactive"
    run.mod.write_marker({"alertId": 8, "restartOnRelease": True})
    host.start_rc = 1
    assert run(host, FakeDashboard([])) == 1
    assert os.path.exists(pending)
    dash9 = FakeDashboard([want(stage="quarantining", actuator_state="drained", alert_id=9, host_locked=False)])
    assert run(host, dash9) == 0
    assert read_marker(run)["restartOnRelease"] is True
    assert not os.path.exists(pending)


def test_marker_fails_closed_on_dashboard_outage_and_corrupt_marker(run):
    host = FakeHost(mig=False)
    assert run(host, FakeDashboard([
        want(stage="quarantining", actuator_state="drained", host_locked=False)
    ])) == 0
    assert os.path.exists(run.mod.MARKER_PATH)
    assert host.agent_state == "inactive"

    # Dashboard outage never removes marker or starts agent.
    def down(method, path, body=None):
        raise urllib.error.URLError("down")

    assert run(host, down) == 1
    assert os.path.exists(run.mod.MARKER_PATH)
    assert host.agent_state == "inactive"

    # Corrupt marker on release fails closed instead of guessing stoppedByQuarantine.
    with open(run.mod.MARKER_PATH, "w") as f:
        f.write("{corrupt")
    assert run(host, FakeDashboard([])) == 1
    assert os.path.exists(run.mod.MARKER_PATH)
    assert host.agent_state == "inactive"

    # Non-object JSON also fails closed.
    with open(run.mod.MARKER_PATH, "w") as f:
        f.write("[]")
    assert run(host, FakeDashboard([])) == 1
    assert os.path.exists(run.mod.MARKER_PATH)
    assert host.agent_state == "inactive"


def test_marker_dry_run_changes_nothing_on_lock_or_release(run, capsys):
    host = FakeHost(mig=False)
    dash = FakeDashboard([want(stage="quarantining", actuator_state="drained", host_locked=False)])
    assert run(host, dash, "--dry-run") == 0
    assert not os.path.exists(run.mod.MARKER_PATH)
    assert host.calls == [] and dash.posts == []
    assert "DRY RUN:" in capsys.readouterr().out

    # Pre-existing marker is untouched on dry-run release.
    run.mod.write_marker({"alertId": 7, "stoppedByQuarantine": True})
    host.agent_state = "inactive"
    assert run(host, FakeDashboard([]), "--dry-run") == 0
    assert os.path.exists(run.mod.MARKER_PATH)
    assert host.agent_state == "inactive"
    assert "DRY RUN: would release quarantine marker" in capsys.readouterr().out


def test_marker_errors_propagate_loudly(run):
    host = FakeHost(mig=False)
    # systemctl is-active unexpected output fails loudly.
    host.agent_state = "unknown-error"
    assert run(host, FakeDashboard([
        want(stage="quarantining", actuator_state="drained", host_locked=False)
    ])) == 1

    # systemctl stop failure returns 1 (marker stays on disk).
    host.agent_state = "active"
    host.stop_rc = 1
    assert run(host, FakeDashboard([
        want(stage="quarantining", actuator_state="drained", host_locked=True)
    ])) == 1
    assert os.path.exists(run.mod.MARKER_PATH)

    # POST locked failure returns 1 (marker stays on disk).
    host.stop_rc = 0
    host.agent_state = "inactive"
    real = FakeDashboard([want(stage="quarantining", actuator_state="drained", host_locked=False)])

    def post_fails(method, path, body=None):
        if method == "POST":
            raise urllib.error.URLError("502")
        return real(method, path, body)

    assert run(host, post_fails) == 1
    assert os.path.exists(run.mod.MARKER_PATH)

    # systemctl start failure on release returns 1.
    run.mod.write_marker({"alertId": 7, "stoppedByQuarantine": True})
    host.start_rc = 1
    assert run(host, FakeDashboard([])) == 1


@pytest.mark.parametrize("stage", ["would", "held"])
def test_stale_marker_is_released_when_only_would_or_held_exists(run, stage):
    host = FakeHost(mig=False)
    host.agent_state = "inactive"
    run.mod.write_marker({"alertId": 5, "stoppedByQuarantine": True})
    assert run(host, FakeDashboard([want(stage=stage, alert_id=6)])) == 0
    assert not os.path.exists(run.mod.MARKER_PATH)
    assert host.agent_state == "active"


def test_has_running_bootstrap_reads_agent_cgroup_and_ignores_near_misses(monkeypatch, tmp_path):
    mod = load_module("check_bootstrap", "quarantine-check-host.py")
    cg_root = tmp_path / "cgroup"
    proc_root = tmp_path / "proc"
    cg_dir = cg_root / "system.slice" / "buildkite-agent.service"
    cg_dir.mkdir(parents=True)
    monkeypatch.setattr(mod, "CGROUP_ROOT", str(cg_root))
    monkeypatch.setattr(mod, "PROC_ROOT", str(proc_root))
    monkeypatch.setattr(mod, "run_cmd", lambda cmd, timeout: (0, "/system.slice/buildkite-agent.service\n"))

    def write_proc(pid, argv):
        d = proc_root / str(pid)
        d.mkdir(parents=True, exist_ok=True)
        (d / "cmdline").write_bytes(b"\x00".join(a.encode() for a in argv) + b"\x00")

    # Main agent process + unrelated vim command with near-miss args + exited PID 999 -> False.
    write_proc(100, ["/usr/bin/buildkite-agent", "start"])
    write_proc(101, ["/usr/bin/vim", "buildkite-agent", "bootstrap"])
    (cg_dir / "cgroup.procs").write_text("100\n101\n999\n")
    assert mod.has_running_bootstrap() is False

    # Actual bootstrap child in the agent's cgroup -> True.
    write_proc(102, ["/usr/bin/buildkite-agent", "bootstrap"])
    (cg_dir / "cgroup.procs").write_text("100\n102\n")
    assert mod.has_running_bootstrap() is True

    # Missing cgroup.procs raises (fail closed: never stop on incomplete cgroup inspection).
    (cg_dir / "cgroup.procs").unlink()
    with pytest.raises(FileNotFoundError):
        mod.has_running_bootstrap()

    # PermissionError reading /proc/<pid>/cmdline raises (only FileNotFoundError/ProcessLookupError ignored).
    (cg_dir / "cgroup.procs").write_text("100\n")
    real_open = open

    def deny_cmdline(path, *args, **kwargs):
        if str(path).endswith("/100/cmdline"):
            raise PermissionError("permission denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", deny_cmdline)
    with pytest.raises(PermissionError):
        mod.has_running_bootstrap()
    monkeypatch.undo()
    monkeypatch.setattr(mod, "CGROUP_ROOT", str(cg_root))
    monkeypatch.setattr(mod, "PROC_ROOT", str(proc_root))

    # Empty ControlGroup output raises (fail closed: never treat active service as idle).
    (cg_root / "cgroup.procs").write_text("102\n")
    monkeypatch.setattr(mod, "run_cmd", lambda cmd, timeout: (0, "\n"))
    with pytest.raises(RuntimeError, match="empty"):
        mod.has_running_bootstrap()

    # systemctl show failure raises loudly (fail closed: never stop on inspection error).
    monkeypatch.setattr(mod, "run_cmd", lambda cmd, timeout: (1, "bus error"))
    with pytest.raises(RuntimeError, match="ControlGroup"):
        mod.has_running_bootstrap()


def test_bootstrap_inspection_error_prevents_stopping_agent(run, monkeypatch):
    host = FakeHost(mig=False)
    monkeypatch.setattr(run.mod, "has_running_bootstrap",
                        lambda: (_ for _ in ()).throw(PermissionError("denied")))
    dash = FakeDashboard([want(stage="quarantining", actuator_state="drained", host_locked=True)])
    assert run(host, dash) == 1
    assert host.agent_state == "active"
    assert not any(c[:2] == ["systemctl", "stop"] for c in host.calls)


def test_marker_path_matches_systemd_dropin_and_state_directory(monkeypatch):
    # Even if QUARANTINE_MARKER_PATH is set in env, MARKER_PATH stays fixed to
    # the systemd drop-in's ConditionPathExists path.
    monkeypatch.setenv("QUARANTINE_MARKER_PATH", "/tmp/bypass.json")
    mod = load_module("check_marker_paths", "quarantine-check-host.py")
    assert mod.MARKER_PATH == "/var/lib/gpu-reporter/quarantined.json"
    scripts_dir = load_module.__globals__["SCRIPTS_DIR"]
    dropin = (scripts_dir / "buildkite-agent-quarantine-marker.conf").read_text()
    assert f"ConditionPathExists=!{mod.MARKER_PATH}" in dropin
    unit = (scripts_dir / "quarantine-check-host.service").read_text()
    assert "StateDirectory=gpu-reporter" in unit


def test_write_and_release_durability_order_and_failure_injection(run, monkeypatch):
    import stat

    events = []
    real_fsync = run.mod.os.fsync
    real_chmod = run.mod.os.chmod
    real_replace = run.mod.os.replace
    real_unlink = run.mod.os.unlink

    def trace_fsync(fd):
        kind = "fsync_dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "fsync_file"
        events.append(kind)
        return real_fsync(fd)

    monkeypatch.setattr(run.mod.os, "fsync", trace_fsync)
    monkeypatch.setattr(run.mod.os, "chmod", lambda p, mode: (events.append("chmod"), real_chmod(p, mode)))
    monkeypatch.setattr(run.mod.os, "replace", lambda a, b: (events.append(("replace", b)), real_replace(a, b)))
    monkeypatch.setattr(run.mod.os, "unlink", lambda p: (events.append(("unlink", p)), real_unlink(p)))

    marker = run.mod.MARKER_PATH
    pending = run.mod.release_pending_path()

    # 1. Atomic write orders file fsync -> chmod -> replace -> parent dir fsync.
    run.mod.write_marker({"alertId": 7, "restartOnRelease": True})
    assert events == [
        "fsync_file",
        "chmod",
        ("replace", marker),
        "fsync_dir",
    ]

    # 2. Failure injected into pending-file write preserves MARKER_PATH untouched.
    real_write = run.mod.write_json_atomic

    def fail_pending(path, payload):
        if path == pending:
            raise OSError("ENOSPC")
        return real_write(path, payload)

    host = FakeHost(mig=False)
    host.agent_state = "inactive"
    monkeypatch.setattr(run.mod, "write_json_atomic", fail_pending)
    assert run(host, FakeDashboard([])) == 1
    assert os.path.exists(marker)
    assert not os.path.exists(pending)
    assert host.agent_state == "inactive"
    monkeypatch.setattr(run.mod, "write_json_atomic", real_write)

    # 3. Successful release orders pending durable write BEFORE marker unlink BEFORE start BEFORE pending unlink.
    events.clear()
    real_host = host.__call__

    def trace_host(cmd, timeout):
        if cmd[:2] == ["systemctl", "start"]:
            events.append("systemctl_start")
        return real_host(cmd, timeout)

    assert run(trace_host, FakeDashboard([])) == 0
    assert events == [
        "fsync_file",
        "chmod",
        ("replace", pending),
        "fsync_dir",
        ("unlink", marker),
        "fsync_dir",
        "systemctl_start",
        ("unlink", pending),
        "fsync_dir",
    ]

    # Second unlink when absent does not fsync again.
    events.clear()
    run.mod.remove_marker()
    assert events == [("unlink", marker)]


def test_operator_paused_agents_keep_service_stopped_on_release(run, capsys):
    host = FakeHost(mig=False)
    # Tick 1 before pauser runs: agent active, hadOperatorPause still False -> restartOnRelease=True.
    dash1 = FakeDashboard([want(stage="quarantining", actuator_state=None, host_locked=False)])
    assert run(host, dash1) == 0
    assert read_marker(run)["restartOnRelease"] is True

    # Tick 2 after pauser observed operator-owned Buildkite pauses: clears restartOnRelease before stop.
    dash2 = FakeDashboard([want(stage="quarantining", actuator_state="drained",
                                host_locked=True, had_operator_pause=True)])
    assert run(host, dash2) == 0
    m = read_marker(run)
    assert m["restartOnRelease"] is False
    assert m["operatorPausedBeforeStop"] is True
    assert host.agent_state == "inactive"

    # Release removes marker without starting buildkite-agent so operator pauses are not discarded.
    assert run(host, FakeDashboard([])) == 0
    assert not os.path.exists(run.mod.MARKER_PATH)
    assert host.agent_state == "inactive"
    assert not any(c[:2] == ["systemctl", "start"] for c in host.calls)
    assert "preserve operator Buildkite pauses" in capsys.readouterr().out


def test_deactivating_agent_defers_verification_until_inactive(run):
    host = FakeHost(mig=False)
    host.agent_state = "deactivating"
    dash = FakeDashboard([want(stage="resolving", actuator_state="drained", host_locked=True)])
    assert run(host, dash) == 0
    assert dash.posts == []
    assert not any(c[0] in ("nvidia-smi", "docker") for c in host.calls)
    assert not any(c[:2] == ["systemctl", "stop"] for c in host.calls)

    # Once shutdown completes (inactive), verification proceeds cleanly.
    host.agent_state = "inactive"
    assert run(host, dash) == 0
    assert states(dash) == ["verifying", "verified"]


def test_corrupt_existing_marker_fails_closed_during_quarantine(run):
    host = FakeHost(mig=False)
    host.agent_state = "inactive"
    with open(run.mod.MARKER_PATH, "w") as f:
        f.write("{corrupt")
    dash = FakeDashboard([want(stage="quarantining", actuator_state="drained", host_locked=False)])
    assert run(host, dash) == 1
    with open(run.mod.MARKER_PATH) as f:
        assert f.read() == "{corrupt"
    assert dash.posts == []


def test_post_drain_operator_pause_flows_from_pauser_to_host_and_holds_restart(run, monkeypatch):
    """End-to-end pauser -> dashboard -> host check when an operator pause arrives during resolving/drained."""
    pauser_mod = load_module("pauser_for_host_e2e", "quarantine-pauser-h200.py")
    monkeypatch.setattr(pauser_mod, "REPORT_URL", "https://dash.example/api/gpu/report")
    monkeypatch.setattr(pauser_mod, "BUILDKITE_TOKEN", "bk-tok")
    monkeypatch.setattr(pauser_mod, "ORG", "vllm")
    monkeypatch.setattr(pauser_mod, "CLUSTER", "h200")

    # Shared minimal episode model reflecting PR 1's sticky had_operator_pause latch.
    episode = {
        "host": HOST,
        "alertId": 7,
        "stage": "resolving",
        "reason": "Xid 79",
        "actuatorState": "drained",
        "hostLocked": True,
        "resolvedWhileHeld": False,
        "hadOperatorPause": False,
    }

    def shared_dash(method, path, body=None):
        if method == "GET":
            return {"nodes": [dict(episode)] if episode["stage"] != "closed" else []}
        if body["state"] in ("out", "drained"):
            if (body.get("observed") or {}).get("otherPaused", 0) > 0:
                episode["hadOperatorPause"] = True
        episode["actuatorState"] = body["state"]
        return {"ok": True}

    # 1. Host waits on a running local bootstrap while state is resolving/drained.
    host = FakeHost(mig=False)
    bootstraps = {"running": True}
    monkeypatch.setattr(run.mod, "has_running_bootstrap", lambda: bootstraps["running"])
    assert run(host, shared_dash) == 0
    assert read_marker(run)["restartOnRelease"] is True
    assert host.agent_state == "active"

    # 2. Operator replaces pause with a manual Buildkite pause; pauser runs and latches hadOperatorPause.
    monkeypatch.setattr(pauser_mod, "http_json", shared_dash)
    monkeypatch.setattr(
        pauser_mod,
        "buildkite",
        lambda method, path, body=None: [
            {
                "id": "a1",
                "name": f"{HOST}-1",
                "hostname": HOST,
                "connection_state": "connected",
                "paused": True,
                "paused_note": "manual maintenance",
                "job": None,
            }
        ],
    )
    assert pauser_mod.main([]) == 0
    assert episode["hadOperatorPause"] is True

    # 3. Bootstrap exits; host reads hadOperatorPause=True, clears restartOnRelease, stops service, runs diag.
    bootstraps["running"] = False
    assert run(host, shared_dash) == 0
    assert host.agent_state == "inactive"
    assert read_marker(run)["restartOnRelease"] is False
    assert episode["actuatorState"] == "verified"

    # 4. Episode closes -> host removes marker and leaves buildkite-agent stopped.
    episode["stage"] = "closed"
    assert run(host, shared_dash) == 0
    assert not os.path.exists(run.mod.MARKER_PATH)
    assert host.agent_state == "inactive"


def test_stale_release_pending_cannot_override_operator_hold_on_release(run):
    """If a crash leaves an older .release-pending alongside a restartOnRelease=False marker,
    release clears .release-pending BEFORE removing the marker and does NOT start the agent."""
    host = FakeHost(mig=False)
    host.agent_state = "inactive"
    pending = run.mod.release_pending_path()
    run.mod.write_json_atomic(pending, {"alertId": 6, "host": HOST})
    run.mod.write_marker({
        "alertId": 7,
        "restartOnRelease": False,
        "operatorPausedBeforeStop": True,
    })

    assert run(host, FakeDashboard([])) == 0
    assert not os.path.exists(run.mod.MARKER_PATH)
    assert not os.path.exists(pending)
    assert host.agent_state == "inactive"
    assert not any(c[:2] == ["systemctl", "start"] for c in host.calls)
