import shutil
import re
import json
from pathlib import Path

import pytest

from cronhub.cli.render import render_crontab, stale_prom_files
from cronhub.loader import load_dir, load_file


def write_job(root: Path, rel: str, **fields):
    data = {"name": fields.pop("name", "Job"), "cron": "*/5 * * * *",
            "type": "shell", "command": "echo 1"}
    data.update(fields)
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.fixture
def jobs_root(tmp_path):
    return tmp_path / "jobs"


class TestLoader:
    def test_folder_comes_from_the_directory(self, jobs_root):
        write_job(jobs_root, "billing/subs.json", name="Subs")
        write_job(jobs_root, "root-level.json", name="Root")
        result = load_dir(jobs_root)
        assert result.ok, result.errors
        by_name = {j.name: j for j in result.jobs}
        assert by_name["Subs"].folder == "billing"
        assert by_name["Root"].folder == ""

    def test_nested_folders_are_joined(self, jobs_root):
        write_job(jobs_root, "a/b/c.json", name="Deep")
        result = load_dir(jobs_root)
        assert result.jobs[0].folder == "a/b"
        assert result.jobs[0].id == "a.b.c"

    def test_duplicate_id_is_rejected(self, jobs_root):
        write_job(jobs_root, "a/one.json", name="One", id="same")
        write_job(jobs_root, "b/two.json", name="Two", id="same")
        result = load_dir(jobs_root)
        assert any("duplicate job id" in e for e in result.errors)

    def test_duplicate_name_in_one_folder_is_rejected(self, jobs_root):
        write_job(jobs_root, "a/one.json", name="Same")
        write_job(jobs_root, "a/two.json", name="same")
        result = load_dir(jobs_root)
        assert any("duplicate job name" in e for e in result.errors)

    def test_same_name_in_different_folders_is_fine(self, jobs_root):
        write_job(jobs_root, "a/one.json", name="Same")
        write_job(jobs_root, "b/one.json", name="Same")
        assert load_dir(jobs_root).ok

    def test_underscore_and_dot_files_are_skipped(self, jobs_root):
        write_job(jobs_root, "a/real.json", name="Real")
        write_job(jobs_root, "a/_template.json", name="Template")
        write_job(jobs_root, ".hidden/x.json", name="Hidden")
        result = load_dir(jobs_root)
        assert [j.name for j in result.jobs] == ["Real"]

    def test_invalid_json_is_reported_with_its_path(self, jobs_root):
        jobs_root.mkdir(parents=True)
        (jobs_root / "broken.json").write_text("{not json", encoding="utf-8")
        result = load_dir(jobs_root)
        assert any("broken.json: invalid JSON" in e for e in result.errors)

    def test_one_bad_file_does_not_hide_the_others(self, jobs_root):
        write_job(jobs_root, "a.json", name="A", cron="nope")
        write_job(jobs_root, "b.json", name="B", type="wat")
        result = load_dir(jobs_root)
        assert len(result.errors) >= 2

    def test_empty_tree_is_an_error(self, jobs_root):
        jobs_root.mkdir(parents=True)
        assert not load_dir(jobs_root).ok

    def test_disabled_jobs_load_but_are_not_enabled(self, jobs_root):
        write_job(jobs_root, "a.json", name="A", enabled=False)
        result = load_dir(jobs_root)
        assert len(result.jobs) == 1 and result.enabled_jobs == []

    def test_load_file_derives_folder_from_the_root(self, jobs_root):
        path = write_job(jobs_root, "billing/subs.json", name="Subs")
        spec = load_file(path, jobs_root)
        assert spec.folder == "billing" and spec.id == "billing.subs"


class TestRenderCrontab:
    def render(self, jobs_root, branch="AvisSystem", **kw):
        result = load_dir(jobs_root)
        assert result.ok, result.errors
        return render_crontab([(branch, Path(jobs_root), result.enabled_jobs)], **kw)

    def test_line_shape(self, jobs_root):
        write_job(jobs_root, "billing/subs.json", name="Subs", cron="*/10 * * * *")
        out = self.render(
            jobs_root, run_bin="/opt/cronhub/venv/bin/cronhub-run",
            lock_dir=Path("/var/lib/cronhub/locks"), log_dir=Path("/var/log/cronhub"),
            user="cronhub", flock_bin="/usr/bin/flock",
        )
        line = [l for l in out.splitlines() if l.startswith("*/10")][0]
        assert line.startswith("*/10 * * * * cronhub /usr/bin/flock -n ")
        assert "/var/lib/cronhub/locks/AvisSystem.billing.subs.lock" in line
        assert "/opt/cronhub/venv/bin/cronhub-run --branch AvisSystem " in line
        assert line.endswith(">> /var/log/cronhub/AvisSystem.billing.subs.log 2>&1")

    def test_a_symlinked_jobs_root_stays_a_symlink_in_the_line(self, jobs_root, tmp_path):
        # `current` is the whole mechanism; resolving it would bake
        # releases/<sha> into the schedule and pin it to one release
        write_job(jobs_root, "billing/subs.json", name="Subs")
        release = tmp_path / "releases" / "abc123"
        release.mkdir(parents=True, exist_ok=True)
        shutil.copytree(jobs_root, release / "jobs")
        current = tmp_path / "current"
        current.symlink_to(release, target_is_directory=True)

        out = render_crontab([("AvisSystem", current / "jobs", load_dir(current / "jobs").enabled_jobs)])
        line = [l for l in out.splitlines() if l.startswith("*/5 ")][0]
        assert "/current/jobs/billing/subs.json" in line
        assert "/releases/" not in line

    def test_the_branch_is_stated_in_the_line_not_inferred(self, jobs_root):
        # the release directory has no .git to interrogate, so the schedule
        # has to say which branch a job belongs to
        write_job(jobs_root, "a.json", name="A")
        out = self.render(jobs_root, branch="Haproxy")
        line = [l for l in out.splitlines() if l.startswith("*/5 ")][0]
        assert "--branch Haproxy " in line

    def test_two_branches_do_not_share_locks_or_logs(self, jobs_root, tmp_path):
        # both branches legitimately have an infra/disk-usage.json
        other = tmp_path / "other"
        write_job(jobs_root, "infra/disk-usage.json", name="Disk")
        write_job(other, "infra/disk-usage.json", name="Disk")
        out = render_crontab([
            ("AvisSystem", Path(jobs_root), load_dir(jobs_root).enabled_jobs),
            ("Haproxy", Path(other), load_dir(other).enabled_jobs),
        ], lock_dir=Path("/locks"), log_dir=Path("/logs"))
        assert "/locks/AvisSystem.infra.disk-usage.lock" in out
        assert "/locks/Haproxy.infra.disk-usage.lock" in out
        assert "/logs/AvisSystem.infra.disk-usage.log" in out
        assert "/logs/Haproxy.infra.disk-usage.log" in out

    def test_branches_are_grouped_and_ordered(self, jobs_root, tmp_path):
        other = tmp_path / "other"
        write_job(jobs_root, "a.json", name="A")
        write_job(other, "b.json", name="B")
        out = render_crontab([
            ("Zulu", Path(other), load_dir(other).enabled_jobs),
            ("Alpha", Path(jobs_root), load_dir(jobs_root).enabled_jobs),
        ])
        assert out.index("branch: Alpha") < out.index("branch: Zulu")

    def test_mailto_and_path_are_set(self, jobs_root):
        write_job(jobs_root, "a.json")
        out = self.render(jobs_root)
        assert 'MAILTO=""' in out
        assert out.startswith("# Managed by cronhub-render")
        assert out.endswith("\n")

    def test_percent_is_escaped(self, jobs_root):
        # a literal % in a cron command means "end of command" to cron
        write_job(jobs_root, "pct%dir/a.json", name="A")
        out = self.render(jobs_root)
        assert r"\%" in out
        assert "%d" not in out.replace(r"\%", "")

    def test_every_job_carries_its_own_cron_tz(self, jobs_root):
        # CRON_TZ leaks to every following entry, and folder ordering
        # interleaves timezones, so each job must restate its own
        write_job(jobs_root, "a/1.json", name="One", timezone="Asia/Baku")
        write_job(jobs_root, "a/2.json", name="Two", timezone="Asia/Baku")
        write_job(jobs_root, "a/3.json", name="Three", timezone="UTC")
        out = self.render(jobs_root)
        assert out.count("CRON_TZ=Asia/Baku") == 2
        assert out.count("CRON_TZ=UTC") == 1

        # every schedule line is immediately preceded by its own CRON_TZ
        lines = [l for l in out.splitlines() if l.startswith(("CRON_TZ=", "*/5 "))]
        pairs = list(zip(lines[::2], lines[1::2]))
        assert len(pairs) == 3
        for tz_line, job_line in pairs:
            assert tz_line.startswith("CRON_TZ=")
            assert job_line.startswith("*/5 ")
        tz_by_job = {
            re.search(r"/([^/\s]+)\.json\b", jl).group(1): tz.split("=", 1)[1]
            for tz, jl in pairs
        }
        assert tz_by_job["3"] == "UTC"
        assert tz_by_job["1"] == tz_by_job["2"] == "Asia/Baku"

    def test_job_paths_are_absolute_even_from_a_relative_jobs_dir(self, jobs_root, monkeypatch):
        # cron has its own working directory; a relative path in the
        # generated crontab would never resolve
        write_job(jobs_root, "billing/subs.json", name="Subs")
        monkeypatch.chdir(jobs_root.parent)
        out = render_crontab([("AvisSystem", Path("jobs"), load_dir("jobs").enabled_jobs)])
        line = [l for l in out.splitlines() if l.startswith("*/5 ")][0]
        job_arg = [tok for tok in line.split() if tok.endswith(".json")][0]
        assert Path(job_arg).is_absolute()
        assert Path(job_arg).is_file()

    def test_output_is_stable_across_runs(self, jobs_root):
        for i in range(5):
            write_job(jobs_root, f"f{i}/j.json", name=f"Job {i}")
        assert self.render(jobs_root) == self.render(jobs_root)

    def test_disabled_job_gets_no_line(self, jobs_root):
        write_job(jobs_root, "a.json", name="On")
        write_job(jobs_root, "b.json", name="Off", enabled=False)
        out = self.render(jobs_root)
        assert "-> On" in out.replace("  ->  ", " -> ")
        assert "Off" not in out


class TestStalePrune:
    def per_branch(self, branch, jobs_root):
        return [(branch, Path(jobs_root), load_dir(jobs_root).jobs)]

    def test_only_files_without_a_live_job_are_stale(self, jobs_root, tmp_path):
        write_job(jobs_root, "a.json", name="A")
        write_job(jobs_root, "b.json", name="B", enabled=False)
        write_job(jobs_root, "c.json", name="C", metrics_enabled=False)
        textfile = tmp_path / "textfile" / "AvisSystem"
        textfile.mkdir(parents=True)
        for n in ("a.prom", "b.prom", "c.prom", "deleted-job.prom"):
            (textfile / n).write_text("x", encoding="utf-8")

        stale = {
            p.name
            for p in stale_prom_files(
                self.per_branch("AvisSystem", jobs_root), tmp_path / "textfile"
            )
        }
        assert stale == {"b.prom", "c.prom", "deleted-job.prom"}

    def test_a_branch_no_longer_deployed_is_fully_stale(self, jobs_root, tmp_path):
        write_job(jobs_root, "a.json", name="A")
        root = tmp_path / "textfile"
        (root / "AvisSystem").mkdir(parents=True)
        (root / "AvisSystem" / "a.prom").write_text("x", encoding="utf-8")
        (root / "Retired").mkdir(parents=True)
        (root / "Retired" / "x.prom").write_text("x", encoding="utf-8")

        stale = stale_prom_files(self.per_branch("AvisSystem", jobs_root), root)
        assert [p.parent.name + "/" + p.name for p in stale] == ["Retired/x.prom"]

    def test_the_sync_metrics_file_is_never_pruned(self, jobs_root, tmp_path):
        write_job(jobs_root, "a.json", name="A")
        root = tmp_path / "textfile"
        (root / "AvisSystem").mkdir(parents=True)
        (root / "AvisSystem" / "a.prom").write_text("x", encoding="utf-8")
        (root / "_sync.prom").write_text("x", encoding="utf-8")

        stale = stale_prom_files(self.per_branch("AvisSystem", jobs_root), root)
        assert stale == []
