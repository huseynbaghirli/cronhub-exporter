import json

from cronhub.cli.migrate import convert, main
from cronhub.loader import load_dir


def old_job(**over):
    """A job config shaped exactly like the old UI's export."""
    d = {
        "id": "9f2c1e4a7b8d4c1e9a0b3d5f6e7a8b9c",
        "short_id": "42",
        "created_at": 1718000000.0,
        "tenant": "business",
        "folder": "Billing",
        "name": "Active subscriptions",
        "description": "paying subs",
        "type": "shell",
        "cron": "*/10 * * * *",
        "timeout": "120",
        "value_regex": None,
        "retention_days": 7,
        "metrics_enabled": True,
        "extra_labels": {"panelname": "Active subs"},
        "threshold_red": 500,
        "threshold_yellow": 800,
        "threshold_direction": "below",
        "command": "psql -t -A -c 'select 1'",
    }
    d.update(over)
    return d


class TestConvert:
    def test_job_id_is_preserved(self):
        # every existing Grafana panel and alert is keyed on job_id
        job, _ = convert(old_job())
        assert job["id"] == "9f2c1e4a7b8d4c1e9a0b3d5f6e7a8b9c"
        # a number, matching the old sqlite sequence and what cronhub-fixup
        # allocates from here on
        assert job["short_id"] == 42

    def test_thresholds_become_nested(self):
        job, _ = convert(old_job())
        assert job["thresholds"] == {"red": 500, "yellow": 800, "direction": "below"}

    def test_extra_labels_become_labels(self):
        job, _ = convert(old_job())
        assert job["labels"] == {"panelname": "Active subs"}

    def test_string_timeout_becomes_an_integer(self):
        job, _ = convert(old_job(timeout="120"))
        assert job["timeout"] == 120

    def test_empty_timeout_is_left_to_the_default(self):
        job, _ = convert(old_job(timeout=""))
        assert "timeout" not in job

    def test_unparseable_timeout_is_reported_not_guessed(self):
        job, notes = convert(old_job(timeout="soon"))
        assert "timeout" not in job
        assert any("timeout" in n for n in notes)

    def test_dropped_fields_are_reported(self):
        _, notes = convert(old_job())
        assert any("retention_days" in n for n in notes)
        assert any("created_at" in n for n in notes)

    def test_http_headers_from_json_text(self):
        job, _ = convert(old_job(type="http", command=None, method="post",
                                 url="https://x/y", headers='{"Accept": "application/json"}'))
        assert job["headers"] == {"Accept": "application/json"}
        assert job["method"] == "POST"

    def test_http_headers_from_colon_lines(self):
        job, _ = convert(old_job(type="http", command=None, url="https://x/y",
                                 headers="Accept: application/json\nX-Key: abc"))
        assert job["headers"] == {"Accept": "application/json", "X-Key": "abc"}

    def test_metrics_disabled_is_carried_over_explicitly(self):
        job, notes = convert(old_job(metrics_enabled=False))
        assert job["metrics_enabled"] is False
        assert any("metrics were disabled" in n for n in notes)

    def test_tenant_is_dropped_and_reported(self):
        # the label in its place is `branch`, which comes from the config
        # repo's git branch rather than from the job file
        job, notes = convert(old_job(tenant="ops"))
        assert "tenant" not in job
        assert any("tenant" in n for n in notes)

    def test_default_tenant_is_dropped_silently(self):
        job, notes = convert(old_job(tenant="business"))
        assert "tenant" not in job
        assert not any("tenant" in n for n in notes)


class TestMigrateCommand:
    def run(self, tmp_path, items, *extra):
        export = tmp_path / "export.json"
        export.write_text(json.dumps({"items": items}), encoding="utf-8")
        out = tmp_path / "jobs"
        code = main([str(export), str(out), *extra])
        return code, out

    def test_writes_a_tree_the_loader_accepts(self, tmp_path):
        code, out = self.run(tmp_path, [
            old_job(),
            old_job(id="b" * 32, name="Payment failures", folder="Billing", short_id="43"),
            old_job(id="c" * 32, name="Disk usage", folder="Infra", short_id="44"),
        ])
        assert code == 0
        result = load_dir(out)
        assert result.ok, result.errors
        assert len(result.jobs) == 3

    def test_folder_label_survives_the_move(self, tmp_path):
        _, out = self.run(tmp_path, [old_job(folder="Billing")])
        job = load_dir(out).jobs[0]
        assert job.folder == "Billing"
        assert (out / "Billing" / "active-subscriptions.json").is_file()

    def test_ids_survive_the_move(self, tmp_path):
        _, out = self.run(tmp_path, [old_job()])
        assert load_dir(out).jobs[0].id == "9f2c1e4a7b8d4c1e9a0b3d5f6e7a8b9c"

    def test_same_name_twice_in_a_folder_is_disambiguated(self, tmp_path):
        # the old UI allowed it, the loader does not - so the collision is
        # broken here rather than blowing up in the first CI run
        code, out = self.run(tmp_path, [
            old_job(id="a" * 32, name="Same name"),
            old_job(id="b" * 32, name="Same name"),
        ])
        assert code == 0
        files = sorted(p.name for p in (out / "Billing").glob("*.json"))
        assert files == ["same-name-2.json", "same-name.json"]

        result = load_dir(out)
        assert result.ok, result.errors
        assert sorted(j.name for j in result.jobs) == ["Same name", "Same name-2"]
        # the ids are what dashboards match on, and they are untouched
        assert sorted(j.id for j in result.jobs) == ["a" * 32, "b" * 32]

    def test_a_job_with_no_folder_lands_at_the_root(self, tmp_path):
        _, out = self.run(tmp_path, [old_job(folder="")])
        assert (out / "active-subscriptions.json").is_file()
        assert load_dir(out).jobs[0].folder == ""

    def test_bad_job_is_reported_and_the_rest_still_convert(self, tmp_path):
        code, out = self.run(tmp_path, [
            old_job(id="a" * 32, name="Good"),
            old_job(id="b" * 32, name="Bad", cron="nonsense"),
        ])
        assert code == 1
        assert [j.name for j in load_dir(out).jobs] == ["Good"]

    def test_dry_run_writes_nothing(self, tmp_path):
        code, out = self.run(tmp_path, [old_job()], "--dry-run")
        assert code == 0
        assert not out.exists()
