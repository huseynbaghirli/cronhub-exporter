import json

import pytest

from cronhub.cli.fixup import main, schema_ref_for
from cronhub.jsonedit import set_field
from cronhub.registry import Registry


# --------------------------------------------------------------------------
# registry
# --------------------------------------------------------------------------

class TestRegistry:
    def test_assign_starts_at_one_and_increments(self, tmp_path):
        r = Registry()
        assert [r.assign("a"), r.assign("b"), r.assign("c")] == [1, 2, 3]

    def test_assign_is_stable_for_the_same_job(self):
        r = Registry()
        assert r.assign("a") == r.assign("a") == 1

    def test_deleting_the_highest_job_does_not_free_its_number(self, tmp_path):
        path = tmp_path / "short-ids.json"
        r = Registry()
        r.assign("a"), r.assign("b"), r.assign("c")
        r.save(path)

        # "c" is retired, but its number must never be handed out again
        reloaded = Registry.load(path)
        del reloaded.assigned["c"]
        assert reloaded.assign("d") == 4

    def test_adopt_seeds_from_existing_values(self):
        r = Registry()
        r.adopt("legacy", 42)
        assert r.assigned["legacy"] == 42
        assert r.assign("new") == 43

    def test_adopt_refuses_a_number_another_job_holds(self):
        # the old UI's sequence was not reliably unique; the first claim wins
        # and the loser gets a fresh number rather than a duplicate
        r = Registry()
        assert r.adopt("first", 7) is True
        assert r.adopt("second", 7) is False
        assert r.assigned == {"first": 7}
        assert r.assign("second") == 8

    def test_adopt_is_idempotent_for_the_same_job(self):
        r = Registry()
        r.adopt("a", 5)
        assert r.adopt("a", 5) is False   # nothing changed
        assert r.assigned == {"a": 5}

    def test_adopt_ignores_junk(self):
        r = Registry()
        assert r.adopt("x", "") is False
        assert r.adopt("x", "abc") is False
        assert r.adopt("x", 0) is False
        assert r.assigned == {}

    def test_round_trip(self, tmp_path):
        path = tmp_path / "short-ids.json"
        r = Registry()
        r.assign("billing.subs")
        r.assign("infra.disk")
        r.save(path)

        again = Registry.load(path)
        assert again.assigned == {"billing.subs": 1, "infra.disk": 2}
        assert again.assign("billing.subs") == 1
        assert again.assign("new") == 3

    def test_hand_edited_next_is_healed(self, tmp_path):
        path = tmp_path / "short-ids.json"
        path.write_text(json.dumps({"next": 2, "assigned": {"a": 9}}), encoding="utf-8")
        # next must not hand out 2 when 9 is already taken
        assert Registry.load(path).assign("b") == 10

    def test_missing_file_is_an_empty_registry(self, tmp_path):
        assert Registry.load(tmp_path / "nope.json").assign("a") == 1

    def test_broken_file_is_an_error_not_a_reset(self, tmp_path):
        path = tmp_path / "short-ids.json"
        path.write_text("{broken", encoding="utf-8")
        with pytest.raises(ValueError):
            Registry.load(path)

    def test_conflicts_are_reported(self):
        r = Registry()
        r.assigned = {"a": 5, "b": 5}
        assert r.conflicts()

    def test_entries_are_sorted_on_disk(self, tmp_path):
        r = Registry()
        for name in ("zulu", "alpha", "mike"):
            r.assign(name)
        keys = list(json.loads(r.to_json())["assigned"])
        assert keys == sorted(keys)


# --------------------------------------------------------------------------
# minimal-diff json editing
# --------------------------------------------------------------------------

class TestSetField:
    def test_replaces_an_existing_value_in_place(self):
        text = '{\n  "$schema": "../schema/job.schema.json",\n  "name": "A"\n}\n'
        out = set_field(text, "$schema", "../../schema/job.schema.json")
        assert '"$schema": "../../schema/job.schema.json"' in out
        assert out.count("\n") == text.count("\n")  # nothing reflowed
        assert json.loads(out)["name"] == "A"

    def test_inserts_a_missing_key_at_the_top(self):
        text = '{\n  "name": "A",\n  "cron": "* * * * *"\n}\n'
        out = set_field(text, "$schema", "../schema/job.schema.json")
        assert json.loads(out) == {
            "$schema": "../schema/job.schema.json", "name": "A", "cron": "* * * * *",
        }
        assert out.splitlines()[1].strip().startswith('"$schema"')

    def test_inserts_after_the_named_anchor(self):
        text = '{\n  "$schema": "../s.json",\n  "name": "A"\n}\n'
        out = set_field(text, "short_id", 7, after="$schema")
        lines = [l.strip() for l in out.splitlines()]
        assert lines[1].startswith('"$schema"')
        assert lines[2].startswith('"short_id": 7')

    def test_anchor_as_last_entry_gets_a_comma(self):
        text = '{\n  "name": "A",\n  "$schema": "../s.json"\n}\n'
        out = set_field(text, "short_id", 7, after="$schema")
        assert json.loads(out) == {"name": "A", "$schema": "../s.json", "short_id": 7}

    def test_blank_lines_and_comments_style_are_preserved(self):
        text = (
            '{\n'
            '  "$schema": "../s.json",\n'
            '\n'
            '  "name": "A",\n'
            '  "cron": "* * * * *",\n'
            '\n'
            '  "type": "shell",\n'
            '  "command": "echo 1"\n'
            '}\n'
        )
        out = set_field(text, "short_id", 3, after="$schema")
        assert out.count("\n\n") == text.count("\n\n")
        assert json.loads(out)["command"] == "echo 1"

    def test_nested_key_of_the_same_name_is_not_touched(self):
        text = (
            '{\n'
            '  "name": "A",\n'
            '  "short_id": "1",\n'
            '  "labels": {\n'
            '    "short_id": "not-the-real-one"\n'
            '  }\n'
            '}\n'
        )
        out = set_field(text, "short_id", 9)
        parsed = json.loads(out)
        assert parsed["short_id"] == 9
        assert parsed["labels"]["short_id"] == "not-the-real-one"

    def test_setting_the_same_value_is_a_no_op(self):
        text = '{\n  "short_id": 4,\n  "name": "A"\n}\n'
        assert set_field(text, "short_id", 4) == text

    def test_four_space_indent_is_matched(self):
        text = '{\n    "name": "A"\n}\n'
        out = set_field(text, "short_id", 2)
        assert '\n    "short_id": 2,' in out

    def test_unicode_survives(self):
        text = '{\n  "name": "Sifariş sayı"\n}\n'
        out = set_field(text, "short_id", 1)
        assert json.loads(out)["name"] == "Sifariş sayı"
        assert "Sifariş" in out  # not escaped to \uXXXX


# --------------------------------------------------------------------------
# $schema depth
# --------------------------------------------------------------------------

@pytest.mark.parametrize("folder,expected", [
    ("", "../schema/job.schema.json"),
    ("billing", "../../schema/job.schema.json"),
    ("a/b", "../../../schema/job.schema.json"),
    ("a/b/c", "../../../../schema/job.schema.json"),
])
def test_schema_ref_depth(folder, expected):
    assert schema_ref_for(folder) == expected


# --------------------------------------------------------------------------
# the command
# --------------------------------------------------------------------------

class TestFixupCommand:
    def repo(self, tmp_path, files):
        jobs = tmp_path / "jobs"
        for rel, data in files.items():
            p = jobs / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(data, str):
                p.write_text(data, encoding="utf-8")
            else:
                p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return jobs

    def job(self, **over):
        d = {"name": "A", "cron": "*/5 * * * *", "type": "shell", "command": "echo 1"}
        d.update(over)
        return d

    def read(self, jobs, rel):
        return json.loads((jobs / rel).read_text(encoding="utf-8"))

    def test_assigns_short_ids_and_writes_the_registry(self, tmp_path):
        jobs = self.repo(tmp_path, {
            "billing/subs.json": self.job(name="Subs"),
            "infra/disk.json": self.job(name="Disk"),
        })
        assert main([str(jobs)]) == 0

        ids = {self.read(jobs, "billing/subs.json")["short_id"],
               self.read(jobs, "infra/disk.json")["short_id"]}
        assert ids == {1, 2}

        registry = json.loads((tmp_path / "short-ids.json").read_text(encoding="utf-8"))
        assert registry["assigned"] == {"billing.subs": 1, "infra.disk": 2}
        assert registry["next"] == 3

    def test_second_run_changes_nothing(self, tmp_path):
        jobs = self.repo(tmp_path, {"billing/subs.json": self.job()})
        main([str(jobs)])
        before = (jobs / "billing/subs.json").read_text(encoding="utf-8")
        reg_before = (tmp_path / "short-ids.json").read_text(encoding="utf-8")

        assert main([str(jobs)]) == 0
        assert (jobs / "billing/subs.json").read_text(encoding="utf-8") == before
        assert (tmp_path / "short-ids.json").read_text(encoding="utf-8") == reg_before

    def test_a_new_job_continues_the_sequence(self, tmp_path):
        jobs = self.repo(tmp_path, {"a.json": self.job(name="A")})
        main([str(jobs)])
        (jobs / "b.json").write_text(json.dumps(self.job(name="B")), encoding="utf-8")
        main([str(jobs)])
        assert self.read(jobs, "b.json")["short_id"] == 2

    def test_existing_short_ids_are_adopted_not_renumbered(self, tmp_path):
        # what a tree migrated off the old UI looks like
        jobs = self.repo(tmp_path, {
            "billing/subs.json": self.job(name="Subs", short_id="17"),
            "infra/disk.json": self.job(name="Disk", short_id="4"),
            "infra/new.json": self.job(name="New"),
        })
        assert main([str(jobs)]) == 0
        assert self.read(jobs, "billing/subs.json")["short_id"] == 17
        assert self.read(jobs, "infra/disk.json")["short_id"] == 4
        assert self.read(jobs, "infra/new.json")["short_id"] == 18

    def test_schema_path_matches_the_folder_depth(self, tmp_path):
        jobs = self.repo(tmp_path, {
            "root.json": self.job(name="Root"),
            "billing/subs.json": self.job(name="Subs"),
            "a/b/deep.json": self.job(name="Deep"),
        })
        main([str(jobs)])
        assert self.read(jobs, "root.json")["$schema"] == "../schema/job.schema.json"
        assert self.read(jobs, "billing/subs.json")["$schema"] == "../../schema/job.schema.json"
        assert self.read(jobs, "a/b/deep.json")["$schema"] == "../../../schema/job.schema.json"

    def test_a_wrong_schema_path_is_corrected(self, tmp_path):
        # the usual cause: a job copied from one folder into another
        jobs = self.repo(tmp_path, {
            "billing/subs.json": self.job(name="Subs", **{"$schema": "../schema/job.schema.json"}),
        })
        main([str(jobs)])
        assert self.read(jobs, "billing/subs.json")["$schema"] == "../../schema/job.schema.json"

    def test_check_mode_reports_without_writing(self, tmp_path):
        jobs = self.repo(tmp_path, {"billing/subs.json": self.job()})
        before = (jobs / "billing/subs.json").read_text(encoding="utf-8")

        assert main([str(jobs), "--check"]) == 3
        assert (jobs / "billing/subs.json").read_text(encoding="utf-8") == before
        assert not (tmp_path / "short-ids.json").exists()

    def test_check_mode_is_clean_after_a_real_run(self, tmp_path):
        jobs = self.repo(tmp_path, {"billing/subs.json": self.job()})
        main([str(jobs)])
        assert main([str(jobs), "--check"]) == 0

    def test_a_broken_tree_is_never_rewritten(self, tmp_path):
        jobs = self.repo(tmp_path, {
            "good.json": self.job(name="Good"),
            "bad.json": self.job(name="Bad", cron="nonsense"),
        })
        before = (jobs / "good.json").read_text(encoding="utf-8")
        assert main([str(jobs)]) == 1
        assert (jobs / "good.json").read_text(encoding="utf-8") == before
        assert not (tmp_path / "short-ids.json").exists()

    def test_hand_written_formatting_survives(self, tmp_path):
        source = (
            '{\n'
            '  "name": "Active subscriptions",\n'
            '  "description": "paying subs",\n'
            '\n'
            '  "cron": "*/10 * * * *",\n'
            '  "type": "shell",\n'
            '  "command": "echo 1"\n'
            '}\n'
        )
        jobs = self.repo(tmp_path, {"billing/subs.json": source})
        main([str(jobs)])
        after = (jobs / "billing/subs.json").read_text(encoding="utf-8")
        assert "\n\n" in after                      # the blank line is still there
        assert '"description": "paying subs",' in after
        assert after.splitlines()[1].strip().startswith('"$schema"')
        assert after.splitlines()[2].strip().startswith('"short_id"')

    def test_duplicate_short_ids_in_the_registry_stop_the_run(self, tmp_path):
        jobs = self.repo(tmp_path, {"a.json": self.job(name="A")})
        (tmp_path / "short-ids.json").write_text(
            json.dumps({"next": 9, "assigned": {"x": 3, "y": 3}}), encoding="utf-8"
        )
        assert main([str(jobs)]) == 1

    def test_two_files_claiming_one_short_id_are_healed(self, tmp_path):
        # what a real export off the old UI looks like
        jobs = self.repo(tmp_path, {
            "a/one.json": self.job(name="One", short_id=42),
            "b/two.json": self.job(name="Two", short_id=42),
        })
        assert main([str(jobs)]) == 0
        ids = sorted([self.read(jobs, "a/one.json")["short_id"],
                      self.read(jobs, "b/two.json")["short_id"]])
        assert len(set(ids)) == 2, "the duplicate was not resolved"
        assert 42 in ids, "the first claimant should have kept its number"

        # and it stays put on the next run
        before = {p.name: p.read_text(encoding="utf-8") for p in jobs.rglob("*.json")}
        assert main([str(jobs)]) == 0
        assert {p.name: p.read_text(encoding="utf-8") for p in jobs.rglob("*.json")} == before
