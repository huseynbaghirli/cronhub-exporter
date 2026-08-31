import os

from cronhub.settings import load_env_file


def write_env(tmp_path, text):
    p = tmp_path / "cronhub.env"
    p.write_text(text, encoding="utf-8")
    return p


def test_parses_plain_assignments(tmp_path):
    env = load_env_file(write_env(tmp_path, "PGHOST=db01\nPGPORT=5432\n"))
    assert env == {"PGHOST": "db01", "PGPORT": "5432"}
    assert os.environ["PGHOST"] == "db01"


def test_ignores_comments_and_blank_lines(tmp_path):
    env = load_env_file(write_env(tmp_path, "# a comment\n\n  \nPGUSER=app\n"))
    assert env == {"PGUSER": "app"}


def test_strips_export_prefix_and_surrounding_quotes(tmp_path):
    env = load_env_file(write_env(tmp_path, "export A='one'\nB=\"two\"\n"))
    assert env == {"A": "one", "B": "two"}


def test_values_are_taken_literally(tmp_path):
    # no shell expansion: a password containing $ or spaces survives intact
    env = load_env_file(write_env(tmp_path, "PGPASSWORD=p$ss w0rd$HOME\n"))
    assert env["PGPASSWORD"] == "p$ss w0rd$HOME"


def test_value_containing_equals_is_kept_whole(tmp_path):
    env = load_env_file(write_env(tmp_path, "TOKEN=abc=def==\n"))
    assert env["TOKEN"] == "abc=def=="


def test_the_file_wins_over_the_inherited_environment(tmp_path, monkeypatch):
    # cron always sets its own PATH; without this an ORACLE_HOME/bin entry
    # in the env file would never take effect
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    load_env_file(write_env(tmp_path, "PATH=/opt/oracle/bin:/usr/bin:/bin\n"))
    assert os.environ["PATH"] == "/opt/oracle/bin:/usr/bin:/bin"


def test_a_missing_file_is_not_an_error(tmp_path):
    assert load_env_file(tmp_path / "nope.env") == {}
