"""
Entry point of the classifier service: once a day, assigns genres to games that
neither core/game_genres.py nor an earlier run covers.

`python -m classifier.main --once` does a single run and exits. `--retry-uncertain` does the
same, but also asks again about the games earlier runs were unsure about.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections import deque
from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from classifier.claude import IGNORED, ClaudeError, UnusableAnswerError, Verdict, ask_claude
from config import settings
from core.database import async_session, init_db
from core.game_genres import game_key, unclassified_games
from core.models import ClassificationStatus
from core.repositories import ActivitySessionRepository, GameClassificationRepository

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("classifier")

RUN_INTERVAL_SECONDS = 24 * 60 * 60
# After a failed run; once the retries are used up, the next attempt is the regular daily run.
RETRY_INTERVAL_SECONDS = 60 * 60
MAX_RETRIES = 3
# Only the first run, over the whole history, should ever need more than one batch.
BATCH_SIZE = 100
# This many games failing on their own in a row means the problem isn't the names.
MAX_FAILED_IN_A_ROW = 3

Ask = Callable[[list[str]], Awaitable[dict[str, Verdict]]]


async def pending_games(session: AsyncSession, retry_uncertain: bool = False) -> list[str]:
    """Every game ever played that has no genre and that the classifier hasn't ruled on.

    With `retry_uncertain`, also the ones it was unsure about.
    """
    totals = await ActivitySessionRepository(session).top_games(limit=None)
    decided = await GameClassificationRepository(session).decided_keys(retry_uncertain)
    return [name for name, _ in unclassified_games(totals, {}) if game_key(name) not in decided]


def _decision(verdict: Verdict) -> tuple[ClassificationStatus, str | None]:
    """The status and genre to store for Claude's verdict."""
    genre = None if verdict.category == IGNORED else verdict.category
    if not verdict.confident:
        return ClassificationStatus.UNCERTAIN, genre
    if genre is None:
        return ClassificationStatus.IGNORED, None
    return ClassificationStatus.CLASSIFIED, genre


async def classify_pending(
    session: AsyncSession, ask: Ask, model: str, retry_uncertain: bool = False
) -> None:
    """Classifies all pending games, committing after each batch.

    A batch without a usable answer is halved until the game causing it is on its own. That game
    is stored as uncertain, but only if Claude answered another request in this run - otherwise
    the fault may lie elsewhere, and `ClaudeError` is raised instead.
    """
    pending = await pending_games(session, retry_uncertain)
    # Ends the read transaction, so none stays open while waiting for Claude.
    await session.commit()
    logger.info("%d game(s) to classify", len(pending))

    repo = GameClassificationRepository(session)
    answered = False
    failed: list[str] = []  # games that failed on their own since the last usable answer

    async def save_failed() -> None:
        for name in failed:
            await repo.save(name, ClassificationStatus.UNCERTAIN, None, model)
            logger.warning("%r: uncertain (no usable answer even when asked alone)", name)
        failed.clear()

    batches = deque(
        pending[start : start + BATCH_SIZE] for start in range(0, len(pending), BATCH_SIZE)
    )
    while batches:
        batch = batches.popleft()
        try:
            verdicts = await ask(batch)
        except UnusableAnswerError as error:
            if len(batch) > 1:
                logger.warning("Splitting a batch of %d game(s): %s", len(batch), error)
                middle = len(batch) // 2
                batches.extendleft((batch[middle:], batch[:middle]))
                continue
            logger.warning("%r: %s", batch[0], error)
            failed.append(batch[0])
            if len(failed) == MAX_FAILED_IN_A_ROW:
                raise ClaudeError(f"{len(failed)} games in a row got no usable answer") from error
            continue
        answered = True
        await save_failed()
        for name in batch:
            verdict = verdicts.get(name)
            if verdict is None:
                logger.warning("%r: no valid answer, will retry on the next run", name)
                continue
            status, genre = _decision(verdict)
            await repo.save(name, status, genre, model)
            logger.info("%r: %s (%s)", name, status, verdict.category)
        await session.commit()

    if failed and not answered:
        raise ClaudeError("no request got a usable answer")
    await save_failed()
    await session.commit()


async def run_once(retry_uncertain: bool = False) -> bool:
    """One full run; failures are logged and reported as False, never raised."""
    if not settings.claude_code_oauth_token:
        logger.warning("CLAUDE_CODE_OAUTH_TOKEN is not set - skipping classification")
        return False

    async def ask(names: list[str]) -> dict[str, Verdict]:
        return await ask_claude(names, settings.classifier_model, settings.claude_code_oauth_token)

    try:
        async with async_session() as session:
            await classify_pending(session, ask, settings.classifier_model, retry_uncertain)
    except ClaudeError as error:
        logger.error("Classification failed, will retry on the next run: %s", error)
        return False
    except Exception:
        logger.exception("Classification failed, will retry on the next run")
        return False
    return True


async def run_forever() -> None:
    """Runs daily; a failed run is retried hourly, up to `MAX_RETRIES` times."""
    retries = 0
    while True:
        succeeded = await run_once()
        # Without a token there is nothing to retry until the service is restarted with one.
        if succeeded or not settings.claude_code_oauth_token or retries == MAX_RETRIES:
            retries = 0
            delay = RUN_INTERVAL_SECONDS
        else:
            retries += 1
            delay = RETRY_INTERVAL_SECONDS
        logger.info("Next run in %d h", delay // 3600)
        await asyncio.sleep(delay)


async def main() -> int:
    await init_db()
    retry_uncertain = "--retry-uncertain" in sys.argv[1:]
    if retry_uncertain or "--once" in sys.argv[1:]:
        return 0 if await run_once(retry_uncertain) else 1
    await run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
