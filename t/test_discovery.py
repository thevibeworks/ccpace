"""Default discovery must not enumerate private profiles or widen explicit choices."""

import json
from pathlib import Path

import pytest
from conftest import cc

from ccpace_calendar import LiveSource
from ccpace_providers import CodexSource, build_source, codex_files


@pytest.fixture
def homes(store, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: store))
    # Path.expanduser consults os.path, independently of Path.home.
    monkeypatch.setattr(
        cc.os.path,
        "expanduser",
        lambda path: (
            str(store)
            if path == "~"
            else str(store / path[2:])
            if path.startswith("~/")
            else path
        ),
    )
    monkeypatch.setattr(cc, "get_os", lambda: "linux")
    claude, codex = store / ".claude", store / ".codex"
    claude.mkdir()
    codex.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    return claude, codex


def claude_auth(path):
    path.write_text(json.dumps({"claudeAiOauth": {"accessToken": "synthetic-token", "accountUuid": path.name}}))
    return path


def codex_auth(path):
    path.write_text(
        json.dumps(
            {
                "tokens": {
                    "access_token": "synthetic-token",
                    "account_id": "synthetic-account",
                }
            }
        )
    )
    return path


def test_defaults_only_read_active_files(homes, monkeypatch):
    claude, codex = homes
    active_claude = claude_auth(claude / ".credentials.json")
    active_codex = codex_auth(codex / "auth.json")
    private = {
        claude_auth(claude / ".credentials.private.json"),
        claude_auth(claude / "private.credentials.json"),
        codex_auth(codex / "auth.private.json"),
    }
    read_text = Path.read_text

    def guarded(path, *args, **kwargs):
        assert path not in private, "default discovery read a private account"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded)
    fleet = build_source(cc.build_parser().parse_args([]), notify=False)
    assert len(fleet.sources) == 2
    assert fleet.sources[0].logins == [(active_claude, active_claude.name)]
    assert fleet.sources[1].path == active_codex


@pytest.mark.parametrize(
    "payload",
    [
        None,
        "",
        "not json",
        "[]",
        "null",
        "42",
        "{}",
        '{"OPENAI_API_KEY":"synthetic-key"}',
        '{"tokens":[]}',
        '{"tokens":{"access_token":"token"}}',
        '{"tokens":{"access_token":" ","account_id":"account"}}',
    ],
)
def test_invalid_default_codex_is_ignored_without_named_fallback(homes, payload):
    _, codex = homes
    path = codex / "auth.json"
    if payload is not None:
        path.write_text(payload)
    codex_auth(codex / "auth.private.json")
    assert codex_files() == []
    fleet = build_source(
        cc.build_parser().parse_args(["--provider", "codex"]), notify=False
    )
    assert fleet.sources == []


def test_unreadable_default_codex_is_ignored(homes, monkeypatch):
    _, codex = homes
    path = codex_auth(codex / "auth.json")
    read_text = Path.read_text

    def guarded(candidate, *args, **kwargs):
        if candidate == path:
            raise PermissionError("synthetic unreadable auth")
        return read_text(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded)
    assert codex_files() == []


def test_explicit_invalid_codex_stays_visible_as_an_error(homes):
    _, codex = homes
    path = codex / "auth.private.json"
    path.write_text("{}")
    fleet = build_source(
        cc.build_parser().parse_args(["--codex-file", str(path)]), notify=False
    )
    assert len(fleet.sources) == 1
    rows = fleet.load()
    assert len(rows) == 1 and rows[0].account == "private"
    assert "OAuth token and account ID required" in rows[0].error


def test_file_options_disable_all_default_discovery(homes, monkeypatch):
    claude, codex = homes
    selected_claude = claude_auth(claude / ".credentials.selected.json")
    selected_codex = codex_auth(codex / "auth.selected.json")
    claude_auth(claude / ".credentials.json")
    codex_auth(codex / "auth.json")

    def no_discovery():
        pytest.fail("explicit file selection triggered automatic discovery")

    monkeypatch.setattr(cc, "discover_credential_files", no_discovery)
    monkeypatch.setattr(cc, "claude_state", no_discovery)
    claude_only = build_source(
        cc.build_parser().parse_args(["-f", str(selected_claude)]), notify=False
    )
    assert len(claude_only.sources) == 1
    assert claude_only.sources[0].logins == [(selected_claude, selected_claude.name)]
    codex_only = build_source(
        cc.build_parser().parse_args(["--codex-file", str(selected_codex)]),
        notify=False,
    )
    assert len(codex_only.sources) == 1 and isinstance(
        codex_only.sources[0], CodexSource
    )
    combined = build_source(
        cc.build_parser().parse_args(
            ["-f", str(selected_claude), "--codex-file", str(selected_codex)]
        ),
        notify=False,
    )
    assert [type(source) for source in combined.sources] == [LiveSource, CodexSource]


def test_explicit_claude_glob_and_tilde_are_respected(homes):
    claude, _ = homes
    selected = [
        claude_auth(claude / f".credentials.chosen-{name}.json") for name in ("a", "b")
    ]
    claude_auth(claude / ".credentials.json")
    claude_auth(claude / ".credentials.private.json")
    fleet = build_source(
        cc.build_parser().parse_args(["-f", "~/.claude/.credentials.chosen-*.json"]),
        notify=False,
    )
    assert len(fleet.sources) == 1
    assert [path for path, _ in fleet.sources[0].logins] == selected


def test_bad_explicit_claude_never_falls_back_to_defaults(homes):
    claude, codex = homes
    claude_auth(claude / ".credentials.json")
    codex_auth(codex / "auth.json")
    with pytest.raises(SystemExit, match="cannot read auth file"):
        build_source(
            cc.build_parser().parse_args(["-f", str(claude / "missing.json")]),
            notify=False,
        )


@pytest.mark.parametrize("mode", [["--accounts"], ["--once"], ["--json"]])
def test_cli_repeated_file_flags_collect_both_providers(
    homes, monkeypatch, capsys, mode
):
    """The user's command shape must work through the actual CLI and TUI."""
    import asyncio
    from datetime import datetime, timezone

    from test_calendar import loaded

    from ccpace_calendar import Snapshot
    from ccpace_tui import CalendarApp

    claude, codex = homes
    claude_path = claude_auth(claude / "alpha.credentials.json")
    codex_path = codex_auth(codex / "auth.team.json")
    opened = []

    def claude_load(source, force=False, on_update=None):
        assert [path for path, _ in source.logins] == [claude_path]
        opened.append("claude")
        return [
            Snapshot(
                "alpha",
                "fixture-claude",
                "pro",
                {},
                datetime.now(timezone.utc).timestamp(),
            )
        ]

    def codex_load(source, force=False):
        assert source.path == codex_path
        opened.append("codex")
        return [
            Snapshot(
                "team",
                "fixture-codex",
                "pro",
                {},
                datetime.now(timezone.utc).timestamp(),
                provider="codex",
            )
        ]

    def forbid_discovery():
        pytest.fail("explicit mixed-provider files triggered default discovery")

    def glance(logins, raw, log_dir, no_log, codex_sources=()):
        # The bars glance gets the selected Claude file and the Codex source.
        assert [path for path, _ in logins] == [claude_path] and not raw
        opened.append("claude")
        cc.print_codex_blocks(codex_sources, datetime.now(timezone.utc))
        return cc.EXIT_OK

    interactive = mode == ["--accounts"]
    monkeypatch.setattr(cc, "discover_credential_files", forbid_discovery)
    monkeypatch.setattr(cc, "claude_state", forbid_discovery)
    monkeypatch.setattr(cc.sys.stdin, "isatty", lambda: interactive)
    monkeypatch.setattr(cc.sys.stdout, "isatty", lambda: interactive)
    monkeypatch.setattr(LiveSource, "load", claude_load)
    monkeypatch.setattr(CodexSource, "load", codex_load)
    monkeypatch.setattr(cc, "info_usage", glance)

    def run_ui(app):
        async def check():
            async with app.run_test(size=(80, 24)) as pilot:
                await loaded(app, pilot)
                assert app.view == "accounts"
                assert {row.provider for row in app.snapshots} == {"claude", "codex"}
                assert app.query_one("#live-accounts").row_count == 2

        asyncio.run(check())

    monkeypatch.setattr(CalendarApp, "run", run_ui)
    assert cc.main(["-f", str(claude_path), "-f", str(codex_path), *mode]) == cc.EXIT_OK
    assert sorted(opened) == ["claude", "codex"]
    output = capsys.readouterr().out
    if "--json" in mode:
        assert {row["provider"] for row in json.loads(output)["accounts"]} == {
            "claude",
            "codex",
        }
    elif "--once" in mode:
        assert "[codex pro] team" in output


def test_generic_file_flag_uses_contents_not_filename(homes):
    claude, codex = homes
    claude_path = claude_auth(codex / "auth.looks-like-codex.json")
    codex_path = codex_auth(claude / "looks-like-claude.credentials.json")
    fleet = build_source(
        cc.build_parser().parse_args(["-f", str(claude_path), str(codex_path)]),
        notify=False,
    )
    assert [type(source) for source in fleet.sources] == [LiveSource, CodexSource]
    assert fleet.sources[0].logins[0].path == claude_path
    assert fleet.sources[1].path == codex_path


@pytest.mark.parametrize("provider", ["all", "claude", "codex"])
def test_generic_files_respect_provider_filter_without_discovery(homes, provider):
    claude, codex = homes
    first = claude_auth(claude / "alpha.credentials.json")
    second = codex_auth(codex / "auth.team.json")
    fleet = build_source(
        cc.build_parser().parse_args(
            ["-f", str(first), "-f", str(second), "--provider", provider]
        ),
        notify=False,
    )
    expected = (
        [LiveSource, CodexSource]
        if provider == "all"
        else [LiveSource]
        if provider == "claude"
        else [CodexSource]
    )
    assert [type(source) for source in fleet.sources] == expected


def test_generic_codex_only_and_typed_alias_deduplicate(homes):
    _, codex = homes
    path = codex_auth(codex / "auth.team.json")
    fleet = build_source(
        cc.build_parser().parse_args(
            ["-f", str(path), "-f", str(path), "--codex-file", str(path)]
        ),
        notify=False,
    )
    assert len(fleet.sources) == 1 and isinstance(fleet.sources[0], CodexSource)


@pytest.mark.parametrize(
    "payload", ["{}", "[]", '{"claudeAiOauth":{},"tokens":{}}', "not json"]
)
def test_unrecognized_generic_file_is_an_error_not_silently_dropped(homes, payload):
    claude, codex = homes
    valid = claude_auth(claude / "alpha.credentials.json")
    invalid = codex / "selected.json"
    invalid.write_text(payload)
    with pytest.raises(SystemExit, match="auth file|auth format"):
        build_source(
            cc.build_parser().parse_args(["-f", str(valid), "-f", str(invalid)]),
            notify=False,
        )


def test_mixed_generic_files_expand_globs(homes):
    claude, _ = homes
    first = claude_auth(claude / "selected-claude.json")
    second = codex_auth(claude / "selected-codex.json")
    fleet = build_source(
        cc.build_parser().parse_args(["-f", str(claude / "selected-*.json")]),
        notify=False,
    )
    assert fleet.sources[0].logins[0].path == first
    assert fleet.sources[1].path == second


@pytest.mark.parametrize("mode", ["--raw", "--profile"])
def test_legacy_claude_output_rejects_mixed_files_instead_of_dropping_codex(
    homes, mode
):
    claude, codex = homes
    first = claude_auth(claude / "alpha.credentials.json")
    second = codex_auth(codex / "auth.team.json")
    with pytest.raises(SystemExit) as error:
        cc.main(["-f", str(first), "-f", str(second), mode])
    assert error.value.code == cc.EXIT_USAGE
