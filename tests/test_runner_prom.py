import json
import sys

import pytest

from cronhub.cli.serve import MetricsBuilder
from cronhub.model import spec_from_dict
from cronhub.prom import job_status, render_info, render_result
from cronhub.runner import JobResult, run_job

shell_only = pytest.mark.skipif(sys.platform == "win32", reason="shell jobs need bash")


def make_spec(**over):
    d = {"name": "Job", "cron": "*/5 * * * *", "type": "shell", "command": "echo 1"}
    d.update(over)
    spec, errors = spec_from_dict(d, over.pop("_folder", "billing"), "subs")
    assert errors == [], errors
    return spec


@shell_only
class TestRunner:
    def test_plain_number_output(self):
        r = run_job(make_spec(command="echo 42"))
        assert r.ok and r.value == 42.0
        assert r.metrics == {"value": 42.0}

    def test_json_object_becomes_one_series_per_numeric_key(self):
        r = run_job(make_spec(command="echo '{\"value\": 3, \"lag\": 12, \"name\": \"x\"}'"))
        assert r.value == 3.0
        assert r.metrics == {"value": 3.0, "lag": 12.0}

    def test_json_array_becomes_list_metrics(self):
        payload = json.dumps([{"park": "A", "in": 5, "out": 2},
                              {"park": "B", "in": 1, "out": 9}])
        r = run_job(make_spec(command=f"echo '{payload}'"))
        assert {(m["list"], m["subjob"], m["value"]) for m in r.list_metrics} == {
            ("A", "in", 5.0), ("A", "out", 2.0),
            ("B", "in", 1.0), ("B", "out", 9.0),
        }

    def test_value_regex_picks_the_right_number(self):
        r = run_job(make_spec(
            command="echo 'scanned 900 rows, failures: 7'",
            value_regex=r"failures:\s*(?P<value>\d+)",
        ))
        assert r.value == 7.0

    def test_without_regex_the_first_number_wins(self):
        r = run_job(make_spec(command="echo 'scanned 900 rows, failures: 7'"))
        assert r.value == 900.0

    def test_failing_command_is_an_error_not_an_exception(self):
        r = run_job(make_spec(command="echo 5; exit 3"))
        assert not r.ok
        assert "rc=3" in r.error
        assert r.exit_code == 3

    def test_successful_job_has_no_stderr_noise_from_set_x(self):
        # `set -x` traces every command to stderr; treating that as the job's
        # error made every successful shell job report failure.
        r = run_job(make_spec(command="echo 1\necho 2\necho 7"))
        assert r.ok and r.error == ""

    def test_timeout_is_enforced(self):
        r = run_job(make_spec(command="sleep 5", timeout=1))
        assert not r.ok and "TIMEOUT" in r.error

    def test_multiline_script_stops_at_the_first_failure(self):
        r = run_job(make_spec(command="false\necho 99"))
        assert not r.ok
        assert "99" not in r.output_preview

    def test_crlf_command_still_runs(self):
        r = run_job(make_spec(command="echo 11\r\necho 22"))
        assert r.ok and r.value == 11.0


class TestStatus:
    @pytest.mark.parametrize("value,expected", [(4, 0), (10, 1), (20, 2)])
    def test_above_direction(self, value, expected):
        assert job_status(value, red=20, yellow=10, direction="above") == expected

    @pytest.mark.parametrize("value,expected", [(200, 0), (100, 1), (50, 2)])
    def test_below_direction(self, value, expected):
        assert job_status(value, red=50, yellow=100, direction="below") == expected

    def test_no_thresholds_means_no_status(self):
        assert job_status(5, None, None, "above") is None

    def test_no_value_means_no_status(self):
        assert job_status(None, 1, 2, "above") is None


class TestPromRendering:
    def result(self, **over):
        d = dict(job_id="billing.subs", job_name="Subs", type="shell",
                 ts=1700000000.0, duration=1.5, value=42.0, metrics={"value": 42.0})
        d.update(over)
        return JobResult(**d)

    def test_base_labels_match_what_the_dashboard_joins_on(self):
        spec = make_spec(short_id="17", labels={"panelname": "Subscriptions"})
        out = render_result(spec, self.result(), "AvisSystem")
        line = [l for l in out.splitlines() if l.startswith("cronhub_job_value{")][0]
        for expected in ['job_id="billing.subs"', 'short_id="17"', 'job_name="Job"',
                         'branch="AvisSystem"', 'folder="billing"',
                         'panelname="Subscriptions"']:
            assert expected in line, expected

    def test_branch_lands_on_every_series(self):
        out = render_result(
            make_spec(thresholds={"red": 1}),
            self.result(metrics={"value": 1.0, "lag": 2.0},
                        list_metrics=[{"list": "A", "subjob": "in", "value": 5.0}]),
            "Haproxy",
        )
        lines = [l for l in out.splitlines() if l.startswith("cronhub_")]
        assert lines
        for line in lines:
            assert 'branch="Haproxy"' in line, line

    def test_an_unknown_branch_is_an_empty_label_not_a_missing_one(self):
        # a label that appears on some series and not others breaks joins
        out = render_result(make_spec(), self.result())
        assert 'branch=""' in out

    def test_a_job_file_may_not_set_branch_itself(self):
        from cronhub.model import spec_from_dict
        _, errors = spec_from_dict(
            {"name": "A", "cron": "* * * * *", "type": "shell", "command": "echo 1",
             "labels": {"branch": "sneaky"}},
            "f", "x",
        )
        assert any("reserved" in e for e in errors)

    def test_success_duration_and_last_run_are_always_present(self):
        out = render_result(make_spec(), self.result())
        assert "cronhub_job_success{" in out
        assert "cronhub_job_duration_seconds{" in out
        assert "cronhub_job_last_run_timestamp_seconds{" in out

    def test_failed_run_reports_success_zero(self):
        out = render_result(make_spec(), self.result(error="boom", value=None))
        assert [l for l in out.splitlines() if l.startswith("cronhub_job_success")][0].endswith(" 0")
        assert "cronhub_job_value{" not in out

    def test_thresholds_and_status_are_exported(self):
        spec = make_spec(thresholds={"red": 50, "yellow": 100, "direction": "below"})
        out = render_result(spec, self.result(value=42.0))
        assert "cronhub_job_threshold_red{" in out
        assert "cronhub_job_threshold_yellow{" in out
        assert out.rstrip().splitlines()[-1].startswith("cronhub_job_status")
        assert "cronhub_job_threshold_direction" in out
        direction = [l for l in out.splitlines() if "threshold_direction" in l][0]
        assert direction.endswith(" 1")  # below
        status = [l for l in out.splitlines() if l.startswith("cronhub_job_status")][0]
        assert status.endswith(" 2")  # 42 <= red 50

    def test_subjob_and_list_labels(self):
        out = render_result(
            make_spec(),
            self.result(metrics={"value": 1.0, "lag": 12.0},
                        list_metrics=[{"list": "A", "subjob": "in", "value": 5.0}]),
        )
        assert 'subjob="lag"' in out
        assert 'subjob="in",list="A"' in out

    def test_label_values_are_escaped(self):
        spec = make_spec(name='He said "hi"\\')
        out = render_result(spec, self.result())
        assert r'job_name="He said \"hi\"\\"' in out

    def test_metrics_disabled_renders_nothing(self):
        assert render_result(make_spec(metrics_enabled=False), self.result()) == ""

    def test_no_help_lines_in_per_job_files(self):
        # duplicated HELP lines across concatenated files make Prometheus
        # reject the whole scrape
        out = render_result(make_spec(), self.result())
        assert "# HELP" not in out and "# TYPE" not in out

    def test_info_carries_cron_and_type(self):
        out = render_info(make_spec())
        assert out.startswith("cronhub_job_info{")
        assert 'cron="*/5 * * * *"' in out and 'type="shell"' in out

    def test_enabled_series_distinguishes_off_from_broken(self):
        assert render_info(make_spec()).splitlines()[1].endswith("} 1")
        assert render_info(make_spec(enabled=False)).splitlines()[1].endswith("} 0")


class TestExporter:
    """The exporter reads the deployed branch directories:

        <branches>/<branch>/current -> releases/<sha>/jobs/...
    """

    def deploy(self, tmp_path, branch, jobs, release="r1"):
        root = tmp_path / "branches" / branch
        jobs_root = root / "releases" / release / "jobs"
        for rel, data in jobs.items():
            p = jobs_root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(data, str):
                p.write_text(data, encoding="utf-8")
            else:
                p.write_text(json.dumps(data), encoding="utf-8")
        link = root / "current"
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(root / "releases" / release, target_is_directory=True)
        return jobs_root

    def textfiles(self, tmp_path, branch, files):
        d = tmp_path / "textfile" / branch
        d.mkdir(parents=True, exist_ok=True)
        for name, body in files.items():
            (d / name).write_text(body, encoding="utf-8")

    def builder(self, tmp_path):
        return MetricsBuilder(tmp_path / "branches", tmp_path / "textfile")

    def job(self, **over):
        d = {"name": "A", "cron": "*/5 * * * *", "type": "shell", "command": "echo 1"}
        d.update(over)
        return d

    def test_exposition_has_one_help_block_and_the_job_series(self, tmp_path):
        self.deploy(tmp_path, "AvisSystem", {"billing/subs.json": self.job(name="Subs")})
        self.textfiles(tmp_path, "AvisSystem",
                       {"billing.subs.prom": 'cronhub_job_value{job_id="billing.subs"} 7\n'})
        out = self.builder(tmp_path).build()

        assert out.count("# HELP cronhub_job_value") == 1
        assert "cronhub_up 1" in out
        assert "cronhub_config_jobs_total 1" in out
        assert "cronhub_config_load_errors 0" in out
        assert "cronhub_branches_total 1" in out
        assert 'cronhub_job_value{job_id="billing.subs"} 7' in out

    def test_branch_label_comes_from_the_directory(self, tmp_path):
        self.deploy(tmp_path, "Haproxy", {"a.json": self.job()})
        out = self.builder(tmp_path).build()
        assert 'branch="Haproxy"' in out

    def test_two_branches_are_served_side_by_side(self, tmp_path):
        # the same job id on both branches must not collapse into one series
        self.deploy(tmp_path, "AvisSystem", {"infra/disk.json": self.job(name="Disk")})
        self.deploy(tmp_path, "Haproxy", {"infra/disk.json": self.job(name="Disk")})
        self.textfiles(tmp_path, "AvisSystem",
                       {"infra.disk.prom": 'cronhub_job_value{job_id="infra.disk",branch="AvisSystem"} 1\n'})
        self.textfiles(tmp_path, "Haproxy",
                       {"infra.disk.prom": 'cronhub_job_value{job_id="infra.disk",branch="Haproxy"} 2\n'})
        out = self.builder(tmp_path).build()

        assert "cronhub_branches_total 2" in out
        assert 'cronhub_job_value{job_id="infra.disk",branch="AvisSystem"} 1' in out
        assert 'cronhub_job_value{job_id="infra.disk",branch="Haproxy"} 2' in out

    def test_never_run_job_still_appears_as_info(self, tmp_path):
        self.deploy(tmp_path, "AvisSystem", {"a.json": self.job()})
        out = self.builder(tmp_path).build()
        assert "cronhub_job_info{" in out
        assert "cronhub_job_enabled{" in out
        assert "cronhub_job_success{" not in out  # HELP header still mentions it

    def test_orphan_textfile_is_not_served(self, tmp_path):
        # git is the source of truth even at scrape time: a .prom left behind
        # by a deleted job must not keep reporting
        self.deploy(tmp_path, "AvisSystem", {"a.json": self.job()})
        self.textfiles(tmp_path, "AvisSystem",
                       {"deleted.prom": 'cronhub_job_value{job_id="deleted"} 1\n'})
        assert 'job_id="deleted"' not in self.builder(tmp_path).build()

    def test_a_branch_with_no_release_yet_is_skipped(self, tmp_path):
        self.deploy(tmp_path, "AvisSystem", {"a.json": self.job()})
        (tmp_path / "branches" / "NotDeployedYet").mkdir(parents=True)
        out = self.builder(tmp_path).build()
        assert "cronhub_branches_total 1" in out
        assert "cronhub_config_load_errors 0" in out

    def test_broken_config_keeps_serving_the_last_good_one(self, tmp_path):
        jobs_root = self.deploy(tmp_path, "AvisSystem", {"a.json": self.job()})
        builder = self.builder(tmp_path)

        assert "cronhub_config_load_errors 0" in builder.build()

        (jobs_root / "a.json").write_text("{broken", encoding="utf-8")
        out = builder.build()
        assert "cronhub_config_load_errors 1" in out
        assert "cronhub_job_info{" in out  # previous job list is still served

    def test_deploy_metrics_are_served(self, tmp_path):
        self.deploy(tmp_path, "AvisSystem", {"a.json": self.job()})
        (tmp_path / "textfile").mkdir(exist_ok=True)
        (tmp_path / "textfile" / "_sync.prom").write_text(
            'cronhub_deploy_success{branch="AvisSystem"} 1\n', encoding="utf-8"
        )
        assert 'cronhub_deploy_success{branch="AvisSystem"} 1' in self.builder(tmp_path).build()
