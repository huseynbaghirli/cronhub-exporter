from cronhub.model import derive_id, spec_from_dict, validate_cron


def base(**over):
    d = {"name": "Job", "cron": "*/5 * * * *", "type": "shell", "command": "echo 1"}
    d.update(over)
    return d


class TestCron:
    def test_accepts_common_expressions(self):
        for expr in [
            "* * * * *", "*/5 * * * *", "0 3 * * *", "15 2 1 * *",
            "0 0 * * sun", "30 6 * * 1-5", "0 9,12,18 * * *",
            "0 0 1 jan *", "@daily", "@hourly",
        ]:
            assert validate_cron(expr) is None, expr

    def test_rejects_bad_expressions(self):
        for expr in ["", "* * * *", "* * * * * *", "60 * * * *", "* 25 * * *",
                     "abc * * * *", "*/0 * * * *", "@reboot", "@sometimes"]:
            assert validate_cron(expr) is not None, expr

    def test_alias_is_expanded_to_five_fields(self):
        spec, errors = spec_from_dict(base(cron="@daily"), "infra", "x")
        assert not errors
        assert spec.cron == "0 0 * * *"


class TestSpec:
    def test_minimal_shell_job(self):
        spec, errors = spec_from_dict(base(), "billing", "active-subs")
        assert errors == []
        assert spec.id == "billing.active-subs"
        assert spec.folder == "billing"
        assert spec.timeout == 3600
        assert spec.enabled is True

    def test_http_job_defaults_to_a_shorter_timeout(self):
        spec, errors = spec_from_dict(
            {"name": "P", "cron": "* * * * *", "type": "http", "url": "https://x/y"},
            "infra", "ping",
        )
        assert errors == []
        assert spec.timeout == 60
        assert spec.method == "GET"

    def test_explicit_id_wins_over_the_derived_one(self):
        spec, _ = spec_from_dict(base(id="legacy-uuid-123"), "billing", "x")
        assert spec.id == "legacy-uuid-123"

    def test_derive_id_slugifies_folder_and_file(self):
        assert derive_id("Billing/Sub Systems", "Active Subs") == "billing.sub-systems.active-subs"
        assert derive_id("", "disk usage") == "disk-usage"

    def test_shell_job_requires_a_command(self):
        _, errors = spec_from_dict(base(command="  "), "f", "x")
        assert any("command is required" in e for e in errors)

    def test_http_job_requires_an_absolute_url(self):
        _, errors = spec_from_dict(
            {"name": "P", "cron": "* * * * *", "type": "http", "url": "example.com"}, "f", "x"
        )
        assert any("http:// or https://" in e for e in errors)

    def test_fields_from_the_other_type_are_rejected(self):
        _, errors = spec_from_dict(base(url="https://x"), "f", "x")
        assert any("only valid on an http job" in e for e in errors)

    def test_unknown_field_is_an_error(self):
        _, errors = spec_from_dict(base(retry=3), "f", "x")
        assert any("unknown field 'retry'" in e for e in errors)

    def test_bad_regex_is_caught_at_validation_time(self):
        _, errors = spec_from_dict(base(value_regex="([0-9"), "f", "x")
        assert any("value_regex" in e for e in errors)

    def test_reserved_label_is_rejected(self):
        _, errors = spec_from_dict(base(labels={"folder": "nope"}), "f", "x")
        assert any("reserved" in e for e in errors)

    def test_invalid_label_name_is_rejected(self):
        _, errors = spec_from_dict(base(labels={"my-label": "v"}), "f", "x")
        assert any("not a valid Prometheus label" in e for e in errors)

    def test_nested_thresholds(self):
        spec, errors = spec_from_dict(
            base(thresholds={"red": 10, "yellow": 20, "direction": "below"}), "f", "x"
        )
        assert errors == []
        assert (spec.threshold_red, spec.threshold_yellow) == (10.0, 20.0)
        assert spec.threshold_direction == "below"

    def test_flat_thresholds_from_a_migrated_export_still_load(self):
        spec, errors = spec_from_dict(
            base(threshold_red=5, threshold_yellow=9, threshold_direction="above",
                 extra_labels={"panelname": "Disk"}),
            "f", "x",
        )
        assert errors == []
        assert spec.threshold_red == 5.0
        assert spec.labels == {"panelname": "Disk"}

    def test_non_numeric_threshold_is_an_error(self):
        _, errors = spec_from_dict(base(thresholds={"red": "high"}), "f", "x")
        assert any("thresholds.red" in e for e in errors)

    def test_bad_timeout_is_an_error(self):
        _, errors = spec_from_dict(base(timeout=0), "f", "x")
        assert any("timeout" in e for e in errors)
