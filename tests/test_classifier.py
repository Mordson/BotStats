import json
from datetime import datetime, timedelta, timezone

import pytest

from classifier import claude
from classifier import main as classifier_main
from classifier.claude import (
    IGNORED,
    ClaudeError,
    UnusableAnswerError,
    Verdict,
    ask_claude,
    parse_answer,
)
from classifier.main import classify_pending, pending_games
from core.models import ClassificationStatus
from core.repositories import GameClassificationRepository
from tests.factories import activity_session, create_user


async def _play(db_session, *names: str) -> None:
    """Records one closed session per game; earlier names get more play time."""
    await create_user(db_session, user_id=1, display_name="Alice")
    start = datetime.now(timezone.utc) - timedelta(days=400)
    for index, name in enumerate(names):
        await activity_session(db_session, 1, name, start, seconds=1000 - index)
    await db_session.commit()


def _asker(verdicts: dict[str, Verdict]):
    """A stand-in for Claude that records the batches it was asked about."""
    batches: list[list[str]] = []

    async def ask(names: list[str]) -> dict[str, Verdict]:
        batches.append(names)
        return {name: verdicts[name] for name in names if name in verdicts}

    return ask, batches


def _output(*results: object, **extra: object) -> str:
    return json.dumps({"is_error": False, "structured_output": {"results": results}, **extra})


async def test_whole_history_is_pending_except_games_mapped_by_hand(db_session):
    await _play(db_session, "Old Game", "Fortnite", "ROBLOX", "Old Game: Deluxe Edition")

    assert await pending_games(db_session) == ["Old Game"]


async def test_decisions_feed_the_genre_stats(api_client, db_session):
    await _play(db_session, "New Shooter", "Some Launcher", "Mystery")
    ask, _ = _asker(
        {
            "New Shooter": Verdict("FPS", True),
            "Some Launcher": Verdict(IGNORED, True),
            "Mystery": Verdict("RPG", False),
        }
    )

    await classify_pending(db_session, ask, "sonnet")

    genres = api_client.get("/stats/top-genres").json()
    assert [(g["genre"], g["total_seconds"]) for g in genres] == [
        ("FPS", 1000),
        ("Bez kategorii", 998),
    ]
    unclassified = api_client.get("/stats/unclassified-games").json()
    assert [g["activity_name"] for g in unclassified] == ["Mystery"]


async def test_decided_games_are_not_asked_about_again(db_session):
    await _play(db_session, "New Shooter", "Mystery")
    ask, batches = _asker({"New Shooter": Verdict("FPS", True), "Mystery": Verdict("RPG", False)})

    await classify_pending(db_session, ask, "sonnet")
    await classify_pending(db_session, ask, "sonnet")

    assert batches == [["New Shooter", "Mystery"]]


async def test_retry_asks_only_about_uncertain_games_and_replaces_the_decision(
    api_client, db_session
):
    await _play(db_session, "New Shooter", "Mystery")
    ask, _ = _asker({"New Shooter": Verdict("FPS", True), "Mystery": Verdict("RPG", False)})
    await classify_pending(db_session, ask, "sonnet")

    ask, batches = _asker({"Mystery": Verdict("Horror", True)})
    await classify_pending(db_session, ask, "sonnet", retry_uncertain=True)

    assert batches == [["Mystery"]]
    genres = api_client.get("/stats/top-genres").json()
    assert [g["genre"] for g in genres] == ["FPS", "Horror"]


async def test_unanswered_games_stay_pending(db_session):
    await _play(db_session, "New Shooter", "Skipped")
    ask, _ = _asker({"New Shooter": Verdict("FPS", True)})

    await classify_pending(db_session, ask, "sonnet")

    assert await pending_games(db_session) == ["Skipped"]


async def test_batches_before_a_failure_are_kept(db_session, monkeypatch):
    monkeypatch.setattr("classifier.main.BATCH_SIZE", 1)
    await _play(db_session, "First", "Second")

    async def ask(names: list[str]) -> dict[str, Verdict]:
        if names == ["Second"]:
            raise ClaudeError("limit reached")
        return {"First": Verdict("RPG", True)}

    with pytest.raises(ClaudeError):
        await classify_pending(db_session, ask, "sonnet")
    await db_session.rollback()

    assert await pending_games(db_session) == ["Second"]


def _refusing(*bad: str):
    """A stand-in for Claude that refuses every batch containing one of the `bad` names."""
    batches: list[list[str]] = []

    async def ask(names: list[str]) -> dict[str, Verdict]:
        batches.append(names)
        if set(bad) & set(names):
            raise UnusableAnswerError("refused")
        return {name: Verdict("RPG", True) for name in names}

    return ask, batches


@pytest.mark.parametrize("bad", ["Game 0", "Game 2", "Game 4"])
async def test_a_refused_game_is_isolated_and_the_rest_classified(db_session, bad):
    names = [f"Game {index}" for index in range(5)]
    await _play(db_session, *names)
    ask, _ = _refusing(bad)

    await classify_pending(db_session, ask, "sonnet")

    genres = await GameClassificationRepository(db_session).automatic_genres()
    assert genres == {name.lower(): "RPG" for name in names if name != bad}
    assert await pending_games(db_session) == []
    assert await pending_games(db_session, retry_uncertain=True) == [bad]


@pytest.mark.parametrize("count", [1, 2, 100])
async def test_nothing_is_stored_when_claude_answers_no_request(db_session, count):
    names = [f"Game {index}" for index in range(count)]
    await _play(db_session, *names)
    ask, batches = _refusing(*names)

    with pytest.raises(ClaudeError):
        await classify_pending(db_session, ask, "sonnet")
    await db_session.rollback()

    assert await pending_games(db_session) == names
    assert len(batches) <= 12


async def test_a_general_failure_does_not_split_the_batch(db_session):
    await _play(db_session, "First", "Second")
    batches = []

    async def ask(names: list[str]) -> dict[str, Verdict]:
        batches.append(names)
        raise ClaudeError("limit reached")

    with pytest.raises(ClaudeError):
        await classify_pending(db_session, ask, "sonnet")

    assert batches == [["First", "Second"]]


@pytest.mark.parametrize(
    ("token", "results", "hours"),
    [
        ("tok", [True, True], [24, 24]),
        ("tok", [False, True, False], [1, 24, 1]),
        ("tok", [False] * 5, [1, 1, 1, 24, 1]),
        ("", [False, False], [24, 24]),
    ],
)
async def test_failed_runs_are_retried_hourly_a_few_times(monkeypatch, token, results, hours):
    class Stop(Exception):
        pass

    remaining, delays = list(results), []

    async def run_once() -> bool:
        return remaining.pop(0)

    async def sleep(seconds: float) -> None:
        delays.append(seconds / 3600)
        if not remaining:
            raise Stop

    monkeypatch.setattr(classifier_main, "run_once", run_once)
    monkeypatch.setattr(classifier_main.asyncio, "sleep", sleep)
    monkeypatch.setattr(classifier_main.settings, "claude_code_oauth_token", token)

    with pytest.raises(Stop):
        await classifier_main.run_forever()

    assert delays == hours


async def test_manual_mapping_beats_a_stored_decision(api_client, db_session):
    await _play(db_session, "Fortnite")
    await GameClassificationRepository(db_session).save(
        "Fortnite", ClassificationStatus.CLASSIFIED, "RPG", "sonnet"
    )
    await db_session.commit()

    assert [g["genre"] for g in api_client.get("/stats/top-genres").json()] == ["FPS"]


def test_parse_answer_drops_invalid_entries():
    output = _output(
        {"id": 0, "category": "FPS", "confident": True},
        {"id": 1, "category": "Not a genre", "confident": True},
        {"id": 7, "category": "FPS", "confident": True},
        {"id": -1, "category": "FPS", "confident": True},
        {"id": True, "category": "FPS", "confident": True},
        {"id": 2, "category": IGNORED},
        "garbage",
    )

    assert parse_answer(output, ["a", "b", "c"]) == {
        "a": Verdict("FPS", True),
        "c": Verdict(IGNORED, False),
    }


@pytest.mark.parametrize(
    "output", ["", "[]", '{"is_error": false}', _output(is_error=True), '{"structured_output": []}']
)
def test_parse_answer_rejects_unusable_output(output):
    with pytest.raises(UnusableAnswerError):
        parse_answer(output, ["a"])


async def test_cli_gets_the_token_but_no_other_secrets(monkeypatch):
    calls = {}

    class FakeProcess:
        returncode = 0

        async def communicate(self, data):
            calls["input"] = json.loads(data)
            return _output({"id": 0, "category": "RPG", "confident": True}).encode(), b""

    async def fake_exec(*args, **kwargs):
        calls["args"], calls["env"] = args, kwargs["env"]
        return FakeProcess()

    monkeypatch.setattr(claude.asyncio, "create_subprocess_exec", fake_exec)
    for secret in ("DISCORD_TOKEN", "DATABASE_URL", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(secret, "secret")

    assert await ask_claude(["Zażółć"], "sonnet", "tok") == {"Zażółć": Verdict("RPG", True)}
    assert calls["input"] == [{"id": 0, "name": "Zażółć"}]
    assert calls["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok"
    assert "secret" not in calls["env"].values()
    assert calls["args"][calls["args"].index("--tools") + 1] == ""


async def test_cli_failure_is_a_claude_error(monkeypatch):
    async def fake_exec(*args, **kwargs):
        raise FileNotFoundError("claude")

    monkeypatch.setattr(claude.asyncio, "create_subprocess_exec", fake_exec)

    with pytest.raises(ClaudeError):
        await ask_claude(["a"], "sonnet", "tok")


@pytest.mark.parametrize(
    ("stdout", "names_may_be_the_cause"),
    [
        ({"is_error": True, "api_error_status": 429, "result": "Some failure"}, False),
        ({"is_error": True, "api_error_status": None, "result": "Some failure"}, True),
        ({"usage": "x" * 500, "result": "Some failure"}, False),
    ],
)
async def test_cli_error_is_reported_and_blamed_on_the_names_only_without_an_http_status(
    monkeypatch, stdout, names_may_be_the_cause
):
    class FakeProcess:
        returncode = 1

        async def communicate(self, data):
            return json.dumps(stdout).encode(), b""

    async def fake_exec(*args, **kwargs):
        return FakeProcess()

    monkeypatch.setattr(claude.asyncio, "create_subprocess_exec", fake_exec)

    with pytest.raises(ClaudeError, match="Some failure") as error:
        await ask_claude(["a"], "sonnet", "tok")
    assert isinstance(error.value, UnusableAnswerError) is names_may_be_the_cause
